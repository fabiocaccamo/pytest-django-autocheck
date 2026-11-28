"""Tests for the plugin entry point and option registration."""

import os
import types
import warnings

import pytest
from _pytest.outcomes import Failed
from django.core.exceptions import ImproperlyConfigured

from pytest_django_autocheck import __version__, plugin
from pytest_django_autocheck.registry import (
    DuplicateCheckError,
    Finding,
    InvalidEntryPointError,
)


def test_version_is_exposed() -> None:
    assert isinstance(__version__, str)


def test_modifyitems_is_a_noop_when_disabled() -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=False, autocheck_only=[], autocheck_skip=[]
        )
    )
    items = ["sentinel"]
    plugin.pytest_collection_modifyitems(session=None, config=config, items=items)
    assert items == ["sentinel"]


def test_modifyitems_honors_only_and_skip(monkeypatch) -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True,
            autocheck_only=["imports", "models", "admin"],
            autocheck_skip=["models"],
        )
    )
    monkeypatch.setattr(
        plugin, "_build_item", lambda session, check: f"item::{check.name}"
    )
    items: list[object] = []
    plugin.pytest_collection_modifyitems(session="session", config=config, items=items)
    assert items == ["item::imports", "item::admin"]


@pytest.mark.parametrize(
    ("only", "skip", "expected"),
    [
        (["imports"], [], ["item::imports"]),
        (["imports", "urls"], ["urls"], ["item::imports"]),
    ],
)
def test_modifyitems_runs_when_only_or_skip_is_given_without_autocheck(
    monkeypatch, only, skip, expected
) -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=False, autocheck_only=only, autocheck_skip=skip
        )
    )
    monkeypatch.setattr(
        plugin, "_build_item", lambda session, check: f"item::{check.name}"
    )
    items: list[object] = []
    plugin.pytest_collection_modifyitems(session="session", config=config, items=items)
    assert items == expected


def test_modifyitems_reports_unknown_check_names_as_usage_errors() -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True, autocheck_only=["admins"], autocheck_skip=[]
        )
    )
    with pytest.raises(pytest.UsageError, match="unknown autocheck only.*admins"):
        plugin.pytest_collection_modifyitems(session="session", config=config, items=[])


def test_modifyitems_reports_missing_settings_as_usage_errors(monkeypatch) -> None:
    def unconfigured(only, skip):
        raise ImproperlyConfigured("settings are not configured")

    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True, autocheck_only=[], autocheck_skip=[]
        )
    )
    monkeypatch.setattr(plugin, "get_checks", unconfigured)
    with pytest.raises(pytest.UsageError, match="settings are not configured"):
        plugin.pytest_collection_modifyitems(session="session", config=config, items=[])


@pytest.mark.parametrize(
    "error",
    [
        DuplicateCheckError("a check named 'admin' is already registered."),
        InvalidEntryPointError("entry point 'broken' must provide a check."),
    ],
)
def test_modifyitems_reports_registration_errors_as_usage_errors(
    monkeypatch, error
) -> None:
    def unregistrable(only, skip):
        raise error

    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True, autocheck_only=[], autocheck_skip=[]
        )
    )
    monkeypatch.setattr(plugin, "get_checks", unregistrable)
    with pytest.raises(pytest.UsageError, match=str(error)):
        plugin.pytest_collection_modifyitems(session="session", config=config, items=[])


def test_modifyitems_warns_when_no_project_app_is_detected(monkeypatch) -> None:
    from pytest_django_autocheck.checks.shared import scope

    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True, autocheck_only=["urls"], autocheck_skip=[]
        )
    )
    monkeypatch.setattr(
        plugin, "_build_item", lambda session, check: f"item::{check.name}"
    )
    monkeypatch.setattr(scope, "project_app_labels", lambda: set())
    items: list[object] = []
    with pytest.warns(plugin.AutocheckWarning, match="no project app was detected"):
        plugin.pytest_collection_modifyitems(
            session="session", config=config, items=items
        )
    assert items == ["item::urls"]


