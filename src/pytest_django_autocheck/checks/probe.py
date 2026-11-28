"""Out-of-process probe that verifies migrations on a throwaway database.

This module is meant to be executed as a subprocess by the migrations check
(``python -c`` followed by :data:`PROBE_COMMAND`). Running it in a separate
process is what makes the dynamic verification possible: the parent pytest
process installs pytest-django's database blocker, which forbids any real
connection; a fresh interpreter has no such blocker and is free to create its
own isolated test database.

The probe creates a dedicated test database (named after the project's database
but with an ``_autocheck`` suffix plus the probe's PID, so it never collides
with the suite's own test database nor with sibling probes spawned by parallel
test runners such as pytest-xdist), applies every migration forward, reverses
the project's own migrations back to zero and applies them forward again.
Third-party and ``django.contrib`` apps are intentionally left applied: their
migrations are not the project's responsibility and some ship irreversible data
migrations that would otherwise break a foreign CI. The throwaway database is
destroyed afterwards, whatever the outcome; it can only be left behind when
the probe has to be killed (it cannot abort itself on platforms without
``SIGALRM``, e.g. Windows) or when destroying it fails, which is reported.

Only the ``default`` database is isolated, and only by its name, so the probe
refuses to run (see :func:`isolation_refusal`) on a project that configures
several databases, where a data migration routed to another alias would read
and write its real database, and on Oracle, which isolates tests by user and
tablespace instead of by database name.

Exit codes:

- ``0``: the forward/zero/forward cycle succeeded.
- ``1``: a migration could not be applied or reversed (reported as ``ERROR``).
- ``2``: the environment could not be set up, or the throwaway database
  could not be isolated (reported as ``WARNING`` so it never breaks a foreign
  CI).
- ``3``: the probe aborted itself at its deadline (reported as ``WARNING``).
- ``4``: the cycle succeeded but the throwaway database could not be
  destroyed (reported as ``WARNING``).

Creating the throwaway database both creates the database itself and applies
every migration to it, so a failure there is classified by its traceback:
frames inside ``django/db/migrations`` mean a migration failed (``ERROR``),
anything else (e.g. the database user lacks the CREATEDB privilege, common on
CI with pre-created databases) is an environment problem (``WARNING``).
"""

from __future__ import annotations

import os
import signal
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.backends.base.base import BaseDatabaseWrapper

EXIT_OK = 0
EXIT_MIGRATION_ERROR = 1
EXIT_SETUP_ERROR = 2
EXIT_TIMEOUT = 3
EXIT_TEARDOWN_ERROR = 4

TEST_NAME_SUFFIX = "_autocheck"

# Code the parent passes to ``python -c``. The probe is not run with ``-m``:
# importing the ``checks`` package already imports this module, and runpy
# warns on stderr (which ends up in the findings) when asked to run a module
# that is already imported.
PROBE_COMMAND = (
    "from pytest_django_autocheck.checks.probe import main; raise SystemExit(main())"
)

# Seconds the probe is allowed to run before it aborts itself; set by the
# parent so the probe can tear down its throwaway database in a ``finally``
# block instead of being killed and leaking it.
PROBE_DEADLINE_ENV = "PYTEST_DJANGO_AUTOCHECK_PROBE_DEADLINE"


class _ProbeTimeout(BaseException):
    """Raised inside the probe when its own deadline elapses.

    Not an ``Exception``: the alarm fires only once, so a broad ``except
    Exception`` in Django or in a data migration must not swallow it.
    """


def _raise_probe_timeout(signum: int, frame: object) -> None:
    raise _ProbeTimeout


def _arm_deadline() -> bool:
    """Arm a self-abort timer from ``PROBE_DEADLINE_ENV``; return whether set.

    Returns ``False`` (no deadline) when the variable is unset, not a positive
    number, or the platform has no ``SIGALRM`` (e.g. Windows), so the parent's
    own subprocess timeout remains the only guard there.
    """
    raw = os.environ.get(PROBE_DEADLINE_ENV)
    if not raw or not hasattr(signal, "SIGALRM"):
        return False
    try:
        seconds = float(raw)
    except ValueError:
        return False
    if seconds <= 0:
        return False
    signal.signal(signal.SIGALRM, _raise_probe_timeout)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    return True


def _cancel_deadline(armed: bool) -> None:
    if armed:
        signal.setitimer(signal.ITIMER_REAL, 0)


_MIGRATIONS_PATH_FRAGMENT = os.path.join("django", "db", "migrations") + os.sep


def _is_migration_failure(error: BaseException) -> bool:
    """Return ``True`` when the exception was raised while migrating.

    ``create_test_db`` fails both on environment problems (no CREATEDB
    privilege) and on broken migrations; only the latter walk through
    ``django/db/migrations`` frames, so the traceback tells them apart.
    """
    traceback = error.__traceback__
    while traceback is not None:
        if _MIGRATIONS_PATH_FRAGMENT in traceback.tb_frame.f_code.co_filename:
            return True
        traceback = traceback.tb_next
    return False


