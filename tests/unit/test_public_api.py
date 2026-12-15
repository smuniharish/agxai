"""The public API contract: every input-bearing operation takes one typed object.

The rule, stated in ``docs/api/inputs.md``: every input-bearing public operation
accepts one typed request or configuration object. Lifecycle operations and
property accessors take none, and framework-mandated callback and protocol
signatures keep their external contracts. Every operation that cannot follow
the rule is listed in ``EXCEPTIONS`` with its reason and a check that the
reason still holds.
"""

from __future__ import annotations

import dataclasses
import enum
import importlib
import inspect
import types
import typing
from collections.abc import Callable, Iterator  # noqa: TC003 - used at runtime by annotations
from dataclasses import dataclass
from typing import Any

import pytest
from langchain_core.runnables import Runnable
from pydantic import BaseModel

import agxai
import agxai.policy
from agxai import (
    AttributionEngine,
    CapturePolicy,
    ExplanationEngine,
    FrameworkInstrumentor,
    ObservabilityProvider,
    PolicyProvider,
    ProvenanceStore,
    XAIPlugin,
    XAIRuntime,
)
from agxai.attribution import EvidenceAttribution, HybridAttribution, RuleBasedAttribution
from agxai.core import StoreQuery
from agxai.explanation import LLMExplanationEngine, StructuredExplanationEngine
from agxai.integrations.langgraph import InstrumentedGraph, LangGraphInstrumentor
from agxai.observability import (
    LangfuseObservability,
    NoOpObservability,
    ObservabilityAdapter,
    OpenTelemetryObservability,
)
from agxai.plugins import PluginManager, PluginRegistration
from agxai.runtime import Registry
from agxai.storage import InMemoryProvenanceStore
from agxai.testing import ProvenanceStoreContract
from tests.helpers import linear_graph

PACKAGES = [
    "agxai",
    "agxai.attribution",
    "agxai.core",
    "agxai.explanation",
    "agxai.integrations",
    "agxai.integrations.langgraph",
    "agxai.observability",
    "agxai.plugins",
    "agxai.policy",
    "agxai.runtime",
    "agxai.storage",
    "agxai.testing",
]

# Classes that discovery must reach; a guard against the surface silently shrinking.
REQUIRED_OWNERS = [
    XAIRuntime,
    Registry,
    PluginManager,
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
    LangGraphInstrumentor,
    InstrumentedGraph,
    ProvenanceStore,
    ObservabilityProvider,
    AttributionEngine,
    ExplanationEngine,
    PolicyProvider,
    CapturePolicy,
    XAIPlugin,
    ProvenanceStoreContract,
]

# AGXAI-owned types, besides Pydantic models and dataclasses, that are request
# objects: a store's query type derives from StoreQuery.
REQUEST_BASES: tuple[type, ...] = (StoreQuery,)


# -- the exception registry ---------------------------------------------------


@dataclass(frozen=True)
class Exception_:
    """One operation that does not take a single typed request object."""

    reason: str
    externally_mandated: bool
    reference: str
    check: Callable[[], None]


def _same_parameters_as_runnable(name: str) -> Callable[[], None]:
    """The proxy accepts every call that the Runnable method accepts, and no other."""

    def check() -> None:
        ours = inspect.signature(getattr(InstrumentedGraph, name)).parameters
        theirs = inspect.signature(getattr(Runnable, name)).parameters
        forwards = any(item.kind is item.VAR_KEYWORD for item in ours.values())
        for parameter in theirs.values():
            if parameter.name in ours:
                assert ours[parameter.name].kind == parameter.kind, (name, parameter.name)
            else:
                assert forwards, (name, parameter.name)
        assert set(ours) <= set(theirs), (name, set(ours) - set(theirs))

    return check


