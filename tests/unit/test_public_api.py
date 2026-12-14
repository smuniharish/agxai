"""Architectural checks on AGXAI's public surface."""

from __future__ import annotations

import enum
import importlib
import inspect
from typing import Any

import pytest
from langgraph.pregel import Pregel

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
from agxai.attribution import EvidenceAttribution, HybridAttribution, RuleBasedAttribution
from agxai.explanation import LLMExplanationEngine, StructuredExplanationEngine
from agxai.integrations.langgraph import InstrumentedGraph, LangGraphInstrumentor
from agxai.observability import (
    LangfuseObservability,
    NoOpObservability,
    ObservabilityAdapter,
    OpenTelemetryObservability,
)
from agxai.plugins import PluginManager
from agxai.runtime import Registry
from agxai.storage import InMemoryProvenanceStore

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

# Classes that must be covered by the discovered surface; a guard against
# discovery silently shrinking.
REQUIRED_OWNERS = [
    XAIRuntime,
    Registry,
    PluginManager,
    Redactor,
    InMemoryProvenanceStore,
    ObservabilityAdapter,
    NoOpObservability,
    OpenTelemetryObservability,
    LangfuseObservability,
    RuleBasedAttribution,
    EvidenceAttribution,
    HybridAttribution,
    StructuredExplanationEngine,
    LLMExplanationEngine,
    FrameworkInstrumentor,
    ProvenanceStore,
    ObservabilityProvider,
    AttributionEngine,
    ExplanationEngine,
    PolicyProvider,
    CapturePolicy,
    XAIPlugin,
]

# Operations exempt from the rule, each with the reason. Constructors, Python
# protocols (``__enter__``, ``__aexit__``, ...), and private helpers are not
# public operations and are never checked.
EXEMPT = {
    "ProvenanceStoreContract.make_query": (
        "test-kit hook that users override; its arguments are the fields of the "
        "StoreFilter it builds, and changing it would break existing overrides"
    ),
}


def _is_agxai(item: object) -> bool:
    return getattr(item, "__module__", "").startswith("agxai")


def _framework_mandated(owner: type, name: str) -> bool:
    """Whether ``name`` keeps a signature that an external library defines."""
    external = [base for base in owner.__mro__[1:] if not _is_agxai(base) and base is not object]
    if any(name in vars(base) for base in external):
        return True  # for example Pydantic's ``model_copy``
    # A transparent proxy: LangGraph's Runnable methods keep LangGraph's signatures.
    return owner is InstrumentedGraph and hasattr(Pregel, name)


def _public_surface() -> list[Any]:
    """Every exported AGXAI-owned class and function."""
    seen: dict[str, Any] = {}
    for package in [*PACKAGES, "agxai.integrations.langgraph", "agxai.testing"]:
        module = importlib.import_module(package)
        for symbol in module.__all__:
            item = getattr(module, symbol)
            if (inspect.isclass(item) or inspect.isfunction(item)) and _is_agxai(item):
                seen.setdefault(f"{item.__module__}.{item.__qualname__}", item)
    return list(seen.values())


def _operations(owner: type):
    """Public functions of ``owner``, inherited ones included, that AGXAI defines."""
    if issubclass(owner, BaseException | enum.Enum):
        return
    for name in dir(owner):
        if name.startswith("_"):
            continue
        definer = next((base for base in owner.__mro__ if name in vars(base)), None)
        if definer is None or not _is_agxai(definer):
            continue
        raw = vars(definer)[name]
        function = raw.__func__ if isinstance(raw, classmethod | staticmethod) else raw
        if not inspect.isfunction(function):
            continue  # properties and class attributes
        if _framework_mandated(owner, name):
            continue
        skip = 0 if isinstance(raw, staticmethod) else 1
        yield name, list(inspect.signature(function).parameters.values())[skip:]


def _violations(parameters: list[inspect.Parameter]) -> list[str]:
    problems = []
    if len(parameters) > 1:
        problems.append(f"{len(parameters)} parameters: {[item.name for item in parameters]}")
    problems += [
        f"{item.name} is {item.kind.description}"
        for item in parameters
        if item.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]
    return problems


def _surface_cases():
    for item in _public_surface():
        if inspect.isfunction(item):
            parameters = list(inspect.signature(item).parameters.values())
            yield pytest.param(item.__name__, parameters, id=item.__name__)
            continue
        for name, parameters in _operations(item):
            qualified = f"{item.__name__}.{name}"
            if qualified not in EXEMPT:
                yield pytest.param(qualified, parameters, id=qualified)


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


@pytest.mark.parametrize(("operation", "parameters"), list(_surface_cases()))
def test_public_operations_take_one_request_object(
    operation: str, parameters: list[inspect.Parameter]
) -> None:
    """Every AGXAI-owned public operation takes at most one explicit request object."""
    assert _violations(parameters) == [], operation


def test_the_surface_includes_every_required_owner_and_inherited_operation() -> None:
    surface = _public_surface()
    assert [owner.__name__ for owner in REQUIRED_OWNERS if owner not in surface] == []
    assert LangGraphInstrumentor in surface
    # Inherited operations are checked on every subclass that exposes them.
    names = {name for name, _ in _operations(LangfuseObservability)}
    assert {"emit", "flush", "close", "delete_run"} <= names
    assert "delete_run" in {name for name, _ in _operations(InMemoryProvenanceStore)}


def test_every_exemption_names_a_real_operation() -> None:
    cases = {
        f"{item.__name__}.{name}"
        for item in _public_surface()
        if inspect.isclass(item)
        for name, _ in _operations(item)
    }
    assert set(EXEMPT) <= cases


def test_the_guard_rejects_a_multi_argument_operation() -> None:
    class Regressed(XAIPlugin):
        async def record(self, artifact) -> None: ...

        async def annotate(self, run_id, note, *, urgent=False) -> None: ...

    Regressed.__module__ = "agxai.plugins.regressed"  # as if AGXAI shipped it
    operations = dict(_operations(Regressed))

    assert _violations(operations["record"]) == []
    assert _violations(operations["annotate"]) == [
        "3 parameters: ['run_id', 'note', 'urgent']",
        "urgent is keyword-only",
    ]


def test_the_runtime_is_configured_by_one_config_object() -> None:
    parameters = list(inspect.signature(XAIRuntime).parameters)

    assert parameters == ["config"]
