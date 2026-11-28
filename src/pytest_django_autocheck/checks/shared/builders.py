"""Generic instance generation shared by the models and admin checks.

The admin change-view check reuses the same mechanism used by the models check
to obtain a valid, saved instance for any model.

Generation strategy, in order of priority:

1. if the ``PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES`` setting maps the model
   to a dotted path, import and call that callable: it is the project's
   explicit recipe for models whose domain rules the generic strategies
   cannot satisfy, and it must return a saved instance;
2. if the project ships ``factory_boy`` factories (``<app>.factories`` or
   ``<app>.tests.factories``), use the matching factory: it already encodes the
   project's domain rules, so it avoids the false positives that random data
   would trigger on ``clean()``/validators/constraints;
3. otherwise fall back to ``model_bakery.baker.make()``, which resolves
   required fields and foreign keys recursively.

The discovery stays fully generic: it relies on the project's installed apps
and standard import, never on a fixed folder layout, and is a no-op when
``factory_boy`` is not installed in the project. Only project apps are
scanned, so a dependency's factories never get in the way; a project factories
module that exists but fails to import raises instead of silently falling
back to random data. The checks report such a module once per run, through
:func:`broken_factories_module_findings`, before building any instance.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from django.utils.module_loading import import_string

from pytest_django_autocheck.checks.shared.modules import (
    import_optional_module,
    import_optional_module_or_report,
)
from pytest_django_autocheck.checks.shared.scope import (
    configured_model_factory_paths,
    project_app_configs,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

    from django.db.models import Model

    from pytest_django_autocheck.registry import Finding


def make_instance(model: type[Model]) -> Model:
    """Create and persist a valid instance of ``model``.

    Uses the callable configured in ``MODELS_FACTORIES`` when one exists,
    then a discovered project factory, otherwise ``model_bakery``.
    Raises whatever exception generation triggers; callers are expected to
    wrap it into a :class:`~pytest_django_autocheck.registry.Finding`.
    """
    factory_path = configured_model_factory_paths().get(model._meta.label_lower)
    if factory_path is not None:
        return _call_configured_factory(model, factory_path)

    factory_class = _factory_for(model)
    if factory_class is not None:
        return factory_class.create()

    from model_bakery import baker

    return baker.make(model)


def _call_configured_factory(model: type[Model], path: str) -> Model:
    instance = import_string(path)()
    if not isinstance(instance, model) or instance.pk is None:
        raise ValueError(
            "the callable configured in "
            f"PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES for {model._meta.label} "
            f"({path}) must return a saved {model.__name__} instance."
        )
    return instance


def _factory_for(model: type[Model]) -> type | None:
    return _discover_factories().get(model)


@lru_cache(maxsize=1)
def _discover_factories() -> dict[type[Model], type]:
    """Map each model to the first project factory that builds it."""
    base = _factory_base()
    if base is None:
        return {}

    mapping: dict[type[Model], type] = {}
    for module_name in _factories_module_names():
        module = import_optional_module(module_name)
        if module is None:
            continue
        _collect_factories(module, base, mapping)
    return mapping


def broken_factories_module_findings(check_name: str) -> list[Finding]:
    """Report, for ``check_name``, the factories modules that fail to import.

    Checks call this once per run, before building any instance: a broken
    module is then reported once, targeting the module itself, instead of
    failing every instance built afterwards.
    """
    if _factory_base() is None:
        return []
    findings: list[Finding] = []
    for module_name in _factories_module_names():
        _module, module_findings = import_optional_module_or_report(
            check_name, module_name
        )
        findings.extend(module_findings)
    return findings


def _factories_module_names() -> Iterator[str]:
    for app_config in project_app_configs():
        yield f"{app_config.name}.factories"
        yield f"{app_config.name}.tests.factories"


def _factory_base() -> type | None:
    try:
        from factory.django import DjangoModelFactory
    except ImportError:
        return None
    return DjangoModelFactory


def _collect_factories(
    module: ModuleType,
    base: type,
    mapping: dict[type[Model], type],
) -> None:
    for member in vars(module).values():
        if not (
            isinstance(member, type) and issubclass(member, base) and member is not base
        ):
            continue
        model = getattr(getattr(member, "_meta", None), "model", None)
        if model is not None and model not in mapping:
            mapping[model] = member
