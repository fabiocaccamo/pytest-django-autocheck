"""Tests for the out-of-process migration probe."""

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import django
import pytest

from pytest_django_autocheck.checks import probe

# Upper bound for the real probe subprocesses, so a hung probe fails its test
# instead of holding the runner.
_SUBPROCESS_TIMEOUT = 120

_requires_sigalrm = pytest.mark.skipif(
    not hasattr(probe.signal, "SIGALRM"),
    reason="the probe can only abort itself on platforms with SIGALRM",
)


def _fake_sigalrm(monkeypatch) -> tuple[list, list]:
    """Give ``probe.signal`` a working fake SIGALRM on every platform.

    Returns the recorded ``signal()`` and ``setitimer()`` calls. Keeps the
    timer tests runnable (and the arm/cancel lines covered) on Windows, where
    the real ``signal`` module has neither ``SIGALRM`` nor ``setitimer``.
    """
    signal_calls: list = []
    timer_calls: list = []
    monkeypatch.setattr(probe.signal, "SIGALRM", 14, raising=False)
    monkeypatch.setattr(probe.signal, "ITIMER_REAL", 0, raising=False)
    monkeypatch.setattr(probe.signal, "signal", lambda *args: signal_calls.append(args))
    monkeypatch.setattr(
        probe.signal,
        "setitimer",
        lambda which, seconds: timer_calls.append(seconds),
        raising=False,
    )
    return signal_calls, timer_calls


def test_isolated_test_name_for_file_database() -> None:
    assert probe.isolated_test_name("/tmp/db.sqlite3") == "/tmp/db.sqlite3_autocheck"


def test_isolated_test_name_with_token() -> None:
    assert (
        probe.isolated_test_name("/tmp/db.sqlite3", "4242")
        == "/tmp/db.sqlite3_autocheck_4242"
    )


def test_isolated_test_name_for_in_memory_database() -> None:
    assert probe.isolated_test_name(":memory:", "4242") == ":memory:"


def test_isolated_test_name_for_missing_name() -> None:
    assert probe.isolated_test_name(None) is None


def test_run_cycle_reverses_only_project_apps() -> None:
    executor = MagicMock()
    executor.loader.graph.nodes = {("auth", "0001"), ("exampleapp", "0001")}
    executor.loader.graph.leaf_nodes.return_value = [("exampleapp", "0001")]
    connection = MagicMock()

    with patch(
        "django.db.migrations.executor.MigrationExecutor",
        return_value=executor,
    ):
        probe.run_cycle(connection)

    reverse_call, forward_call = executor.migrate.call_args_list
    assert reverse_call.args[0] == [("exampleapp", None)]
    assert forward_call.args[0] == [("exampleapp", "0001")]


def test_run_cycle_reverses_nothing_without_project_apps() -> None:
    executor = MagicMock()
    executor.loader.graph.nodes = {("auth", "0001")}
    executor.loader.graph.leaf_nodes.return_value = [("auth", "0001")]
    connection = MagicMock()

    with patch(
        "django.db.migrations.executor.MigrationExecutor",
        return_value=executor,
    ):
        probe.run_cycle(connection)

    reverse_call, forward_call = executor.migrate.call_args_list
    assert reverse_call.args[0] == []
    assert forward_call.args[0] == [("auth", "0001")]


_THROWAWAY_NAME = "throwaway"


def _fake_connection(name: str) -> MagicMock:
    """Build a connection whose ``create_test_db`` behaves like Django's.

    Django points the connection at the test database once it exists, which
    is what tells the probe that there is something to destroy.
    """
    connection = MagicMock()
    connection.settings_dict = {"NAME": name, "TEST": {}}

    def create_test_db(**kwargs):
        connection.settings_dict["NAME"] = _THROWAWAY_NAME

    connection.creation.create_test_db.side_effect = create_test_db
    return connection


def _patch_django(
    connection: MagicMock,
    aliases: tuple[str, ...] = ("default",),
    version: tuple = django.VERSION,
):
    django_module = MagicMock()
    django_module.VERSION = version
    db_module = MagicMock()
    db_module.connection = connection
    db_module.connections = list(aliases)
    return patch.dict(
        "sys.modules",
        {"django": django_module, "django.db": db_module},
    )


