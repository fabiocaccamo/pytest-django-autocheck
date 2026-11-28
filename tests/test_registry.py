"""Tests for the check registry and the common interface."""

import importlib
import importlib.metadata

import pytest

from pytest_django_autocheck.registry import (
    BaseCheck,
    CheckRegistrationError,
    CheckRegistry,
    DuplicateCheckError,
    Finding,
    InvalidEntryPointError,
    load_builtin_checks,
    load_entry_point_checks,
    registry,
)


class _FakeEntryPoint:
    name = "third_party"

    def __init__(self, obj):
        self._obj = obj

    def load(self):
        return self._obj


class _ThirdPartyCheck(BaseCheck):
    name = "third_party"

    def run(self, app_configs):
        return []


@pytest.fixture
def _entry_point(monkeypatch):
    """Reset the load flag and clean the registry after the test."""
    # The package's __init__ re-exports the ``registry`` instance, shadowing
    # the submodule attribute, so the module is resolved explicitly.
    registry_module = importlib.import_module("pytest_django_autocheck.registry")
    monkeypatch.setattr(registry_module, "_entry_points_loaded", False)
    yield
    registry._checks[:] = [
        check for check in registry._checks if check.name != "third_party"
    ]


def _fake_entry_points(monkeypatch, obj) -> None:
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group: [_FakeEntryPoint(obj)],
    )


def test_load_entry_point_checks_instantiates_classes(
    monkeypatch, _entry_point
) -> None:
    _fake_entry_points(monkeypatch, _ThirdPartyCheck)
    load_entry_point_checks()
    assert "third_party" in {check.name for check in registry.checks}


def test_load_entry_point_checks_accepts_instances(monkeypatch, _entry_point) -> None:
    _fake_entry_points(monkeypatch, _ThirdPartyCheck())
    load_entry_point_checks()
    assert "third_party" in {check.name for check in registry.checks}


def test_load_entry_point_checks_is_idempotent(monkeypatch, _entry_point) -> None:
    _fake_entry_points(monkeypatch, _ThirdPartyCheck)
    load_entry_point_checks()
    load_entry_point_checks()
    names = [check.name for check in registry.checks]
    assert names.count("third_party") == 1


def test_load_entry_point_checks_rejects_invalid_objects(
    monkeypatch, _entry_point
) -> None:
    _fake_entry_points(monkeypatch, object())
    with pytest.raises(TypeError, match="third_party"):
        load_entry_point_checks()


def test_broken_entry_point_is_raised_again_on_the_next_call(
    monkeypatch, _entry_point
) -> None:
    _fake_entry_points(monkeypatch, object())
    with pytest.raises(TypeError, match="third_party"):
        load_entry_point_checks()
    with pytest.raises(TypeError, match="third_party"):
        load_entry_point_checks()


def test_broken_entry_point_leaves_nothing_registered(
    monkeypatch, _entry_point
) -> None:
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group: [_FakeEntryPoint(_ThirdPartyCheck), _FakeEntryPoint(object())],
    )
    with pytest.raises(TypeError, match="third_party"):
        load_entry_point_checks()
    assert "third_party" not in {check.name for check in registry.checks}


def test_entry_point_reusing_a_builtin_name_is_rejected(
    monkeypatch, _entry_point
) -> None:
    class Impostor(BaseCheck):
        name = "admin"

    load_builtin_checks()
    _fake_entry_points(monkeypatch, Impostor)
    with pytest.raises(ValueError, match="'admin' is already registered"):
        load_entry_point_checks()
    names = [check.name for check in registry.checks]
    assert names.count("admin") == 1


def test_entry_point_name_collision_leaves_nothing_registered(
    monkeypatch, _entry_point
) -> None:
    """A valid entry point must not stay registered, nor take the blame later."""

    class Impostor(BaseCheck):
        name = "admin"

    load_builtin_checks()
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group: [_FakeEntryPoint(_ThirdPartyCheck), _FakeEntryPoint(Impostor)],
    )
    with pytest.raises(DuplicateCheckError, match="'admin' is already registered"):
        load_entry_point_checks()
    assert "third_party" not in {check.name for check in registry.checks}
    with pytest.raises(DuplicateCheckError, match="'admin' is already registered"):
        load_entry_point_checks()


