"""Architectural checks on AGXAI's public surface."""

from __future__ import annotations

import importlib
import inspect

import pytest

import agxai
from agxai import (
    AttributionEngine,
    CapturePolicy,
    ExplanationEngine,
    FrameworkInstrumentor,
    ObservabilityProvider,
    PolicyProvider,
    ProvenanceStore,
    Redactor,
    XAIPlugin,
    XAIRuntime,
)
from agxai.plugins import PluginManager
from agxai.runtime import Registry

PACKAGES = [
    "agxai",
    "agxai.attribution",
    "agxai.core",
    "agxai.explanation",
    "agxai.integrations",
    "agxai.observability",
    "agxai.plugins",
    "agxai.policy",
    "agxai.runtime",
    "agxai.storage",
]

# Every AGXAI-owned public operation takes at most one explicit request object.
OPERATION_OWNERS = [
    XAIRuntime,
    Registry,
    PluginManager,
    Redactor,
    FrameworkInstrumentor,
    ProvenanceStore,
    ObservabilityProvider,
    AttributionEngine,
    ExplanationEngine,
    PolicyProvider,
    CapturePolicy,
    XAIPlugin,
]


@pytest.mark.parametrize("name", PACKAGES)
def test_every_exported_name_exists_once(name: str) -> None:
    module = importlib.import_module(name)
    exported = module.__all__

    assert len(exported) == len(set(exported))
    assert [symbol for symbol in exported if not hasattr(module, symbol)] == []


def test_top_level_exports_are_the_subpackage_objects() -> None:
    for name in PACKAGES[1:]:
        module = importlib.import_module(name)
        for symbol in set(module.__all__) & set(agxai.__all__):
            assert getattr(agxai, symbol) is getattr(module, symbol), symbol


def _operations():
    for owner in OPERATION_OWNERS:
        for name, _ in inspect.getmembers(owner, callable):
            if not name.startswith("_") and name in vars(owner):
                yield pytest.param(owner, name, id=f"{owner.__name__}.{name}")


@pytest.mark.parametrize(("owner", "name"), list(_operations()))
def test_public_operations_take_one_request_object(owner: type, name: str) -> None:
    parameters = list(inspect.signature(getattr(owner, name)).parameters.values())[1:]

    assert len(parameters) <= 1
    assert all(
        parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for parameter in parameters
    )


def test_the_runtime_is_configured_by_one_config_object() -> None:
    parameters = list(inspect.signature(XAIRuntime).parameters)

    assert parameters == ["config"]