def test_main_returns_setup_error_when_django_setup_fails() -> None:
    django_module = MagicMock()
    django_module.setup.side_effect = RuntimeError("no settings")
    with patch.dict("sys.modules", {"django": django_module}):
        assert probe.main() == probe.EXIT_SETUP_ERROR


def test_main_returns_ok_on_success() -> None:
    connection = _fake_connection(":memory:")
    with _patch_django(connection), patch.object(probe, "run_cycle"):
        assert probe.main() == probe.EXIT_OK
    connection.creation.create_test_db.assert_called_once()
    connection.creation.destroy_test_db.assert_called_once_with(":memory:", verbosity=0)


def test_main_returns_setup_error_when_create_fails_outside_migrations() -> None:
    connection = _fake_connection("db")
    connection.creation.create_test_db.side_effect = RuntimeError("permission denied")
    with _patch_django(connection):
        assert probe.main() == probe.EXIT_SETUP_ERROR
    # The database was never created: the connection still targets the
    # project's own database, which must never be destroyed.
    connection.creation.destroy_test_db.assert_not_called()


def test_main_returns_migration_error_when_create_fails_in_migrations() -> None:
    connection = _fake_connection("db")

    def broken_migration(*args, **kwargs):
        from django.db.migrations.operations import RunPython

        connection.settings_dict["NAME"] = _THROWAWAY_NAME
        RunPython("not a callable")

    connection.creation.create_test_db.side_effect = broken_migration
    with _patch_django(connection):
        assert probe.main() == probe.EXIT_MIGRATION_ERROR
    # The database exists by the time its migrations fail: it must not leak.
    connection.creation.destroy_test_db.assert_called_once_with("db", verbosity=0)


def test_is_migration_failure_true_for_migrations_frames() -> None:
    from django.db.migrations.operations import RunPython

    try:
        RunPython("not a callable")
    except Exception as error:  # noqa: BLE001
        assert probe._is_migration_failure(error) is True


def test_is_migration_failure_false_for_other_frames() -> None:
    try:
        raise ValueError("permission denied")
    except ValueError as error:
        assert probe._is_migration_failure(error) is False


def test_main_returns_migration_error_when_cycle_fails() -> None:
    connection = _fake_connection("db")
    with (
        _patch_django(connection),
        patch.object(probe, "run_cycle", side_effect=RuntimeError("irreversible")),
    ):
        assert probe.main() == probe.EXIT_MIGRATION_ERROR
    connection.creation.destroy_test_db.assert_called_once()


def test_main_reports_a_teardown_failure_after_a_successful_cycle(capsys) -> None:
    """A database left behind must not hide behind a green exit code."""
    connection = _fake_connection("db")
    connection.creation.destroy_test_db.side_effect = RuntimeError("late")
    with _patch_django(connection), patch.object(probe, "run_cycle"):
        assert probe.main() == probe.EXIT_TEARDOWN_ERROR
    error_output = capsys.readouterr().err
    assert f"could not destroy the throwaway database '{_THROWAWAY_NAME}'" in (
        error_output
    )
    assert "RuntimeError: late" in error_output


def test_main_keeps_the_migration_error_when_teardown_fails_too(capsys) -> None:
    connection = _fake_connection("db")
    connection.creation.destroy_test_db.side_effect = RuntimeError("late")
    with (
        _patch_django(connection),
        patch.object(probe, "run_cycle", side_effect=RuntimeError("irreversible")),
    ):
        assert probe.main() == probe.EXIT_MIGRATION_ERROR
    error_output = capsys.readouterr().err
    assert "RuntimeError: irreversible" in error_output
    assert "RuntimeError: late" in error_output


def test_create_test_db_skips_serialization_before_django_6() -> None:
    connection = _fake_connection("db")
    with (
        _patch_django(connection, version=(5, 2, 0, "final", 0)),
        patch.object(probe, "run_cycle"),
    ):
        assert probe.main() == probe.EXIT_OK
    connection.creation.create_test_db.assert_called_once_with(
        verbosity=0, autoclobber=True, serialize=False
    )


