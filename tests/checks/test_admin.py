"""Tests for the admin check (PoC 4.3)."""

import types

import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.admin import site
from django.test import Client, override_settings

from pytest_django_autocheck.checks import admin as admin_module
from pytest_django_autocheck.checks.admin import AdminCheck
from tests.exampleapp.models import Author

pytestmark = pytest.mark.django_db

_AUTHOR_URL_NAME_PREFIX = "admin:exampleapp_author_"


def _exampleapp():
    return [apps.get_app_config("exampleapp")]


class _BrokenChangelistAdmin(admin.ModelAdmin):
    def changelist_view(self, request, extra_context=None):
        raise RuntimeError("backoffice changelist exploded")


def _mount(settings, urlpatterns: list) -> None:
    """Make ``urlpatterns`` the project's root URLconf."""
    urlconf = types.ModuleType("autocheck_admin_test_urls")
    urlconf.urlpatterns = urlpatterns
    settings.ROOT_URLCONF = urlconf


def test_check_metadata() -> None:
    check = AdminCheck()
    assert check.name == "admin"


def test_registered_admins_render() -> None:
    check = AdminCheck()
    findings = check.run(_exampleapp())
    assert findings == []


def test_run_on_whole_project_has_no_errors() -> None:
    check = AdminCheck()
    findings = check.run(None)
    assert [finding for finding in findings if finding.severity == "ERROR"] == []


def test_run_skips_when_no_models_registered() -> None:
    from django.contrib.admin import AdminSite

    check = AdminCheck(site=AdminSite())
    assert check.run(None) == []


def test_run_uses_the_namespace_of_a_custom_admin_site(settings) -> None:
    from django.contrib.admin import AdminSite
    from django.urls import path

    backoffice = AdminSite(name="backoffice")
    backoffice.register(Author)
    _mount(settings, [path("backoffice/", backoffice.urls)])

    check = AdminCheck(site=backoffice)
    assert check.run(_exampleapp()) == []


def test_run_inspects_a_custom_site_mounted_next_to_the_default_one(
    settings,
) -> None:
    """With both sites mounted, ``admin:`` URL names reach the default one only."""
    from django.contrib.admin import AdminSite
    from django.urls import path

    backoffice = AdminSite(name="backoffice")
    backoffice.register(Author, _BrokenChangelistAdmin)
    _mount(
        settings,
        [path("admin/", site.urls), path("backoffice/", backoffice.urls)],
    )

    findings = AdminCheck().run(_exampleapp())
    assert len(findings) == 1
    assert findings[0].severity == "ERROR"
    assert findings[0].target == "exampleapp.Author (backoffice admin site)"
    assert "backoffice changelist exploded" in findings[0].message


def test_run_reaches_a_site_included_under_a_parent_namespace(settings) -> None:
    """The views are reversed through the full namespace, then requested.

    Django's own admin pages reverse ``admin:`` names at the top level, so
    they cannot render under a parent namespace: those errors are real and
    reported too.
    """
    from django.contrib.admin import AdminSite
    from django.urls import include, path

    backoffice = AdminSite(name="backoffice")
    backoffice.register(Author, _BrokenChangelistAdmin)
    staff_urls = ([path("backoffice/", backoffice.urls)], "staff")
    _mount(settings, [path("staff/", include(staff_urls))])

    findings = AdminCheck().run(_exampleapp())
    assert {finding.target for finding in findings} == {
        "exampleapp.Author (staff:backoffice admin site)"
    }
    messages = [finding.message for finding in findings]
    assert any("backoffice changelist exploded" in message for message in messages)
    assert not any("could not be reversed" in message for message in messages)


def test_run_inspects_a_site_mounted_twice_only_once(settings) -> None:
    from django.contrib.admin import AdminSite
    from django.urls import path

    backoffice = AdminSite(name="backoffice")
    backoffice.register(Author, _BrokenChangelistAdmin)
    _mount(
        settings,
        [path("backoffice/", backoffice.urls), path("again/", backoffice.urls)],
    )

    findings = AdminCheck().run(_exampleapp())
    assert len(findings) == 1


def test_run_skips_sites_that_are_not_mounted(settings) -> None:
    """A site nobody can reach is not the project's admin."""
    from django.urls import path

    _mount(settings, [path("ok/", lambda request: None, name="ok")])
    assert AdminCheck().run(_exampleapp()) == []


