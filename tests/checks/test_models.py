"""Tests for the models check (PoC 4.2)."""

import pytest
from django.apps import apps
from django.test import override_settings

from pytest_django_autocheck.checks import models as models_module
from pytest_django_autocheck.checks.models import ModelsCheck
from tests.exampleapp.models import Author, AuthorProxy, UnmanagedThing

pytestmark = pytest.mark.django_db


def make_saved_author() -> Author:
    return Author.objects.create(name="from configured factory")


def _exampleapp():
    return [apps.get_app_config("exampleapp")]


def test_check_metadata() -> None:
    check = ModelsCheck()
    assert check.name == "models"


def test_clean_models_have_no_findings() -> None:
    check = ModelsCheck()
    assert check.run(_exampleapp()) == []


def test_run_on_whole_project_has_no_errors() -> None:
    check = ModelsCheck()
    findings = check.run(None)
    assert [finding for finding in findings if finding.severity == "ERROR"] == []


def test_proxy_and_unmanaged_models_are_skipped() -> None:
    inspected = {model.__name__ for model in ModelsCheck._iter_models(_exampleapp())}
    assert "Author" in inspected
    assert AuthorProxy.__name__ not in inspected
    assert UnmanagedThing.__name__ not in inspected


def test_test_support_models_are_skipped(monkeypatch) -> None:
    monkeypatch.setattr(Author, "__module__", "tests.exampleapp.tests.models")
    inspected = {model.__name__ for model in ModelsCheck._iter_models(_exampleapp())}
    assert "Author" not in inspected


@override_settings(PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE=["ExampleApp.Author"])
def test_excluded_models_are_reported_as_info_and_never_built(monkeypatch) -> None:
    real_make_instance = models_module.make_instance

    def guarded(model):
        if model is Author:
            raise AssertionError("excluded model must not be built")
        return real_make_instance(model)

    monkeypatch.setattr(models_module, "make_instance", guarded)
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    infos = [finding for finding in findings if finding.severity == "INFO"]
    assert [finding.target for finding in infos] == ["exampleapp.Author"]
    assert "PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE" in infos[0].message
    assert [finding for finding in findings if finding.severity != "INFO"] == []


@override_settings(
    PYTEST_DJANGO_AUTOCHECK_MODELS_EXCLUDE=["exampleapp.Author"],
    PYTEST_DJANGO_AUTOCHECK_MODELS_FACTORIES={
        "exampleapp.Author": "tests.checks.test_models.make_saved_author",
    },
)
def test_configured_factory_wins_over_exclusion() -> None:
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    assert findings == []
    assert Author.objects.filter(name="from configured factory").exists()


def test_iter_models_excludes_third_party_apps() -> None:
    labels = {model._meta.app_label for model in ModelsCheck._iter_models(None)}
    assert "exampleapp" in labels
    assert "auth" not in labels
    assert "contenttypes" not in labels


def test_instance_creation_failure_is_reported(monkeypatch) -> None:
    def boom(model):
        raise ValueError("cannot build")

    monkeypatch.setattr(models_module, "make_instance", boom)
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    assert findings
    assert all(finding.severity == "ERROR" for finding in findings)
    assert "cannot build" in findings[0].message


def test_broken_factories_module_is_reported_once_and_nothing_is_built(
    broken_factories_module, monkeypatch
) -> None:
    """One finding on the module, not one misattributed finding per model."""

    def unexpected(model):
        raise AssertionError("no instance must be built with broken factories")

    monkeypatch.setattr(models_module, "make_instance", unexpected)
    findings = ModelsCheck().run(_exampleapp())
    assert len(findings) == 1
    assert findings[0].check_name == "models"
    assert findings[0].severity == "ERROR"
    assert findings[0].target == broken_factories_module
    assert "NoSuchFactoryBase" in findings[0].message


def test_instance_creation_failure_rolls_back_partial_writes(
    monkeypatch,
) -> None:
    """A failing generation must not leak writes nor poison the transaction.

    Each model runs in its own savepoint: on PostgreSQL a failed query aborts
    the whole transaction, so without the savepoint the first broken model
    would cascade errors onto every model checked after it.
    """

    def partial_write_then_boom(model):
        Author.objects.create(name="leaked")
        raise ValueError("boom after write")

    monkeypatch.setattr(models_module, "make_instance", partial_write_then_boom)
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    assert findings
    assert Author.objects.count() == 0
    assert Author.objects.filter(name="leaked").exists() is False


def test_str_failure_is_reported(monkeypatch) -> None:
    class Boom:
        def __str__(self) -> str:
            raise RuntimeError("bad str")

    monkeypatch.setattr(models_module, "make_instance", lambda model: Boom())
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    assert findings
    assert all(finding.severity == "ERROR" for finding in findings)
    assert "str() raised an exception: bad str" in findings[0].message


def test_repr_failure_is_reported(monkeypatch) -> None:
    class Boom:
        def __repr__(self) -> str:
            raise RuntimeError("bad repr")

    monkeypatch.setattr(models_module, "make_instance", lambda model: Boom())
    check = ModelsCheck()
    findings = check.run(_exampleapp())
    assert findings
    assert all(finding.severity == "ERROR" for finding in findings)
    assert any(
        "repr() raised an exception: bad repr" in finding.message
        for finding in findings
    )