def test_create_test_db_omits_the_deprecated_serialize_from_django_6() -> None:
    connection = _fake_connection("db")
    with (
        _patch_django(connection, version=(6, 0, 0, "final", 0)),
        patch.object(probe, "run_cycle"),
    ):
        assert probe.main() == probe.EXIT_OK
    connection.creation.create_test_db.assert_called_once_with(
        verbosity=0, autoclobber=True
    )


def test_raise_probe_timeout_raises() -> None:
    with pytest.raises(probe._ProbeTimeout):
        probe._raise_probe_timeout(0, None)


def test_probe_timeout_is_not_swallowed_by_a_broad_except() -> None:
    """The timer fires once: ``except Exception`` must not eat the deadline."""
    assert not issubclass(probe._ProbeTimeout, Exception)


def test_arm_deadline_returns_false_without_env(monkeypatch) -> None:
    monkeypatch.delenv(probe.PROBE_DEADLINE_ENV, raising=False)
    assert probe._arm_deadline() is False


def test_arm_deadline_returns_false_for_invalid_value(monkeypatch) -> None:
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "not-a-number")
    _fake_sigalrm(monkeypatch)
    assert probe._arm_deadline() is False


def test_arm_deadline_returns_false_for_non_positive(monkeypatch) -> None:
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "0")
    _fake_sigalrm(monkeypatch)
    assert probe._arm_deadline() is False


def test_arm_deadline_arms_and_cancels_the_timer(monkeypatch) -> None:
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "300")
    signal_calls, timer_calls = _fake_sigalrm(monkeypatch)
    assert probe._arm_deadline() is True
    assert signal_calls == [(14, probe._raise_probe_timeout)]
    assert timer_calls == [300]
    probe._cancel_deadline(True)
    assert timer_calls == [300, 0]


def test_arm_deadline_honours_a_fraction_of_a_second(monkeypatch) -> None:
    """A deadline below one second must not be truncated to "no deadline"."""
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "0.5")
    _, timer_calls = _fake_sigalrm(monkeypatch)
    assert probe._arm_deadline() is True
    assert timer_calls == [0.5]


def test_arm_deadline_returns_false_without_sigalrm(monkeypatch) -> None:
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "300")
    monkeypatch.delattr(probe.signal, "SIGALRM", raising=False)
    assert probe._arm_deadline() is False


def test_main_returns_timeout_when_the_database_creation_times_out(
    monkeypatch,
) -> None:
    monkeypatch.delenv(probe.PROBE_DEADLINE_ENV, raising=False)
    connection = _fake_connection(":memory:")
    connection.creation.create_test_db.side_effect = probe._ProbeTimeout()
    with _patch_django(connection):
        assert probe.main() == probe.EXIT_TIMEOUT
    connection.creation.destroy_test_db.assert_not_called()


def test_main_destroys_the_database_when_its_migrations_time_out(
    monkeypatch,
) -> None:
    monkeypatch.delenv(probe.PROBE_DEADLINE_ENV, raising=False)
    connection = _fake_connection("db")

    def slow_migration(**kwargs):
        connection.settings_dict["NAME"] = _THROWAWAY_NAME
        raise probe._ProbeTimeout

    connection.creation.create_test_db.side_effect = slow_migration
    with _patch_django(connection):
        assert probe.main() == probe.EXIT_TIMEOUT
    connection.creation.destroy_test_db.assert_called_once_with("db", verbosity=0)


def test_main_returns_timeout_when_the_cycle_times_out(monkeypatch) -> None:
    monkeypatch.delenv(probe.PROBE_DEADLINE_ENV, raising=False)
    connection = _fake_connection("db")
    with (
        _patch_django(connection),
        patch.object(probe, "run_cycle", side_effect=probe._ProbeTimeout()),
    ):
        assert probe.main() == probe.EXIT_TIMEOUT
    connection.creation.destroy_test_db.assert_called_once()