def test_entry_points_sharing_a_name_are_rejected(monkeypatch, _entry_point) -> None:
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group: [
            _FakeEntryPoint(_ThirdPartyCheck),
            _FakeEntryPoint(_ThirdPartyCheck),
        ],
    )
    with pytest.raises(DuplicateCheckError, match="'third_party' is already"):
        load_entry_point_checks()
    assert "third_party" not in {check.name for check in registry.checks}


def test_registration_errors_share_a_base_class() -> None:
    """The plugin reports them all as usage errors."""
    assert issubclass(DuplicateCheckError, CheckRegistrationError)
    assert issubclass(InvalidEntryPointError, CheckRegistrationError)


def test_invalid_entry_point_raises_a_registration_error(
    monkeypatch, _entry_point
) -> None:
    _fake_entry_points(monkeypatch, object())
    with pytest.raises(InvalidEntryPointError, match="third_party"):
        load_entry_point_checks()


def test_register_rejects_a_duplicate_name() -> None:
    local_registry = CheckRegistry()
    local_registry.register(_ThirdPartyCheck())
    with pytest.raises(ValueError, match="'third_party' is already registered"):
        local_registry.register(_ThirdPartyCheck())
    assert len(local_registry.checks) == 1


def test_register_all_adds_every_check_in_order() -> None:
    class Other(BaseCheck):
        name = "other"

    local_registry = CheckRegistry()
    local_registry.register_all([_ThirdPartyCheck(), Other()])
    assert [check.name for check in local_registry.checks] == ["third_party", "other"]


def test_register_all_adds_nothing_when_a_name_is_taken() -> None:
    class Other(BaseCheck):
        name = "other"

    local_registry = CheckRegistry()
    local_registry.register(_ThirdPartyCheck())
    with pytest.raises(DuplicateCheckError, match="'third_party' is already"):
        local_registry.register_all([Other(), _ThirdPartyCheck()])
    assert [check.name for check in local_registry.checks] == ["third_party"]


def test_entry_point_check_does_not_need_a_severity(monkeypatch, _entry_point) -> None:
    """The severity belongs to each finding: a check only needs a name and run."""

    class Minimal:
        name = "third_party"

        def run(self, app_configs):
            return []

    _fake_entry_points(monkeypatch, Minimal)
    load_entry_point_checks()
    assert "third_party" in {check.name for check in registry.checks}


def test_finding_defaults() -> None:
    finding = Finding(
        check_name="demo",
        severity="ERROR",
        target="app.Model",
        message="boom",
    )
    assert finding.exception is None


def test_base_check_run_is_abstract() -> None:
    with pytest.raises(NotImplementedError):
        BaseCheck().run(None)


def test_requires_db_defaults_and_overrides() -> None:
    from pytest_django_autocheck.checks import (
        ImportsCheck,
        MigrationsCheck,
        ModelsCheck,
        TemplatesCheck,
        UrlsCheck,
    )

    assert BaseCheck.requires_db is True
    assert ModelsCheck.requires_db is True
    assert ImportsCheck.requires_db is False
    assert MigrationsCheck.requires_db is False
    assert TemplatesCheck.requires_db is False
    assert UrlsCheck.requires_db is False


def test_registry_preserves_registration_order() -> None:
    local_registry = CheckRegistry()

    class First(BaseCheck):
        name = "first"

        def run(self, app_configs):
            return [Finding("first", "INFO", "a", "a")]

    class Second(BaseCheck):
        name = "second"

        def run(self, app_configs):
            return [Finding("second", "INFO", "b", "b")]

    local_registry.register(First())
    local_registry.register(Second())

    assert [check.name for check in local_registry.checks] == [
        "first",
        "second",
    ]


def test_load_builtin_checks_registers_the_builtin_checks() -> None:
    load_builtin_checks()
    names = {check.name for check in registry.checks}
    assert {
        "imports",
        "system_checks",
        "migrations",
        "models",
        "admin",
        "urls",
        "views",
        "templates",
        "management_commands",
        "forms",
        "serializers",
    } <= names
