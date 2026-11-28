"""Tests for the shared HTTP helpers."""

import types

from pytest_django_autocheck.checks.shared.http import same_path_redirect


def _response(status_code: int, location: str | None = None) -> types.SimpleNamespace:
    headers = {} if location is None else {"Location": location}
    return types.SimpleNamespace(status_code=status_code, headers=headers)


def test_non_redirect_response_is_not_a_same_path_redirect() -> None:
    assert same_path_redirect(_response(200), "/page/") is None


def test_redirect_changing_only_the_scheme_is_reported() -> None:
    response = _response(301, "https://testserver/page/")
    assert same_path_redirect(response, "/page/") == "https://testserver/page/"


def test_redirect_changing_only_the_host_is_reported() -> None:
    response = _response(302, "https://www.testserver/page/")
    assert same_path_redirect(response, "/page/") == "https://www.testserver/page/"


def test_redirect_to_another_path_is_the_view_own_decision() -> None:
    assert same_path_redirect(_response(302, "/login/"), "/page/") is None


def test_same_path_redirect_adding_a_query_string_is_the_view_own_decision() -> None:
    assert same_path_redirect(_response(302, "/page/?next=/"), "/page/") is None


def test_redirect_without_a_location_is_not_a_same_path_redirect() -> None:
    assert same_path_redirect(_response(302), "/page/") is None