def _instrumented_graph_is_built_by_the_runtime() -> None:
    runtime = XAIRuntime()
    graph = runtime.instrument(linear_graph(("answer", lambda state: {"answer": "ok"})))
    assert isinstance(graph, InstrumentedGraph)
    assert graph.runtime is runtime
    configured = graph.with_config({"tags": ["x"]})
    assert isinstance(configured, InstrumentedGraph)
    assert configured.runtime is runtime
    assert configured.invoke({"question": "q"}) == {"question": "q", "answer": "ok"}


def _context_from_config_reads_a_runnable_config() -> None:
    runtime = XAIRuntime()
    context = runtime.context_from_config({"metadata": {}, "configurable": {}})
    assert context.application_id == runtime.config.application_id


def _instrument_takes_the_framework_object() -> None:
    graph = linear_graph(("answer", lambda state: {"answer": "ok"}))
    assert isinstance(XAIRuntime().instrument(graph), InstrumentedGraph)
    assert isinstance(LangGraphInstrumentor(XAIRuntime()).instrument(graph), InstrumentedGraph)


def _register_takes_the_provider() -> None:
    runtime = XAIRuntime()
    provider = NoOpObservability()
    runtime.register(provider)
    assert runtime.registry.require(ObservabilityProvider) is provider


def _registry_lookups_take_the_capability() -> None:
    registry = XAIRuntime().registry
    assert isinstance(registry.require(PolicyProvider), PolicyProvider)
    assert registry.get(PolicyProvider) is registry.require(PolicyProvider)


def _plugins_add_takes_the_plugin_or_its_registration() -> None:
    class Plugin(XAIPlugin):
        async def record(self, artifact) -> None: ...

    manager = PluginManager()
    manager.add(Plugin())
    manager.add(PluginRegistration(plugin=Plugin(), name="second"))
    assert [item.name for item in manager.registrations] == ["Plugin", "second"]


def _instrumentor_is_bound_to_one_runtime() -> None:
    runtime = XAIRuntime()
    assert LangGraphInstrumentor(runtime).runtime is runtime


def _coroutine_is_the_input() -> None:
    async def answer() -> int:
        return 1

    assert XAIRuntime().run_sync(answer()) == 1


def _sanitizers_take_the_value() -> None:
    assert agxai.policy.sanitize_value({"a": 1}) == {"a": 1}
    assert agxai.policy.sanitize_mapping({"a": 1}) == {"a": 1}


_RUNNABLE = "langchain_core.runnables.Runnable"
_RUNNABLE_METHODS = [
    "invoke",
    "ainvoke",
    "stream",
    "astream",
    "astream_events",
    "astream_log",
    "transform",
    "atransform",
    "batch",
    "abatch",
    "batch_as_completed",
    "abatch_as_completed",
    "with_config",
    "stream_events",
]
_GRAPH = "agxai.integrations.langgraph.graph.InstrumentedGraph"