def test_run_has_nothing_to_inspect_without_the_admin_app(settings) -> None:
    """An API-only project must not crash the check."""
    from django.urls import path

    settings.INSTALLED_APPS = [
        app for app in settings.INSTALLED_APPS if app != "django.contrib.admin"
    ]
    _mount(settings, [path("ok/", lambda request: None, name="ok")])
    assert AdminCheck().run(None) == []


def test_run_skips_admins_for_third_party_models() -> None:
    from django.contrib.admin import AdminSite
    from django.contrib.auth.models import Group

    class BrokenAdmin(admin.ModelAdmin):
        def get_list_display(self, request):
            raise AssertionError("third-party admin must not be inspected")

    site = AdminSite()
    site.register(Group, BrokenAdmin)
    check = AdminCheck(site=site)
    assert check.run(None) == []


def test_run_skips_admins_for_test_support_models(monkeypatch) -> None:
    from django.contrib.admin import AdminSite

    class BrokenAdmin(admin.ModelAdmin):
        def get_list_display(self, request):
            raise AssertionError("test-support admin must not be inspected")

    monkeypatch.setattr(Author, "__module__", "tests.exampleapp.tests.models")
    site = AdminSite()
    site.register(Author, BrokenAdmin)
    check = AdminCheck(site=site)
    assert check.run(None) == []


@override_settings(PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE=["exampleapp.author"])
def test_excluded_models_skip_only_the_change_view(monkeypatch) -> None:
    real_make_instance = admin_module.make_instance

    def guarded(model):
        if model is Author:
            raise AssertionError("excluded model must not be built")
        return real_make_instance(model)

    monkeypatch.setattr(admin_module, "make_instance", guarded)
    check = AdminCheck()
    findings = check.run(_exampleapp())
    infos = [finding for finding in findings if finding.severity == "INFO"]
    assert [finding.target for finding in infos] == ["exampleapp.Author"]
    assert "change view" in infos[0].message
    assert [finding for finding in findings if finding.severity != "INFO"] == []


@override_settings(
    PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES={"biling.Plan": "x.make_plan"}
)
def test_run_fails_loudly_on_misconfigured_factories() -> None:
    from django.core.exceptions import ImproperlyConfigured

    with pytest.raises(ImproperlyConfigured, match="biling.plan"):
        AdminCheck().run(_exampleapp())


def test_broken_factories_module_is_an_error_not_a_skipped_superuser(
    broken_factories_module,
) -> None:
    """A broken factories module must fail the check, not skip it as a WARNING."""
    findings = AdminCheck().run(_exampleapp())
    assert len(findings) == 1
    assert findings[0].check_name == "admin"
    assert findings[0].severity == "ERROR"
    assert findings[0].target == broken_factories_module
    assert "NoSuchFactoryBase" in findings[0].message


def test_run_warns_when_superuser_setup_fails(monkeypatch) -> None:
    check = AdminCheck()

    def boom() -> None:
        raise RuntimeError("no user model")

    monkeypatch.setattr(check, "_build_superuser", boom)
    findings = check.run(None)
    assert len(findings) == 1
    assert findings[0].severity == "WARNING"
    assert findings[0].target == "admin"
    assert "no user model" in findings[0].message


def test_promote_superuser_sets_only_existing_attrs() -> None:
    user = types.SimpleNamespace(is_staff=False)
    AdminCheck._promote_superuser(user)
    assert user.is_staff is True
    assert not hasattr(user, "is_superuser")


def test_check_view_reports_unreversible_url() -> None:
    check = AdminCheck()
    findings = check._check_view(
        Client(), "changelist", "admin:nope_missing_", [], "nope.Missing"
    )
    assert findings[0].severity == "ERROR"
    assert "could not be reversed" in findings[0].message


def test_check_view_reports_server_error_status() -> None:
    check = AdminCheck()
    fake_client = types.SimpleNamespace(
        get=lambda url, **kwargs: types.SimpleNamespace(status_code=500)
    )
    findings = check._check_view(
        fake_client, "changelist", _AUTHOR_URL_NAME_PREFIX, [], "exampleapp.Author"
    )
    assert findings[0].severity == "ERROR"
    assert "HTTP 500" in findings[0].message


def test_check_view_reports_raised_exception() -> None:
    def boom(url, **kwargs):
        raise RuntimeError("render exploded")

    check = AdminCheck()
    fake_client = types.SimpleNamespace(get=boom)
    findings = check._check_view(
        fake_client, "changelist", _AUTHOR_URL_NAME_PREFIX, [], "exampleapp.Author"
    )
    assert findings[0].severity == "ERROR"
    assert "render exploded" in findings[0].message