def isolated_test_name(base_name: str | None, token: str | None = None) -> str | None:
    """Return a dedicated test database name derived from ``base_name``.

    In-memory SQLite databases are returned untouched: each process gets its
    own private database, so no suffix is needed to avoid collisions. When a
    ``token`` is given (typically the probe's PID), it is appended so that
    concurrent probes never target the same database.
    """
    if base_name and base_name != ":memory:":
        suffix = TEST_NAME_SUFFIX
        if token:
            suffix = f"{suffix}_{token}"
        return f"{base_name}{suffix}"
    return base_name


def run_cycle(connection: BaseDatabaseWrapper) -> None:
    """Reverse the project's migrations to zero, then re-apply them forward.

    Only project apps are reversed; third-party and ``django.contrib`` apps are
    left applied so an irreversible migration the project does not own cannot
    fail the check.
    """
    from django.db.migrations.executor import MigrationExecutor

    from pytest_django_autocheck.checks.shared.scope import project_app_labels

    executor = MigrationExecutor(connection)
    graph_labels = {app_label for app_label, _name in executor.loader.graph.nodes}
    targets = sorted(project_app_labels() & graph_labels)
    executor.migrate([(label, None) for label in targets])

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def main() -> int:
    try:
        import django

        django.setup()
        from django.db import connection, connections
    except Exception as error:  # noqa: BLE001
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return EXIT_SETUP_ERROR

    refusal = isolation_refusal(connection, connections)
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return EXIT_SETUP_ERROR

    test_settings = connection.settings_dict.setdefault("TEST", {})
    base_name = test_settings.get("NAME") or connection.settings_dict.get("NAME")
    test_settings["NAME"] = isolated_test_name(base_name, str(os.getpid()))
    # A project disabling migrations for its tests (``TEST["MIGRATE"] =
    # False``) would get its tables from syncdb, and the forward step would
    # then fail on tables that already exist.
    test_settings["MIGRATE"] = True

    original_name = connection.settings_dict.get("NAME")
    armed = _arm_deadline()
    try:
        exit_code = _verify_migrations(connection)
    except _ProbeTimeout:
        exit_code = EXIT_TIMEOUT
    finally:
        _cancel_deadline(armed)
        is_cleaned_up = _destroy_throwaway_database(connection, original_name)
    if exit_code == EXIT_OK and not is_cleaned_up:
        return EXIT_TEARDOWN_ERROR
    return exit_code


def isolation_refusal(
    connection: BaseDatabaseWrapper, aliases: Iterable[str]
) -> str | None:
    """Return why the throwaway database cannot be isolated, ``None`` if it can.

    The probe isolates the ``default`` database alone, by pointing it at a
    dedicated test database name. The migrations check asks before spawning
    the probe, and the probe asks again before touching anything.
    """
    aliases = sorted(aliases)
    if len(aliases) > 1:
        return (
            f"the project configures several databases ({', '.join(aliases)}): "
            "only 'default' would be isolated, so a data migration could "
            "reach the real ones"
        )
    if connection.vendor == "oracle":
        return (
            "the Oracle backend isolates tests by user and tablespace, not by "
            "database name, so the throwaway database would share them with "
            "the suite's own test database"
        )
    return None


def _create_test_db_options() -> dict[str, object]:
    """Return the ``create_test_db`` arguments for the running Django."""
    import django

    options: dict[str, object] = {"verbosity": 0, "autoclobber": True}
    if django.VERSION < (6, 0):
        # Skip the (useless here) serialization of the database contents.
        # Django 6.0 no longer serializes at creation time and deprecates
        # the argument.
        options["serialize"] = False
    return options


def _verify_migrations(connection: BaseDatabaseWrapper) -> int:
    """Create the throwaway database, run the cycle and return the exit code."""
    try:
        connection.creation.create_test_db(**_create_test_db_options())
    except Exception as error:  # noqa: BLE001
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        if _is_migration_failure(error):
            return EXIT_MIGRATION_ERROR
        return EXIT_SETUP_ERROR

    try:
        run_cycle(connection)
    except Exception as error:  # noqa: BLE001
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return EXIT_MIGRATION_ERROR
    return EXIT_OK


def _destroy_throwaway_database(
    connection: BaseDatabaseWrapper, original_name: str | None
) -> bool:
    """Destroy the throwaway database, if it was created.

    Returns whether nothing is left behind. ``create_test_db`` points the
    connection at the throwaway database only once it exists, and migrates it
    afterwards: a failing or timed out migration therefore leaves it behind.
    While the name is unchanged there is nothing to destroy, and destroying
    would target the project's own database.
    """
    throwaway_name = connection.settings_dict.get("NAME")
    if throwaway_name == original_name:
        return True
    try:
        connection.creation.destroy_test_db(original_name, verbosity=0)
    except Exception as error:  # noqa: BLE001
        print(
            f"could not destroy the throwaway database {throwaway_name!r} "
            f"({type(error).__name__}: {error})",
            file=sys.stderr,
        )
        return False
    return True
