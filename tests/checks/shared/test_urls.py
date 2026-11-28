"""Tests for the shared URLconf helpers."""

import types

from django.contrib.admin import AdminSite
from django.urls import get_resolver, include, path

from pytest_django_autocheck.checks.shared.urls import (
    is_admin_resolver,
    mounted_admin_sites,
    nested_namespace_prefix,
)


def _resolver(namespace: str | None) -> types.SimpleNamespace:
    return types.SimpleNamespace(namespace=namespace)


def test_namespace_is_appended_to_an_empty_prefix() -> None:
    assert nested_namespace_prefix("", _resolver("shop")) == "shop:"


def test_namespaces_are_chained() -> None:
    assert nested_namespace_prefix("shop:", _resolver("api")) == "shop:api:"


def test_resolver_without_namespace_keeps_the_prefix() -> None:
    assert nested_namespace_prefix("shop:", _resolver(None)) == "shop:"
    assert nested_namespace_prefix("", _resolver(None)) == ""


def _urlconf(urlpatterns: list) -> types.ModuleType:
    urlconf = types.ModuleType("autocheck_shared_urls_test")
    urlconf.urlpatterns = urlpatterns
    return urlconf


def test_admin_resolver_is_recognised_whatever_the_site_name() -> None:
    backoffice = AdminSite(name="backoffice")
    resolver = get_resolver(_urlconf([path("backoffice/", backoffice.urls)]))
    (admin_resolver,) = resolver.url_patterns
    assert admin_resolver.namespace == "backoffice"
    assert is_admin_resolver(admin_resolver) is True


def test_other_namespaces_are_not_admin_resolvers() -> None:
    shop_urls = ([path("ok/", lambda request: None, name="ok")], "shop")
    resolver = get_resolver(_urlconf([path("shop/", include(shop_urls))]))
    (shop_resolver,) = resolver.url_patterns
    assert is_admin_resolver(shop_resolver) is False


def test_mounted_admin_sites_returns_each_site_with_its_prefix() -> None:
    default = AdminSite()
    backoffice = AdminSite(name="backoffice")
    staff_urls = ([path("backoffice/", backoffice.urls)], "staff")
    resolver = get_resolver(
        _urlconf(
            [
                path("ok/", lambda request: None, name="ok"),
                path("admin/", default.urls),
                path("staff/", include(staff_urls)),
            ]
        )
    )
    assert mounted_admin_sites(resolver) == [
        ("admin:", default),
        ("staff:backoffice:", backoffice),
    ]


def test_mounted_admin_sites_tells_apart_sites_sharing_a_name() -> None:
    """Sites are matched by identity: a name is not unique."""
    mounted = AdminSite()
    AdminSite()
    resolver = get_resolver(_urlconf([path("admin/", mounted.urls)]))
    assert mounted_admin_sites(resolver) == [("admin:", mounted)]


def test_mounted_admin_sites_returns_a_site_mounted_twice_once() -> None:
    backoffice = AdminSite(name="backoffice")
    resolver = get_resolver(
        _urlconf(
            [path("backoffice/", backoffice.urls), path("again/", backoffice.urls)]
        )
    )
    assert mounted_admin_sites(resolver) == [("backoffice:", backoffice)]


def test_admin_namespace_without_an_admin_site_is_ignored() -> None:
    """An ``admin`` app namespace that is not an ``AdminSite`` mounts nothing."""
    lookalike_urls = ([path("ok/", lambda request: None, name="ok")], "admin")
    resolver = get_resolver(_urlconf([path("admin/", include(lookalike_urls))]))
    assert mounted_admin_sites(resolver) == []