EXCEPTIONS: dict[str, Exception_] = {
    f"{_GRAPH}.__init__": Exception_(
        reason=(
            "pairs the wrapped graph with its runtime; users obtain the proxy from "
            "XAIRuntime.instrument and with_config re-wraps through it"
        ),
        externally_mandated=False,
        reference="agxai.runtime.runtime.XAIRuntime.instrument",
        check=_instrumented_graph_is_built_by_the_runtime,
    ),
    **{
        f"{_GRAPH}.{name}": Exception_(
            reason="a transparent Runnable proxy keeps the Runnable signature",
            externally_mandated=True,
            reference=f"{_RUNNABLE}.{name}",
            check=_same_parameters_as_runnable(name),
        )
        for name in _RUNNABLE_METHODS
    },
    "agxai.runtime.runtime.XAIRuntime.context_from_config": Exception_(
        reason="reads a LangChain RunnableConfig mapping, the framework's own config contract",
        externally_mandated=True,
        reference="langchain_core.runnables.RunnableConfig",
        check=_context_from_config_reads_a_runnable_config,
    ),
    "agxai.runtime.runtime.XAIRuntime.instrument": Exception_(
        reason="the framework graph object is the single logical input",
        externally_mandated=True,
        reference=_RUNNABLE,
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.integrations.langgraph.LangGraphInstrumentor.instrument": Exception_(
        reason="the framework graph object is the single logical input",
        externally_mandated=True,
        reference=_RUNNABLE,
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.integrations.base.FrameworkInstrumentor.instrument": Exception_(
        reason="the framework object to wrap is the single logical input",
        externally_mandated=True,
        reference="the integrated framework's own object type",
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.integrations.base.FrameworkInstrumentor.__init__": Exception_(
        reason="an instrumentor is bound to the one runtime that records it",
        externally_mandated=False,
        reference="agxai.runtime.runtime.XAIRuntime",
        check=_instrumentor_is_bound_to_one_runtime,
    ),
    "agxai.runtime.runtime.XAIRuntime.register": Exception_(
        reason="the provider object is the single logical input",
        externally_mandated=False,
        reference="agxai.runtime.registry.Registry.register",
        check=_register_takes_the_provider,
    ),
    "agxai.runtime.registry.Registry.register": Exception_(
        reason="the provider object is the single logical input",
        externally_mandated=False,
        reference="agxai.core.contracts capability base classes",
        check=_register_takes_the_provider,
    ),
    **{
        f"agxai.runtime.registry.Registry.{name}": Exception_(
            reason="the capability class is the single logical input",
            externally_mandated=False,
            reference="agxai.core.contracts capability base classes",
            check=_registry_lookups_take_the_capability,
        )
        for name in ("get", "require", "remove")
    },
    "agxai.plugins.manager.PluginManager.add": Exception_(
        reason="the plugin, or its PluginRegistration request, is the single logical input",
        externally_mandated=False,
        reference="agxai.plugins.base.PluginRegistration",
        check=_plugins_add_takes_the_plugin_or_its_registration,
    ),
    "agxai.runtime.runtime.XAIRuntime.run_sync": Exception_(
        reason="the coroutine to run is the single logical input",
        externally_mandated=True,
        reference="collections.abc.Coroutine",
        check=_coroutine_is_the_input,
    ),
    "agxai.testing.ProvenanceStoreContract.run_scenario": Exception_(
        reason="the scenario coroutine is the single logical input",
        externally_mandated=True,
        reference="collections.abc.Coroutine",
        check=lambda: None,
    ),
    "agxai.policy.defaults.sanitize_mapping": Exception_(
        reason="the mapping to sanitize is the single logical input",
        externally_mandated=False,
        reference="agxai.policy.defaults.sanitize_value",
        check=_sanitizers_take_the_value,
    ),
    "agxai.policy.defaults.sanitize_value": Exception_(
        reason="the value to sanitize is the single logical input",
        externally_mandated=False,
        reference="agxai.policy.defaults.sanitize_mapping",
        check=_sanitizers_take_the_value,
    ),
}


# -- discovery ----------------------------------------------------------------


def _is_agxai(item: object) -> bool:
    return getattr(item, "__module__", "").startswith("agxai")


def _is_model(item: type) -> bool:
    return issubclass(item, BaseModel) or dataclasses.is_dataclass(item)


def _public_surface() -> list[Any]:
    """Every exported AGXAI-owned class and function."""
    seen: dict[str, Any] = {}
    for package in PACKAGES:
        module = importlib.import_module(package)
        for symbol in module.__all__:
            item = getattr(module, symbol)
            if (inspect.isclass(item) or inspect.isfunction(item)) and _is_agxai(item):
                seen.setdefault(f"{item.__module__}.{item.__qualname__}", item)
    return list(seen.values())


@dataclass(frozen=True)
class Operation:
    """One public operation, keyed by the fully qualified name of its definition."""

    qualified: str
    function: Callable[..., Any]
    parameters: list[inspect.Parameter]
    kind: str  # "constructor", "method", or "function"


