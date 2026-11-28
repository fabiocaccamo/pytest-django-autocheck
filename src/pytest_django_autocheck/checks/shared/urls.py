"""Shared URLconf helpers for the checks that walk the URL resolvers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls.resolvers import URLResolver

if TYPE_CHECKING:
    from django.contrib.admin import AdminSite


def nested_namespace_prefix(namespace_prefix: str, resolver: URLResolver) -> str:
    """Return the prefix qualifying the names declared under ``resolver``.

    ``reverse()`` needs the chain of namespaces (``"shop:api:"``) in front of
    a pattern name; a resolver without a namespace leaves the prefix as is.
    """
    namespace = resolver.namespace
    return f"{namespace_prefix}{namespace}:" if namespace else namespace_prefix


_ADMIN_APP_NAME = "admin"


def is_admin_resolver(resolver: URLResolver) -> bool:
    """Return whether ``resolver`` mounts an admin site, whatever its name.

    Every ``AdminSite.urls`` shares the ``admin`` application namespace; the
    instance namespace is the site's own name (``admin`` by default).
    """
    return resolver.app_name == _ADMIN_APP_NAME


def mounted_admin_sites(
    resolver: URLResolver, namespace_prefix: str = ""
) -> list[tuple[str, AdminSite]]:
    """Return every admin site mounted under ``resolver``, with its prefix.

    The prefix (``"backoffice:"``, or ``"staff:backoffice:"`` for a site
    included under a parent namespace) is what ``reverse()`` needs in front
    of an admin URL name. A site mounted more than once is returned once,
    with the prefix of its first mount.
    """
    mounted: list[tuple[str, AdminSite]] = []
    for pattern in resolver.url_patterns:
        if not isinstance(pattern, URLResolver):
            continue
        nested_prefix = nested_namespace_prefix(namespace_prefix, pattern)
        if is_admin_resolver(pattern):
            site = _admin_site_of(pattern)
            found = [] if site is None else [(nested_prefix, site)]
        else:
            found = mounted_admin_sites(pattern, nested_prefix)
        known_sites = [site for _prefix, site in mounted]
        mounted.extend(
            (prefix, site) for prefix, site in found if site not in known_sites
        )
    return mounted


def _admin_site_of(resolver: URLResolver) -> AdminSite | None:
    """Return the admin site whose URLs ``resolver`` includes.

    ``AdminSite.get_urls()`` wraps each of the site's own views in a callable
    that carries the site as ``admin_site``.
    """
    for pattern in resolver.url_patterns:
        site = getattr(getattr(pattern, "callback", None), "admin_site", None)
        if site is not None:
            return site
    return None
