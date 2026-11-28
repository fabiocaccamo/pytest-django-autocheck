"""Check: every project DRF serializer can build its fields.

A serializer whose ``Meta.fields`` references a renamed or removed model field
fails only when its ``fields`` are built, typically on the first request. This
check imports the ``serializers`` module of every project app (``<app>.
serializers`` and ``<app>.api.serializers``), finds the serializer classes it
defines and forces each one to build its fields, surfacing those errors at test
time.

The check is a no-op when Django REST Framework is not installed. Abstract base
serializers (no ``Meta.model`` and no declared fields) and serializers merely
imported into the module are skipped. An app without a serializers module is
skipped, while a serializers module that exists but fails to import is
reported.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from pytest_django_autocheck.checks.shared.modules import import_optional_module
from pytest_django_autocheck.checks.shared.scope import project_apps
from pytest_django_autocheck.registry import BaseCheck, Finding

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from types import ModuleType

    from django.apps.config import AppConfig


class SerializersCheck(BaseCheck):
    name = "serializers"

    def run(self, app_configs: Sequence[AppConfig] | None) -> list[Finding]:
        base = self._serializer_base()
        if base is None:
            return []
        findings: list[Finding] = []
        for app_config in project_apps(app_configs):
            for module_name in (
                f"{app_config.name}.serializers",
                f"{app_config.name}.api.serializers",
            ):
                findings.extend(self._check_module(module_name, base))
        return findings

    def _check_module(self, module_name: str, base: type) -> list[Finding]:
        try:
            module = import_optional_module(module_name)
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "ERROR",
                    module_name,
                    f"could not import the module: {type(error).__name__}: {error}",
                    error,
                )
            ]
        if module is None:
            return []
        findings: list[Finding] = []
        for serializer_class in self._collect_serializers(module, base):
            findings.extend(self._check_serializer(serializer_class))
        return findings

    def _check_serializer(self, serializer_class: type) -> list[Finding]:
        target = f"{serializer_class.__module__}.{serializer_class.__qualname__}"
        try:
            serializer_class().fields  # noqa: B018 - builds the field set
        except Exception as error:  # noqa: BLE001 - reported as a finding
            return [
                Finding(
                    self.name,
                    "ERROR",
                    target,
                    f"could not build the serializer fields: {error}",
                    error,
                )
            ]
        return []

    @staticmethod
    def _serializer_base() -> type | None:
        try:
            module = importlib.import_module("rest_framework.serializers")
        except ImportError:
            return None
        return module.Serializer

    @staticmethod
    def _collect_serializers(module: ModuleType, base: type) -> Iterator[type]:
        for member in vars(module).values():
            if not (
                isinstance(member, type)
                and issubclass(member, base)
                and member is not base
            ):
                continue
            if member.__module__ != module.__name__:
                continue
            meta_model = getattr(getattr(member, "Meta", None), "model", None)
            declared = getattr(member, "_declared_fields", {})
            if meta_model is None and not declared:
                continue
            yield member