def test_main_cancels_deadline_on_success(monkeypatch) -> None:
    monkeypatch.setenv(probe.PROBE_DEADLINE_ENV, "300")
    _, timer_calls = _fake_sigalrm(monkeypatch)
    connection = _fake_connection(":memory:")
    with _patch_django(connection), patch.object(probe, "run_cycle"):
        assert probe.main() == probe.EXIT_OK
    assert timer_calls == [300, 0]


_PROJECT_SETTINGS = """
from pathlib import Path

SECRET_KEY = "probe-project"
DATABASES = {{
    "default": {{
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(Path(__file__).parent / "db.sqlite3"),
        {default_options}
    }},
    {extra_databases}
}}
INSTALLED_APPS = ["django.contrib.contenttypes", "probe_app"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
"""

_INITIAL_MIGRATION = """
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Thing",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=50)),
            ],
        ),
    ]
"""

_BROKEN_MIGRATION = """
from django.db import migrations


def forward(apps, schema_editor):
    raise RuntimeError("boom in data migration")


class Migration(migrations.Migration):
    dependencies = [("probe_app", "0001_initial")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
"""

# Sleeps well past the deadline the tests give the probe, behind the kind of
# broad ``except`` that must not be able to swallow the probe's timeout.
_SLOW_MIGRATION = """
import time

from django.db import migrations


def forward(apps, schema_editor):
    try:
        time.sleep(60)
    except Exception:
        pass


class Migration(migrations.Migration):
    dependencies = [("probe_app", "0001_initial")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
"""

_MODELS = """
from django.db import models


class Thing(models.Model):
    name = models.CharField(max_length=50)
"""


def _run_probe_on_project(
    tmp_path,
    *,
    second_migration: str | None = None,
    default_options: str = "",
    extra_databases: str = "",
    deadline: str | None = None,
) -> subprocess.CompletedProcess:
    """Run the real probe, in a subprocess, on a throwaway Django project.

    ``second_migration`` is the source of a migration following the initial
    one; ``deadline`` is the number of seconds after which the probe aborts
    itself (no deadline by default).
    """
    app_dir = tmp_path / "probe_app"
    migrations_dir = app_dir / "migrations"
    migrations_dir.mkdir(parents=True)
    (tmp_path / "probe_settings.py").write_text(
        _PROJECT_SETTINGS.format(
            default_options=default_options, extra_databases=extra_databases
        ),
        encoding="utf-8",
    )
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "models.py").write_text(_MODELS, encoding="utf-8")
    (migrations_dir / "__init__.py").write_text("", encoding="utf-8")
    (migrations_dir / "0001_initial.py").write_text(
        _INITIAL_MIGRATION, encoding="utf-8"
    )
    if second_migration is not None:
        (migrations_dir / "0002_second.py").write_text(
            second_migration, encoding="utf-8"
        )
    env = dict(os.environ)
    env["DJANGO_SETTINGS_MODULE"] = "probe_settings"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), *(entry for entry in sys.path if entry)]
    )
    env.pop(probe.PROBE_DEADLINE_ENV, None)
    if deadline is not None:
        env[probe.PROBE_DEADLINE_ENV] = deadline
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe.PROBE_COMMAND],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=_SUBPROCESS_TIMEOUT,
    )


def _leftover_databases(tmp_path) -> list[str]:
    return sorted(path.name for path in tmp_path.glob("db.sqlite3*"))


def test_probe_succeeds_and_leaves_no_database_behind(tmp_path) -> None:
    result = _run_probe_on_project(tmp_path)
    assert result.returncode == probe.EXIT_OK, result.stderr
    # Whatever the probe writes to stderr ends up in the findings: the
    # interpreter must not warn about how the probe was launched.
    assert "RuntimeWarning" not in result.stderr
    assert _leftover_databases(tmp_path) == []


def test_probe_destroys_the_database_when_a_forward_migration_fails(
    tmp_path,
) -> None:
    result = _run_probe_on_project(tmp_path, second_migration=_BROKEN_MIGRATION)
    assert result.returncode == probe.EXIT_MIGRATION_ERROR
    assert "boom in data migration" in result.stderr
    assert _leftover_databases(tmp_path) == []


