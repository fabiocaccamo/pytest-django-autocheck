"""Shared pytest fixtures for the plugin test suite.

pytest-django handles Django setup via DJANGO_SETTINGS_MODULE (configured in
pyproject.toml), so this file only holds project-wide fixtures.
"""

import sys

import pytest

pytest_plugins = ["pytester"]

_BROKEN_FACTORIES_APP = "autocheck_broken_factories_app"


@pytest.fixture
def broken_factories_module(tmp_path, monkeypatch):
    """Make factory discovery find a ``factories`` module that fails to import.

    Yields the dotted name of the broken module.
    """
    from pytest_django_autocheck.checks.shared import builders

    app_dir = tmp_path / _BROKEN_FACTORIES_APP
    app_dir.mkdir()
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "factories.py").write_text(
        "from factory import NoSuchFactoryBase\n", encoding="utf-8"
    )
    module_name = f"{_BROKEN_FACTORIES_APP}.factories"
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(
        builders, "_factories_module_names", lambda: iter([module_name])
    )
    builders._discover_factories.cache_clear()
    yield module_name
    builders._discover_factories.cache_clear()
    sys.modules.pop(_BROKEN_FACTORIES_APP, None)