def test_check_view_requests_over_https() -> None:
    calls: dict[str, object] = {}

    def get(url, secure=False):
        calls["secure"] = secure
        return types.SimpleNamespace(status_code=200, headers={})

    check = AdminCheck()
    fake_client = types.SimpleNamespace(get=get)
    findings = check._check_view(
        fake_client, "changelist", _AUTHOR_URL_NAME_PREFIX, [], "exampleapp.Author"
    )
    assert findings == []
    assert calls["secure"] is True


def test_check_view_warns_on_same_path_redirect() -> None:
    def get(url, **kwargs):
        return types.SimpleNamespace(
            status_code=301, headers={"Location": f"https://www.testserver{url}"}
        )

    check = AdminCheck()
    fake_client = types.SimpleNamespace(get=get)
    findings = check._check_view(
        fake_client, "changelist", _AUTHOR_URL_NAME_PREFIX, [], "exampleapp.Author"
    )
    assert len(findings) == 1
    assert findings[0].severity == "WARNING"
    assert "never exercised" in findings[0].message


def test_check_view_warns_on_login_redirect() -> None:
    def get(url, **kwargs):
        return types.SimpleNamespace(
            status_code=302, headers={"Location": f"/admin/login/?next={url}"}
        )

    check = AdminCheck()
    fake_client = types.SimpleNamespace(get=get)
    findings = check._check_view(
        fake_client, "changelist", _AUTHOR_URL_NAME_PREFIX, [], "exampleapp.Author"
    )
    assert len(findings) == 1
    assert findings[0].severity == "WARNING"
    assert "/admin/login/" in findings[0].message
    assert "never exercised" in findings[0].message


def test_run_survives_ssl_redirect_settings(settings) -> None:
    """With SECURE_SSL_REDIRECT on, admin views must still be exercised."""
    settings.MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        *settings.MIDDLEWARE,
    ]
    settings.SECURE_SSL_REDIRECT = True
    check = AdminCheck()
    assert check.run(_exampleapp()) == []


def test_change_view_instance_failure_is_warning(monkeypatch) -> None:
    check = AdminCheck()
    user = check._build_superuser()
    client = check._build_client(user)
    request = check._build_request(user)

    def boom(model):
        raise ValueError("no instance")

    monkeypatch.setattr(admin_module, "make_instance", boom)
    findings = check._check_model(
        client, request, Author, site._registry[Author], set(), "admin:"
    )
    warnings = [finding for finding in findings if finding.severity == "WARNING"]
    assert warnings
    assert "no instance" in warnings[0].message


def test_change_view_instance_failure_rolls_back_partial_writes(
    monkeypatch,
) -> None:
    """A failing generation must not leak writes nor poison the transaction.

    The instance creation runs in a savepoint so that, on PostgreSQL, a
    failed INSERT cannot abort the transaction and cascade errors onto every
    model checked after this one.
    """
    check = AdminCheck()
    user = check._build_superuser()
    client = check._build_client(user)
    request = check._build_request(user)

    def partial_write_then_boom(model):
        Author.objects.create(name="leaked")
        raise ValueError("boom after write")

    monkeypatch.setattr(admin_module, "make_instance", partial_write_then_boom)
    findings = check._check_model(
        client, request, Author, site._registry[Author], set(), "admin:"
    )
    assert [finding for finding in findings if finding.severity == "WARNING"]
    assert Author.objects.filter(name="leaked").exists() is False


def test_check_config_reports_broken_getter() -> None:
    class BrokenAdmin:
        def get_list_display(self, request):
            raise ValueError("broken list_display")

        def get_urls(self):
            return []

    check = AdminCheck()
    findings = check._check_config(object(), BrokenAdmin(), "app.Model")
    assert len(findings) == 1
    assert findings[0].severity == "ERROR"
    assert "get_list_display" in findings[0].message
    assert "broken list_display" in findings[0].message


def test_check_config_reports_broken_get_urls() -> None:
    class BrokenAdmin:
        def get_urls(self):
            raise RuntimeError("broken urls")

    check = AdminCheck()
    findings = check._check_config(object(), BrokenAdmin(), "app.Model")
    assert len(findings) == 1
    assert findings[0].severity == "ERROR"
    assert "get_urls" in findings[0].message


def test_check_config_clean_admin_has_no_findings() -> None:
    class CleanAdmin:
        def get_list_display(self, request):
            return ("id",)

        def get_urls(self):
            return []

    check = AdminCheck()
    assert check._check_config(object(), CleanAdmin(), "app.Model") == []