def test_no_project_app_warning_is_never_raised_as_an_error(monkeypatch) -> None:
    """Under ``-W error`` the collection hook must warn, not abort the session."""
    from pytest_django_autocheck.checks.shared import scope

    monkeypatch.setattr(scope, "project_app_labels", lambda: set())
    with pytest.warns(plugin.AutocheckWarning, match="no project app was detected"):
        warnings.simplefilter("error")
        plugin._warn_when_no_project_app_is_detected()


def test_modifyitems_does_not_warn_when_project_apps_are_detected(
    monkeypatch, recwarn
) -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=True, autocheck_only=["urls"], autocheck_skip=[]
        )
    )
    monkeypatch.setattr(
        plugin, "_build_item", lambda session, check: f"item::{check.name}"
    )
    plugin.pytest_collection_modifyitems(session="session", config=config, items=[])
    autocheck_warnings = [
        warning for warning in recwarn if warning.category is plugin.AutocheckWarning
    ]
    assert autocheck_warnings == []


def test_skip_alone_implies_autocheck() -> None:
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            autocheck=False, autocheck_only=[], autocheck_skip=["templates"]
        )
    )
    assert plugin._is_autocheck_requested(config) is True


def test_autocheck_items_are_injected(pytestconfig) -> None:
    # The library dogfoods its own plugin: --autocheck is enabled in addopts,
    # so the session must contain one synthetic item per built-in check.
    assert pytestconfig.option.autocheck is True


def test_autocheck_items_carry_the_autocheck_marker(request) -> None:
    items = [
        item for item in request.session.items if item.name.startswith("autocheck[")
    ]
    assert items
    assert all(item.get_closest_marker("autocheck") for item in items)


def test_make_callobj_requests_db_only_when_needed() -> None:
    import inspect

    class NeedsDb:
        name = "needs"
        requires_db = True

    class NoDb:
        name = "nodb"
        requires_db = False

    class Legacy:
        name = "legacy"  # no requires_db attribute: defaults to True

    assert "db" in inspect.signature(plugin._make_callobj(NeedsDb())).parameters
    assert "db" in inspect.signature(plugin._make_callobj(Legacy())).parameters
    assert not inspect.signature(plugin._make_callobj(NoDb())).parameters


def test_configure_registers_marker_and_warning_filter() -> None:
    lines: list[tuple[str, str]] = []

    class FakeConfig:
        def addinivalue_line(self, name, line):
            lines.append((name, line))

    plugin.pytest_configure(FakeConfig())
    names = [name for name, _line in lines]
    assert "markers" in names
    assert (
        "filterwarnings",
        "always::pytest_django_autocheck.plugin.AutocheckWarning",
    ) in lines


def test_autocheck_warning_is_not_promoted_to_error(pytestconfig) -> None:
    # The dogfooding run would already fail if the always filter were missing
    # under -W error; assert the filter is effectively registered.
    assert "always::pytest_django_autocheck.plugin.AutocheckWarning" in (
        pytestconfig.getini("filterwarnings")
    )


def test_run_check_item_passes_when_no_findings() -> None:
    class Clean:
        name = "clean"

        def run(self, app_configs):
            return []

    plugin._run_check_item(Clean())


def test_run_check_item_warns_on_non_error_findings() -> None:
    class Warning_:
        name = "warner"

        def run(self, app_configs):
            return [Finding("warner", "WARNING", "t", "just a warning")]

    with pytest.warns(plugin.AutocheckWarning, match="just a warning"):
        plugin._run_check_item(Warning_())


def test_run_check_item_fails_on_error() -> None:
    class Failing:
        name = "failing"

        def run(self, app_configs):
            return [Finding("failing", "ERROR", "app.Model", "boom")]

    with pytest.raises(Failed):
        plugin._run_check_item(Failing())