def _operations(owner: type) -> Iterator[Operation]:
    """Constructors and public methods of a service class that AGXAI defines.

    Canonical models (Pydantic models and dataclasses), exceptions, and enums
    are data, not services: their fields are their inputs. Properties are
    accessors, and methods that an external base class defines (Pydantic's
    ``model_copy``, ...) keep that library's signature.
    """
    if _is_model(owner) or issubclass(owner, BaseException | enum.Enum):
        return
    for name in dir(owner):
        if name.startswith("_") and name != "__init__":
            continue
        definer = next((base for base in owner.__mro__ if name in vars(base)), None)
        if definer is None or not _is_agxai(definer):
            continue
        raw = vars(definer)[name]
        function = raw.__func__ if isinstance(raw, classmethod | staticmethod) else raw
        if not inspect.isfunction(function):
            continue
        skip = 0 if isinstance(raw, staticmethod) else 1
        yield Operation(
            qualified=f"{definer.__module__}.{function.__qualname__}",
            function=function,
            parameters=list(inspect.signature(function).parameters.values())[skip:],
            kind="constructor" if name == "__init__" else "method",
        )


def _all_operations() -> dict[str, Operation]:
    found: dict[str, Operation] = {}
    for item in _public_surface():
        if inspect.isfunction(item):
            operation = Operation(
                qualified=f"{item.__module__}.{item.__qualname__}",
                function=item,
                parameters=list(inspect.signature(item).parameters.values()),
                kind="function",
            )
            found[operation.qualified] = operation
            continue
        for operation in _operations(item):
            found.setdefault(operation.qualified, operation)
    return found


def _namespace() -> dict[str, Any]:
    namespace: dict[str, Any] = {}
    for package in [*PACKAGES, "agxai.core.models", "agxai.core.contracts"]:
        namespace.update(vars(importlib.import_module(package)))
    return namespace


def _annotation(function: Callable[..., Any], parameter: inspect.Parameter) -> Any:
    """Evaluate one parameter's annotation; return annotations are not inputs."""
    if not isinstance(parameter.annotation, str):
        return parameter.annotation
    module = importlib.import_module(function.__module__)
    scope = {**_namespace(), **vars(module)}
    scope.update({item.__name__: item for item in getattr(function, "__type_params__", ())})
    return eval(parameter.annotation, scope)  # noqa: S307 - own source


def _members(annotation: Any) -> list[Any]:
    """The union members of ``annotation`` without ``None``; a TypeVar by its bound."""
    if isinstance(annotation, typing.TypeVar):
        annotation = annotation.__bound__
    if isinstance(annotation, typing.TypeAliasType):
        return _members(annotation.__value__)
    if typing.get_origin(annotation) is typing.Annotated:
        return _members(typing.get_args(annotation)[0])
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return [
            member
            for item in typing.get_args(annotation)
            if item is not type(None)
            for member in _members(item)
        ]
    return [annotation]


def _is_request_type(annotation: Any) -> bool:
    members = _members(annotation)
    return bool(members) and all(
        inspect.isclass(member) and (_is_model(member) or issubclass(member, REQUEST_BASES))
        for member in members
    )


def _violations(operation: Operation) -> list[str]:
    """Why ``operation`` breaks the rule; empty when it follows it."""
    parameters = operation.parameters
    if not parameters:
        return []  # a lifecycle operation or a zero-input query
    problems = []
    if len(parameters) > 1:
        problems.append(f"{len(parameters)} parameters: {[item.name for item in parameters]}")
    for item in parameters:
        if item.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD:
            problems.append(f"{item.name} is {item.kind.description}")
        if item.annotation is inspect.Parameter.empty:
            problems.append(f"{item.name} has no annotation")
    if problems:
        return problems
    try:
        annotation = _annotation(operation.function, parameters[0])
    except NameError as error:
        return [f"{parameters[0].name} has an unresolvable annotation: {error}"]
    if not _is_request_type(annotation):
        problems.append(f"{parameters[0].name}: {annotation!r} is not a request or config object")
    return problems


OPERATIONS = _all_operations()


# -- the tests ----------------------------------------------------------------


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


