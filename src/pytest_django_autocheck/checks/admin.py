"""Check: admin configuration and views are healthy.

For every model of a *project* app registered on an admin site the check runs
in two layers:

1. attribute validation, isolated from any HTTP request: the per-request
   getters (``get_list_display``, ``get_list_filter``, ``get_search_fields``,
   ``get_ordering``) and ``get_urls()`` are called directly, so a broken
   configuration yields a finding that points at the exact attribute instead of
   a generic 500;
2. view rendering: the changelist, add and change views are requested with a
   logged-in superuser. The change view requires a real instance, provided by
   the shared generator (the same mechanism used by the models check). Any
   404/500 response or raised exception is reported.

The check is generic: the superuser is built with the project's own user model
through the shared generator, admin URLs are resolved by reverse() in the
site's own namespace, and no assumption is made about the project under
inspection. Every admin site mounted in the URLconf is inspected: the default
one, a custom-named one, several side by side, or one included under a parent
namespace; a finding about a site other than the default one names it. A site
that is not mounted is skipped (it cannot be reached), so a project without
``django.contrib.admin`` has nothing to inspect. The admin site is injectable
for testability.
Admins registered for models defined inside a ``tests`` package (a top-level
``tests/`` or an app-level ``{app}/tests/``) are skipped: those are support
models for the project's own test suite, not production models.

For models listed in the ``PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE`` setting
only the change view is skipped (with an ``INFO`` finding), because it is the
only step that needs a generated instance; attribute validation and the
changelist/add views still run. A model with a callable configured in
``PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES`` is never excluded: the factory
makes it checkable, so it wins over the exclusion.

Requests are made as simulated HTTPS (``secure=True``) so a project with
``SECURE_SSL_REDIRECT`` enabled does not answer every GET with a 301 that
would silently skip the views. Unlike the anonymous views check, here **any**
redirect is reported as a WARNING: the client is logged in as a superuser, so
the expected answer is the rendered page, and a redirect (SSL/www rewrites,
but also a bounce to the login page when a custom user model or auth backend
defeats ``force_login``) means the view was never exercised.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client, RequestFactory
from django.urls import NoReverseMatch, get_resolver, reverse

from pytest_django_autocheck.checks.shared.builders import (
    broken_factories_module_findings,
    make_instance,
)
from pytest_django_autocheck.checks.shared.scope import (
    excluded_model_labels,
    inspected_labels,
    is_test_support_model,
    validated_model_factory_paths,
)
from pytest_django_autocheck.checks.shared.urls import mounted_admin_sites
from pytest_django_autocheck.registry import BaseCheck, Finding

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.apps.config import AppConfig
    from django.contrib.admin import AdminSite, ModelAdmin
    from django.db.models import Model
    from django.http import HttpRequest

# Prefix of the URL names of an admin site with the default name.
_DEFAULT_NAMESPACE_PREFIX = "admin:"

_REQUEST_GETTERS = (
    "get_list_display",
    "get_list_filter",
    "get_search_fields",
    "get_ordering",
)


class AdminCheck(BaseCheck):
    name = "admin"

    def __init__(self, site: AdminSite | None = None) -> None:
        self._site = site

    def _inspected_sites(self) -> list[tuple[str, AdminSite]]:
        """Return the admin sites to inspect, each with its namespace prefix.

        An injected site is inspected as is. Otherwise every admin site
        mounted in the URLconf is: the default one, a custom-named one, or
        several side by side. A site that is not mounted cannot be reached,
        and one without registered models has nothing to inspect.
        """
        mounted = mounted_admin_sites(get_resolver())
        if self._site is not None:
            prefix = next(
                (prefix for prefix, site in mounted if site is self._site),
                f"{self._site.name}:",
            )
            mounted = [(prefix, self._site)]
        return [(prefix, site) for prefix, site in mounted if site._registry]

    def run(self, app_configs: Sequence[AppConfig] | None) -> list[Finding]:
        sites = self._inspected_sites()
        if not sites:
            return []
        allowed = inspected_labels(app_configs)
        # Read (and validate) the settings before anything is built, so a
        # misconfiguration fails loudly instead of being reported as a failed
        # superuser setup. A configured factory wins over the exclusion: it
        # makes the model checkable after all.
        excluded = excluded_model_labels() - set(validated_model_factory_paths())
        # A broken factories module would fail the superuser and every
        # instance built with it: report it once, on the module, instead of
        # as a failed superuser setup.
        broken_factories = broken_factories_module_findings(self.name)
        if broken_factories:
            return broken_factories

        try:
            user = self._build_superuser()
            client = self._build_client(user)
            request = self._build_request(user)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "WARNING",
                    "admin",
                    "could not set up an admin superuser to exercise the "
                    "admin site, skipping "
                    f"({type(error).__name__}: {error}).",
                    error,
                )
            ]

        findings: list[Finding] = []
        for namespace_prefix, site in sites:
            for model, admin_instance in site._registry.items():
                if model._meta.app_label not in allowed:
                    continue
                if is_test_support_model(model):
                    continue
                findings.extend(
                    self._check_model(
                        client,
                        request,
                        model,
                        admin_instance,
                        excluded,
                        namespace_prefix,
                    )
                )
        return findings

    @staticmethod
    def _build_superuser() -> Model:
        user = AdminCheck._promote_superuser(make_instance(get_user_model()))
        user.save()
        return user

    @staticmethod
    def _build_client(user: Model) -> Client:
        client = Client()
        client.force_login(user)
        return client

    @staticmethod
    def _build_request(user: Model) -> HttpRequest:
        request = RequestFactory().get("/")
        request.user = user
        return request

    @staticmethod
    def _promote_superuser(user: Model) -> Model:
        for flag_name in ("is_staff", "is_superuser", "is_active"):
            if hasattr(user, flag_name):
                setattr(user, flag_name, True)
        return user

    def _check_model(
        self,
        client: Client,
        request: HttpRequest,
        model: type[Model],
        admin_instance: ModelAdmin,
        excluded: set[str],
        namespace_prefix: str,
    ) -> list[Finding]:
        options = model._meta
        target = self._target(model, namespace_prefix)
        url_name_prefix = f"{namespace_prefix}{options.app_label}_{options.model_name}_"

        findings: list[Finding] = []
        findings.extend(self._check_config(request, admin_instance, target))
        findings.extend(
            self._check_view(client, "changelist", url_name_prefix, [], target)
        )
        findings.extend(self._check_view(client, "add", url_name_prefix, [], target))

        if options.label_lower in excluded:
            findings.append(
                Finding(
                    self.name,
                    "INFO",
                    target,
                    "excluded by the PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE "
                    "setting: skipping the change view (no instance is built).",
                )
            )
            return findings

        try:
            # Nested savepoint: a failed INSERT (e.g. a column missing
            # because of an unapplied migration) would otherwise abort the
            # whole transaction on PostgreSQL and cascade "you can't execute
            # queries until the end of the 'atomic' block" errors onto every
            # model checked after this one.
            with transaction.atomic():
                instance = make_instance(model)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            findings.append(
                Finding(
                    self.name,
                    "WARNING",
                    target,
                    "Could not create an instance to test the change view: " f"{error}",
                    error,
                )
            )
            return findings

        findings.extend(
            self._check_view(client, "change", url_name_prefix, [instance.pk], target)
        )
        return findings

    @staticmethod
    def _target(model: type[Model], namespace_prefix: str) -> str:
        """Name the model, and its admin site when it is not the default one.

        The same model can be registered on several sites: without the site
        a finding could not be traced back to its admin.
        """
        label = f"{model._meta.app_label}.{model.__name__}"
        if namespace_prefix == _DEFAULT_NAMESPACE_PREFIX:
            return label
        return f"{label} ({namespace_prefix.removesuffix(':')} admin site)"

    def _check_config(
        self,
        request: HttpRequest,
        admin_instance: ModelAdmin,
        target: str,
    ) -> list[Finding]:
        findings: list[Finding] = []
        for getter_name in _REQUEST_GETTERS:
            getter = getattr(admin_instance, getter_name, None)
            if getter is not None:
                findings.extend(self._call_admin(target, getter_name, getter, request))
        findings.extend(self._call_admin(target, "get_urls", admin_instance.get_urls))
        return findings

    def _call_admin(
        self,
        target: str,
        label: str,
        func: object,
        *args: object,
    ) -> list[Finding]:
        try:
            func(*args)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"admin {label} raised {type(error).__name__}: {error}",
                    error,
                )
            ]
        return []

    def _check_view(
        self,
        client: Client,
        view: str,
        url_name_prefix: str,
        args: list[object],
        target: str,
    ) -> list[Finding]:
        try:
            url = reverse(f"{url_name_prefix}{view}", args=args)
        except NoReverseMatch as error:
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"admin {view} URL could not be reversed: {error}",
                    error,
                )
            ]

        try:
            # Nested savepoint: a view that dies on a broken query must not
            # poison the transaction for the views and models checked next.
            with transaction.atomic():
                response = client.get(url, secure=True)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"admin {view} raised {type(error).__name__}: {error}",
                    error,
                )
            ]

        if 300 <= response.status_code < 400:
            location = response.headers.get("Location", "")
            return [
                Finding(
                    self.name,
                    "WARNING",
                    target,
                    f"admin {view} was redirected to {location!r}: the view "
                    "was never exercised (is the autocheck superuser allowed "
                    "into this admin?).",
                )
            ]

        if response.status_code == 404 or response.status_code >= 500:
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"admin {view} returned HTTP {response.status_code}.",
                )
            ]
        return []
