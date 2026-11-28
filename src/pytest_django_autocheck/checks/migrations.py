"""Check: migrations are reversible, complete and applicable.

For every migration of a *project* app on disk (squash ``replaces`` excluded)
the operations are inspected for reversibility. ``RunPython``/``RunSQL``
operations without an explicit reverse raise ``IrreversibleError`` when rolled
back and are reported as ``ERROR``; the same operations using an explicit no-op
reverse (``RunPython.noop`` / ``RunSQL.noop``) are reported separately as
``WARNING`` because they reverse silently but may drop data. Third-party and
``django.contrib`` migrations are skipped: some legitimately ship irreversible
data migrations the project does not own, so flagging them would be noise.

The check also detects *missing* migrations: when a project app has model
changes that are not captured by any migration on disk (the equivalent of
``makemigrations --check``), it is reported as ``ERROR`` because the schema
would drift on deploy. This static comparison is restricted to project apps so
third-party apps never produce noise.

The static inspections above rely only on the migration loader and never touch
a database. In addition, the check verifies migrations dynamically: it spawns a
short-lived subprocess that creates a throwaway database (isolated from the
suite's own test database), then applies every migration forward, reverses it
to zero and re-applies it forward again. Any failure in that cycle is reported
as ``ERROR``; if the environment cannot be set up, the throwaway database
cannot be isolated (a project configuring several databases, or Oracle) or the
probe times out, the dynamic step is skipped with a ``WARNING`` and never
breaks the suite. A throwaway database the probe could not destroy is reported
as a ``WARNING`` too.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from typing import TYPE_CHECKING

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, connections
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import RunPython, RunSQL
from django.db.migrations.state import ProjectState

from pytest_django_autocheck.checks.probe import (
    EXIT_OK,
    EXIT_SETUP_ERROR,
    EXIT_TEARDOWN_ERROR,
    EXIT_TIMEOUT,
    PROBE_COMMAND,
    PROBE_DEADLINE_ENV,
    TEST_NAME_SUFFIX,
    isolation_refusal,
)
from pytest_django_autocheck.checks.shared.scope import inspected_labels
from pytest_django_autocheck.registry import BaseCheck, Finding
from pytest_django_autocheck.settings import get_setting

# Extra seconds the parent waits beyond the probe's own deadline, so the probe
# can self-abort and destroy its throwaway database before the parent has to
# kill it (which would leak the database).
_PROBE_TIMEOUT_BUFFER = 30

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from django.apps.config import AppConfig
    from django.db.migrations.migration import Migration
    from django.db.migrations.operations.base import Operation


class MigrationsCheck(BaseCheck):
    name = "migrations"
    # The static inspection never queries and the dynamic probe owns its own
    # throwaway database in a subprocess: the suite's test database is unused.
    requires_db = False

    def run(self, app_configs: Sequence[AppConfig] | None) -> list[Finding]:
        loader = MigrationLoader(None, ignore_no_migrations=True)
        replaced = self._replaced_keys(loader.replacements)
        allowed = inspected_labels(app_configs)

        findings: list[Finding] = []
        for key, migration in self._iter_targets(
            loader.disk_migrations, replaced, allowed
        ):
            app_label, name = key
            target = f"{app_label}.{name}"
            findings.extend(self._inspect(migration.operations, target))

        findings.extend(self._detect_missing(loader, allowed))
        findings.extend(self._inspect_database())
        return findings

    def _detect_missing(
        self, loader: MigrationLoader, allowed: set[str]
    ) -> list[Finding]:
        autodetector = MigrationAutodetector(
            loader.project_state(),
            ProjectState.from_apps(apps),
        )
        changes = autodetector.changes(graph=loader.graph)
        return [
            self._missing_finding(app_label, migrations)
            for app_label, migrations in sorted(changes.items())
            if app_label in allowed
        ]

    def _missing_finding(
        self, app_label: str, migrations: Sequence[Migration]
    ) -> Finding:
        operations = [
            type(operation).__name__
            for migration in migrations
            for operation in migration.operations
        ]
        summary = ", ".join(operations)
        return Finding(
            self.name,
            "ERROR",
            app_label,
            "model changes are not captured by a migration; run "
            f"'makemigrations {app_label}' ({summary}).",
        )

    def _inspect_database(self) -> list[Finding]:
        timeout = self._probe_timeout()
        refusal = isolation_refusal(connection, connections)
        if refusal is not None:
            return [self._skipped_finding(refusal)]
        env = self._subprocess_env()
        if env is None:
            return [
                Finding(
                    self.name,
                    "WARNING",
                    "database",
                    "Django settings are configured without a settings module "
                    "(settings.configure()), so the dynamic migration check "
                    "cannot run in a subprocess; skipping.",
                )
            ]
        env[PROBE_DEADLINE_ENV] = str(timeout)
        try:
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-c", PROBE_COMMAND],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=timeout + _PROBE_TIMEOUT_BUFFER,
            )
        except subprocess.TimeoutExpired as error:
            return [
                self._timeout_finding(
                    timeout,
                    "the probe had to be killed, so its throwaway database "
                    f"(named with an '{TEST_NAME_SUFFIX}_<pid>' suffix) may "
                    "have been left behind",
                    error,
                )
            ]
        except OSError as error:
            return [
                Finding(
                    self.name,
                    "WARNING",
                    "database",
                    f"could not launch the migration probe, skipping ({error}).",
                    error,
                )
            ]
        return self._probe_findings(result, timeout)

    def _probe_findings(
        self, result: subprocess.CompletedProcess[str], timeout: float
    ) -> list[Finding]:
        """Turn the probe's exit code and output into findings."""
        if result.returncode == EXIT_OK:
            return []

        message = (result.stderr or result.stdout or "").strip()
        if result.returncode == EXIT_TIMEOUT:
            return [self._timeout_finding(timeout, message)]
        if result.returncode == EXIT_TEARDOWN_ERROR:
            return [
                Finding(
                    self.name,
                    "WARNING",
                    "database",
                    "migrations were verified dynamically, but the probe "
                    f"left its throwaway database behind ({message}).",
                )
            ]
        if result.returncode == EXIT_SETUP_ERROR:
            return [self._skipped_finding(message)]
        return [
            Finding(
                self.name,
                "ERROR",
                "database",
                "migrations could not be applied forward, reversed to zero "
                f"and re-applied on a temporary database ({message}).",
            )
        ]

    def _skipped_finding(self, reason: str) -> Finding:
        return Finding(
            self.name,
            "WARNING",
            "database",
            f"could not verify migrations dynamically, skipping ({reason}).",
        )

    def _timeout_finding(
        self, timeout: float, details: str, error: Exception | None = None
    ) -> Finding:
        """Report a timed out probe, whether it aborted itself or was killed."""
        suffix = f" ({details})" if details else ""
        return Finding(
            self.name,
            "WARNING",
            "database",
            f"the migration probe timed out, skipping ({timeout:g}s); set "
            "PYTEST_DJANGO_AUTOCHECK_MIGRATIONS_PROBE_TIMEOUT to raise the "
            f"limit{suffix}.",
            error,
        )

    @staticmethod
    def _probe_timeout() -> float:
        """Return the validated ``MIGRATIONS_PROBE_TIMEOUT`` setting."""
        value = get_setting("MIGRATIONS_PROBE_TIMEOUT")
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if not is_number or not math.isfinite(value) or value <= 0:
            raise ImproperlyConfigured(
                "PYTEST_DJANGO_AUTOCHECK_MIGRATIONS_PROBE_TIMEOUT must be a "
                f"positive number of seconds, got {value!r}."
            )
        return value

    @staticmethod
    def _subprocess_env() -> dict[str, str] | None:
        """Build the environment for the probe subprocess.

        The probe runs a fresh interpreter, so it must be told which settings
        module to load and where to import the project from. Both are derived
        from the running process (``settings.SETTINGS_MODULE`` and
        ``sys.path``) rather than relying on inherited environment variables,
        which are absent when settings come from ``pytest.ini``/``--ds`` or
        when the project uses a ``src`` layout. Returns ``None`` when settings
        were configured without a module, which the subprocess cannot import.
        """
        settings_module = settings.SETTINGS_MODULE
        if not settings_module:
            return None
        env = dict(os.environ)
        env["DJANGO_SETTINGS_MODULE"] = settings_module
        search_path = [entry for entry in sys.path if entry]
        existing = env.get("PYTHONPATH")
        if existing:
            search_path.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(search_path)
        return env

    @staticmethod
    def _replaced_keys(
        replacements: dict[tuple[str, str], object],
    ) -> set[tuple[str, str]]:
        replaced: set[tuple[str, str]] = set()
        for migration in replacements.values():
            replaced.update(migration.replaces)
        return replaced

    @staticmethod
    def _iter_targets(
        disk_migrations: dict[tuple[str, str], object],
        replaced: set[tuple[str, str]],
        allowed: set[str],
    ) -> Iterator[tuple[tuple[str, str], object]]:
        for key, migration in sorted(disk_migrations.items()):
            app_label, _name = key
            if key in replaced or app_label not in allowed:
                continue
            yield key, migration

    def _inspect(self, operations: Sequence[Operation], target: str) -> list[Finding]:
        findings: list[Finding] = []
        for index, operation in enumerate(operations):
            if isinstance(operation, RunPython):
                findings.extend(
                    self._inspect_reverse(
                        target,
                        is_irreversible=operation.reverse_code is None,
                        is_noop=operation.reverse_code is RunPython.noop,
                        label=self._describe_operation(
                            "RunPython", index, operation.code
                        ),
                    )
                )
            elif isinstance(operation, RunSQL):
                findings.extend(
                    self._inspect_reverse(
                        target,
                        is_irreversible=operation.reverse_sql is None,
                        is_noop=operation.reverse_sql == RunSQL.noop,
                        label=self._describe_operation("RunSQL", index),
                    )
                )
        return findings

    @staticmethod
    def _describe_operation(kind: str, index: int, code: object | None = None) -> str:
        """Name the operation by its index (and forward callable, if any).

        The index makes each finding unique and actionable when a migration
        contains several operations of the same kind, which would otherwise
        produce identical duplicate messages.
        """
        name = getattr(code, "__qualname__", "")
        suffix = f" ({name})" if name else ""
        return f"{kind} operation at index {index}{suffix}"

    def _inspect_reverse(
        self,
        target: str,
        *,
        is_irreversible: bool,
        is_noop: bool,
        label: str,
    ) -> list[Finding]:
        if is_irreversible:
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"{label} is irreversible (no reverse_code/reverse_sql).",
                )
            ]
        if is_noop:
            return [
                Finding(
                    self.name,
                    "WARNING",
                    target,
                    f"{label} reverses to a no-op: it is technically "
                    "reversible but may silently drop data.",
                )
            ]
        return []