@_requires_sigalrm
def test_probe_aborts_itself_at_its_deadline_and_destroys_the_database(
    tmp_path,
) -> None:
    result = _run_probe_on_project(
        tmp_path, second_migration=_SLOW_MIGRATION, deadline="1"
    )
    assert result.returncode == probe.EXIT_TIMEOUT, result.stderr
    assert _leftover_databases(tmp_path) == []


@pytest.mark.parametrize(
    ("second_migration", "deadline", "exit_code"),
    [
        (None, None, probe.EXIT_OK),
        (_BROKEN_MIGRATION, None, probe.EXIT_MIGRATION_ERROR),
        pytest.param(_SLOW_MIGRATION, "1", probe.EXIT_TIMEOUT, marks=_requires_sigalrm),
    ],
    ids=["success", "failing-migration", "timeout"],
)
def test_probe_never_touches_the_project_database(
    tmp_path, second_migration, deadline, exit_code
) -> None:
    project_database = tmp_path / "db.sqlite3"
    content = b"the project's own database: the probe must leave it alone"
    project_database.write_bytes(content)
    result = _run_probe_on_project(
        tmp_path, second_migration=second_migration, deadline=deadline
    )
    assert result.returncode == exit_code, result.stderr
    assert project_database.read_bytes() == content
    assert _leftover_databases(tmp_path) == ["db.sqlite3"]


def test_isolation_refusal_accepts_a_single_isolable_database() -> None:
    connection = MagicMock(vendor="postgresql")
    assert probe.isolation_refusal(connection, ["default"]) is None


def test_isolation_refusal_refuses_several_databases() -> None:
    connection = MagicMock(vendor="postgresql")
    refusal = probe.isolation_refusal(connection, ["default", "analytics"])
    assert "several databases (analytics, default)" in refusal


def test_isolation_refusal_refuses_oracle() -> None:
    """Oracle ignores ``TEST["NAME"]``: the probe would share the suite's user."""
    connection = MagicMock(vendor="oracle")
    refusal = probe.isolation_refusal(connection, ["default"])
    assert "Oracle" in refusal


def test_main_refuses_projects_with_several_databases(capsys) -> None:
    connection = _fake_connection("db")
    with _patch_django(connection, aliases=("default", "analytics")):
        assert probe.main() == probe.EXIT_SETUP_ERROR
    assert "analytics, default" in capsys.readouterr().err
    connection.creation.create_test_db.assert_not_called()


def test_main_refuses_oracle(capsys) -> None:
    connection = _fake_connection("db")
    connection.vendor = "oracle"
    with _patch_django(connection):
        assert probe.main() == probe.EXIT_SETUP_ERROR
    assert "Oracle" in capsys.readouterr().err
    connection.creation.create_test_db.assert_not_called()


def test_probe_refuses_a_project_with_several_databases(tmp_path) -> None:
    result = _run_probe_on_project(
        tmp_path,
        extra_databases=(
            '"analytics": {"ENGINE": "django.db.backends.sqlite3", '
            '"NAME": str(Path(__file__).parent / "analytics.sqlite3")},'
        ),
    )
    assert result.returncode == probe.EXIT_SETUP_ERROR
    assert "several databases (analytics, default)" in result.stderr
    assert _leftover_databases(tmp_path) == []
    assert not (tmp_path / "analytics.sqlite3").exists()


def test_main_forces_migrations_on_the_throwaway_database() -> None:
    connection = _fake_connection("db")
    connection.settings_dict["TEST"]["MIGRATE"] = False
    with _patch_django(connection), patch.object(probe, "run_cycle"):
        assert probe.main() == probe.EXIT_OK
    assert connection.settings_dict["TEST"]["MIGRATE"] is True


def test_probe_succeeds_when_the_project_disables_test_migrations(tmp_path) -> None:
    result = _run_probe_on_project(
        tmp_path, default_options='"TEST": {"MIGRATE": False},'
    )
    assert result.returncode == probe.EXIT_OK, result.stderr
    assert _leftover_databases(tmp_path) == []