def test_run_check_item_reports_warnings_alongside_errors() -> None:
    class Mixed:
        name = "mixed"

        def run(self, app_configs):
            return [
                Finding("mixed", "ERROR", "app.Model", "boom"),
                Finding("mixed", "WARNING", "app.Other", "careful"),
            ]

    with (
        pytest.warns(plugin.AutocheckWarning, match="careful"),
        pytest.raises(Failed, match="boom") as excinfo,
    ):
        plugin._run_check_item(Mixed())
    # The warning is already emitted above: the failure lists errors only.
    assert "careful" not in str(excinfo.value)


_MANAGE_PY = (
    "#!/usr/bin/env python\n"
    "import os\n"
    "def main():\n"
    "    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'myproject.settings')\n"
)


class _FakeConfig:
    def __init__(self, ini_value="", raises=False):
        self._ini_value = ini_value
        self._raises = raises

    def getini(self, name):
        if self._raises:
            raise KeyError(name)
        return self._ini_value


def _clear_settings_env(monkeypatch) -> None:
    monkeypatch.delenv(plugin._SETTINGS_ENV, raising=False)


def test_read_settings_module_parses_manage_py(tmp_path) -> None:
    manage = tmp_path / "manage.py"
    manage.write_text(_MANAGE_PY, encoding="utf-8")
    assert plugin._read_settings_module(manage) == "myproject.settings"


def test_read_settings_module_returns_none_without_match(tmp_path) -> None:
    manage = tmp_path / "manage.py"
    manage.write_text("print('hello')\n", encoding="utf-8")
    assert plugin._read_settings_module(manage) is None


def test_read_settings_module_returns_none_on_oserror(tmp_path) -> None:
    missing = tmp_path / "does_not_exist.py"
    assert plugin._read_settings_module(missing) is None


def test_find_manage_py_locates_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "manage.py").write_text(_MANAGE_PY, encoding="utf-8")
    found = plugin._find_manage_py([])
    assert found == tmp_path / "manage.py"


def test_find_manage_py_searches_arg_parents(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "manage.py").write_text(_MANAGE_PY, encoding="utf-8")
    nested = tmp_path / "app" / "tests"
    nested.mkdir(parents=True)
    found = plugin._find_manage_py([str(nested / "test_x.py"), "-v"])
    assert found == tmp_path / "manage.py"


