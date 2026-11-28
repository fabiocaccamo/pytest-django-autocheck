"""Check: models are instantiable, stringifiable and savable.

For every concrete, managed model of a *project* app a valid instance is
generated (and persisted) through the shared generator, then ``str()`` and
``repr()`` are exercised. Failures are reported per model, each with the
original exception, so a single broken model does not hide the others.
Third-party and ``django.contrib`` models are skipped: they are not the
project's responsibility and random data could trip their own constraints.
Models defined inside a ``tests`` package (a top-level ``tests/`` or an
app-level ``{app}/tests/``) are skipped as well: they are support models for
the project's own test suite, not production models.

Models listed in the ``PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE`` setting are
skipped with an ``INFO`` finding: it is the escape hatch for models whose
domain constraints can never be satisfied by generated data. A model with a
callable configured in ``PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES`` is never
excluded: the factory makes it checkable, so it wins over the exclusion.

The generation is generic: it prefers the project's own ``factory_boy``
factories when present and falls back to ``model_bakery``, which resolves
required fields and foreign keys recursively, with no assumption about the
project under inspection. A project factories module that fails to import is
reported once, on the module, and no instance is built: every model would
otherwise fail with the same misattributed error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import apps
from django.db import transaction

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
from pytest_django_autocheck.registry import BaseCheck, Finding

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from django.apps.config import AppConfig
    from django.db.models import Model


class ModelsCheck(BaseCheck):
    name = "models"

    def run(self, app_configs: Sequence[AppConfig] | None) -> list[Finding]:
        findings: list[Finding] = []
        # A configured factory wins over the exclusion: it makes the model
        # checkable after all.
        excluded = excluded_model_labels() - set(validated_model_factory_paths())
        # A broken factories module would fail every instance built with it:
        # report it once, on the module, and build nothing.
        broken_factories = broken_factories_module_findings(self.name)
        if broken_factories:
            return broken_factories
        for model in self._iter_models(app_configs):
            target = f"{model._meta.app_label}.{model.__name__}"
            if model._meta.label_lower in excluded:
                findings.append(
                    Finding(
                        self.name,
                        "INFO",
                        target,
                        "excluded by the PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE "
                        "setting, skipping.",
                    )
                )
                continue
            # Each DB-touching step runs in its own savepoint: on databases
            # like PostgreSQL a failed query aborts the whole transaction, so
            # without the savepoint one broken model would cascade "you can't
            # execute queries until the end of the 'atomic' block" errors
            # onto every model checked after it.
            try:
                with transaction.atomic():
                    instance = make_instance(model)
            except Exception as error:  # noqa: BLE001 - reported as a finding
                findings.append(
                    Finding(
                        self.name,
                        "ERROR",
                        target,
                        f"Could not create/save an instance: {error}",
                        error,
                    )
                )
                continue
            for represent in (str, repr):
                findings.extend(self._check_representation(instance, represent, target))
        return findings

    def _check_representation(
        self, instance: Model, represent: Callable[[Model], str], target: str
    ) -> list[Finding]:
        try:
            with transaction.atomic():
                represent(instance)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"{represent.__name__}() raised an exception: {error}",
                    error,
                )
            ]
        return []

    @staticmethod
    def _iter_models(
        app_configs: Sequence[AppConfig] | None,
    ) -> Iterator[type[Model]]:
        allowed = inspected_labels(app_configs)
        for model in apps.get_models():
            options = model._meta
            if options.proxy or not options.managed or options.swapped:
                continue
            if options.app_label not in allowed:
                continue
            if is_test_support_model(model):
                continue
            yield model