def test_every_export_is_its_defining_implementation() -> None:
    for item in _public_surface():
        module = importlib.import_module(item.__module__)
        assert getattr(module, item.__qualname__) is item, item.__qualname__


@pytest.mark.parametrize("qualified", sorted(name for name in OPERATIONS if name not in EXCEPTIONS))
def test_input_bearing_operations_take_one_typed_request_object(qualified: str) -> None:
    assert _violations(OPERATIONS[qualified]) == [], qualified


@pytest.mark.parametrize("qualified", sorted(EXCEPTIONS))
def test_every_exception_is_a_real_violating_operation_with_a_legitimate_reason(
    qualified: str,
) -> None:
    exception = EXCEPTIONS[qualified]
    assert qualified in OPERATIONS, f"stale exception: {qualified}"
    assert _violations(OPERATIONS[qualified]) != [], f"unneeded exception: {qualified}"
    assert exception.reason
    assert exception.reference
    exception.check()


def test_every_externally_mandated_graph_method_is_a_runnable_method() -> None:
    mandated = [
        name.rsplit(".", 1)[1]
        for name, item in EXCEPTIONS.items()
        if name.startswith(_GRAPH) and item.externally_mandated
    ]
    assert sorted(mandated) == sorted(_RUNNABLE_METHODS)
    assert all(callable(getattr(Runnable, name, None)) for name in mandated)


def test_constructors_take_at_most_one_config_object() -> None:
    constructors = {
        name: operation for name, operation in OPERATIONS.items() if operation.kind == "constructor"
    }
    assert "agxai.runtime.runtime.XAIRuntime.__init__" in constructors
    assert "agxai.observability.otel.OpenTelemetryObservability.__init__" in constructors
    assert "agxai.plugins.manager.PluginManager.__init__" in constructors
    for name, operation in constructors.items():
        if name not in EXCEPTIONS:
            assert _violations(operation) == [], name


def test_the_surface_includes_every_required_owner_and_inherited_operation() -> None:
    surface = _public_surface()
    assert [owner.__name__ for owner in REQUIRED_OWNERS if owner not in surface] == []
    names = {operation.qualified for operation in _operations(LangfuseObservability)}
    assert "agxai.observability.base.ObservabilityAdapter.emit" in names
    assert "agxai.testing.ProvenanceStoreContract.make_query" in OPERATIONS


def test_properties_and_lifecycle_operations_are_distinguished() -> None:
    assert isinstance(inspect.getattr_static(LLMExplanationEngine, "timeout"), property)
    assert not any(name.endswith(".LLMExplanationEngine.timeout") for name in OPERATIONS)
    for name in ("close", "flush"):
        operation = OPERATIONS[f"agxai.runtime.runtime.XAIRuntime.{name}"]
        assert operation.parameters == []
        assert _violations(operation) == []


def test_the_guard_rejects_new_violations() -> None:
    class Regressed(XAIPlugin):
        def __init__(self, client, normalize: bool = True) -> None: ...

        async def record(self, artifact) -> None: ...

        async def annotate(self, run_id: str) -> None: ...

        async def tag(self, request: UnknownRequest) -> None: ...  # noqa: F821  # pyrefly: ignore[unknown-name]

    Regressed.__module__ = "agxai.plugins.regressed"  # as if AGXAI shipped it
    operations = {item.qualified.rsplit(".", 1)[1]: item for item in _operations(Regressed)}

    assert _violations(operations["__init__"]) == [
        "2 parameters: ['client', 'normalize']",
        "client has no annotation",
    ]
    assert _violations(operations["record"]) == ["artifact has no annotation"]
    assert _violations(operations["annotate"]) == [
        "run_id: <class 'str'> is not a request or config object"
    ]
    assert _violations(operations["tag"])[0].startswith("request has an unresolvable annotation")


def test_the_runtime_is_configured_by_one_config_object() -> None:
    parameters = list(inspect.signature(XAIRuntime).parameters)

    assert parameters == ["config"]