def test_find_manage_py_returns_none_when_absent(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert plugin._find_manage_py([]) is None


def test_autodiscover_settings_sets_env_and_path(tmp_path, monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(plugin.sys, "path", list(plugin.sys.path))
    (tmp_path / "manage.py").write_text(_MANAGE_PY, encoding="utf-8")

    plugin._autodiscover_settings([])

    assert os.environ[plugin._SETTINGS_ENV] == "myproject.settings"
    assert str(tmp_path) in plugin.sys.path

    # A second call is a no-op for sys.path (already present).
    plugin._autodiscover_settings([])
    assert plugin.sys.path.count(str(tmp_path)) == 1


def test_autodiscover_settings_noop_without_manage_py(tmp_path, monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    plugin._autodiscover_settings([])
    assert plugin._SETTINGS_ENV not in os.environ


def test_autodiscover_settings_noop_without_settings(tmp_path, monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "manage.py").write_text("print('hi')\n", encoding="utf-8")
    plugin._autodiscover_settings([])
    assert plugin._SETTINGS_ENV not in os.environ


def test_settings_already_configured_env(monkeypatch) -> None:
    monkeypatch.setenv(plugin._SETTINGS_ENV, "x.settings")
    assert plugin._settings_already_configured(_FakeConfig(), []) is True


def test_settings_already_configured_ds_arg(monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    assert (
        plugin._settings_already_configured(_FakeConfig(), ["--ds=x.settings"]) is True
    )
    assert plugin._settings_already_configured(_FakeConfig(), ["--ds"]) is True


def test_settings_already_configured_ini(monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    assert plugin._settings_already_configured(_FakeConfig("x.settings"), []) is True


def test_settings_already_configured_false(monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    assert plugin._settings_already_configured(_FakeConfig(""), []) is False


def test_settings_already_configured_getini_raises(monkeypatch) -> None:
    _clear_settings_env(monkeypatch)
    assert plugin._settings_already_configured(_FakeConfig(raises=True), []) is False


def test_load_initial_conftests_skips_without_autocheck(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(
        plugin, "_autodiscover_settings", lambda args: called.append(args)
    )
    plugin.pytest_load_initial_conftests(_FakeConfig(), None, ["-v"])
    assert called == []


def test_load_initial_conftests_skips_when_configured(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(
        plugin, "_autodiscover_settings", lambda args: called.append(args)
    )
    monkeypatch.setattr(
        plugin, "_settings_already_configured", lambda config, args: True
    )
    plugin.pytest_load_initial_conftests(_FakeConfig(), None, ["--autocheck"])
    assert called == []


def test_load_initial_conftests_discovers_when_unconfigured(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(
        plugin, "_autodiscover_settings", lambda args: called.append(args)
    )
    monkeypatch.setattr(
        plugin, "_settings_already_configured", lambda config, args: False
    )
    plugin.pytest_load_initial_conftests(_FakeConfig(), None, ["--autocheck"])
    assert called == [["--autocheck"]]


_SESSION_SETTINGS = """
SECRET_KEY = "autocheck-session-project"
DATABASES = {databases!r}
INSTALLED_APPS = {installed_apps!r}
ROOT_URLCONF = "session_urls"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
"""

_SESSION_URLS = """
from django.http import HttpResponse
from django.urls import path

urlpatterns = [path("ok/", lambda request: HttpResponse("ok"), name="ok")]
"""

_SESSION_DATABASE = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}

_SESSION_APPS = (
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "session_app",
)


@pytest.fixture
def run_session(pytester, monkeypatch):
    """Return a function running a real pytest session on a throwaway project.

    The hook-level tests above feed the plugin fake configs; these go through
    the real option parsing, collection and reporting, in a subprocess, on
    project shapes the plugin's own test project does not have.
    """

    def run(
        *args: str,
        installed_apps: tuple[str, ...] = _SESSION_APPS,
        databases: dict | None = None,
        addopts: str = "",
    ) -> pytest.RunResult:
        pytester.makepyfile(
            session_settings=_SESSION_SETTINGS.format(
                databases=databases or {"default": _SESSION_DATABASE},
                installed_apps=list(installed_apps),
            ),
            session_urls=_SESSION_URLS,
        )
        pytester.mkpydir("session_app")
        pytester.makeini(f"[pytest]\npythonpath = .\naddopts = {addopts}\n")
        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "session_settings")
        return pytester.runpytest_subprocess(*args)

    return run


def test_session_reports_an_unknown_check_name_as_a_usage_error(run_session) -> None:
    result = run_session("--autocheck-only=bogus")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*unknown autocheck only name(s): bogus*"])
    result.stdout.no_fnmatch_line("*INTERNALERROR*")


def test_session_runs_the_selected_check_without_the_autocheck_flag(
    run_session,
) -> None:
    result = run_session("--autocheck-only=urls")
    result.assert_outcomes(passed=1)


def test_session_collects_the_checks_when_addopts_only_skips_some(
    run_session,
) -> None:
    result = run_session("--collect-only", "-q", addopts="--autocheck-skip=templates")
    result.stdout.fnmatch_lines(["*autocheck?urls?*"])
    result.stdout.no_fnmatch_line("*autocheck?templates?*")


def test_session_passes_the_admin_check_without_the_admin_app(run_session) -> None:
    result = run_session("--autocheck-only=admin")
    result.assert_outcomes(passed=1)


def test_session_warns_and_passes_when_no_project_app_is_detected(
    run_session,
) -> None:
    result = run_session(
        "--autocheck-only=urls",
        installed_apps=("django.contrib.contenttypes", "django.contrib.auth"),
    )
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*no project app was detected*"])


def test_session_skips_the_dynamic_migration_check_on_several_databases(
    run_session,
) -> None:
    result = run_session(
        "--autocheck-only=migrations",
        databases={"default": _SESSION_DATABASE, "analytics": _SESSION_DATABASE},
    )
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*several databases (analytics, default)*"])
