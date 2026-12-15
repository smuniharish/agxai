"""The public API contract: every input-bearing operation takes one typed object.

The rule, stated in ``docs/api/inputs.md``: every input-bearing public operation
accepts one typed request or configuration object. Lifecycle operations and
property accessors take none, and framework-mandated callback and protocol
signatures keep their external contracts. Every operation that cannot follow
the rule is listed in ``EXCEPTIONS`` with its reason and a check that the
reason still holds.
"""

from __future__ import annotations

import ast
import asyncio
import collections.abc
import dataclasses
import enum
import importlib
import inspect
import types
import typing
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

import pytest
from langchain_core.runnables import Runnable, RunnableConfig
from pydantic import BaseModel, BeforeValidator, TypeAdapter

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
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)
from agxai.attribution import (
    AttributionRuleRequest,
    EvidenceAttribution,
    HybridAttribution,
    RuleBasedAttribution,
)
from agxai.core import DecisionFactor, ExplanationContext, StoreQuery
from agxai.explanation import LLMExplanationEngine, StructuredExplanationEngine
from agxai.integrations.langgraph import InstrumentedGraph, LangGraphInstrumentor
from agxai.observability import (
    LangfuseObservability,
    NoOpObservability,
    ObservabilityAdapter,
    OpenTelemetryObservability,
)
from agxai.plugins import PluginManager, SemanticArtifact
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
    """One operation whose input is mandated by an external protocol.

    ``reference`` is the importable dotted path of the external contract that
    mandates the signature; ``check`` is a named function that exercises the
    operation through that contract.
    """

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

    check.__name__ = f"same_parameters_as_runnable_{name}"
    return check


def _context_from_config_reads_a_runnable_config() -> None:
    runtime = XAIRuntime()
    config: RunnableConfig = {"metadata": {}, "configurable": {}}
    context = runtime.context_from_config(config)
    assert context.application_id == runtime.config.application_id


def _instrument_takes_the_framework_object() -> None:
    graph = linear_graph(("answer", lambda state: {"answer": "ok"}))
    assert isinstance(graph, Runnable)
    assert isinstance(XAIRuntime().instrument(graph), InstrumentedGraph)
    assert isinstance(LangGraphInstrumentor(XAIRuntime()).instrument(graph), InstrumentedGraph)
    assert issubclass(LangGraphInstrumentor, FrameworkInstrumentor)


def _run_sync_runs_what_asyncio_run_runs() -> None:
    async def answer() -> int:
        return 1

    assert XAIRuntime().run_sync(answer()) == asyncio.run(answer())


def _run_scenario_runs_what_asyncio_run_runs() -> None:
    class Contract(ProvenanceStoreContract):
        async def make_store(self) -> ProvenanceStore:
            return InMemoryProvenanceStore()

    ran: list[str] = []

    async def scenario() -> None:
        ran.append("done")

    Contract().run_scenario(scenario())
    assert ran == ["done"]
    assert inspect.signature(ProvenanceStoreContract.run_scenario).parameters.keys() == {
        "self",
        "scenario",
    }


def _sanitizers_are_pydantic_before_validators() -> None:
    value = TypeAdapter(Annotated[Any, BeforeValidator(agxai.policy.sanitize_value)])
    mapping = TypeAdapter(Annotated[Any, BeforeValidator(agxai.policy.sanitize_mapping)])
    assert value.validate_python({"a": (1, 2)}) == {"a": [1, 2]}
    assert mapping.validate_python({"a": 1}) == {"a": 1}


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
        reason="reads the LangChain RunnableConfig that a graph node receives",
        externally_mandated=True,
        reference="langchain_core.runnables.RunnableConfig",
        check=_context_from_config_reads_a_runnable_config,
    ),
    "agxai.runtime.runtime.XAIRuntime.instrument": Exception_(
        reason="wraps the framework's own graph object, whose type the framework defines",
        externally_mandated=True,
        reference=_RUNNABLE,
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.integrations.langgraph.LangGraphInstrumentor.instrument": Exception_(
        reason="wraps the framework's own graph object, whose type the framework defines",
        externally_mandated=True,
        reference=_RUNNABLE,
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.integrations.base.FrameworkInstrumentor.instrument": Exception_(
        reason="an integration wraps its framework's object; LangGraph's is a Runnable",
        externally_mandated=True,
        reference=_RUNNABLE,
        check=_instrument_takes_the_framework_object,
    ),
    "agxai.runtime.runtime.XAIRuntime.run_sync": Exception_(
        reason="runs one coroutine to completion, like asyncio.run",
        externally_mandated=True,
        reference="asyncio.run",
        check=_run_sync_runs_what_asyncio_run_runs,
    ),
    "agxai.testing.ProvenanceStoreContract.run_scenario": Exception_(
        reason="runs one scenario coroutine to completion; the default is asyncio.run",
        externally_mandated=True,
        reference="asyncio.run",
        check=_run_scenario_runs_what_asyncio_run_runs,
    ),
    "agxai.policy.defaults.sanitize_mapping": Exception_(
        reason="a Pydantic before-validator receives the one raw input value",
        externally_mandated=True,
        reference="pydantic.BeforeValidator",
        check=_sanitizers_are_pydantic_before_validators,
    ),
    "agxai.policy.defaults.sanitize_value": Exception_(
        reason="a Pydantic before-validator receives the one raw input value",
        externally_mandated=True,
        reference="pydantic.BeforeValidator",
        check=_sanitizers_are_pydantic_before_validators,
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
        bound = annotation.__bound__
        return [annotation] if bound is None else _members(bound)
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


def _schema(member: Any) -> list[str]:
    """The discoverable schema of one typed input; empty when it has none.

    A Pydantic model, such as a canonical record, is described by its
    fields. An AGXAI
    service, provider, or extension base class is described by its public
    interface. ``type[X]`` (a capability lookup) is described by ``X``.
    Primitives, mappings, and foreign types have no AGXAI schema.
    """
    if typing.get_origin(member) is type:
        (target,) = typing.get_args(member)
        return [f"type[{name}]" for name in _schema_owner(target)]
    return _schema_owner(member)


def _schema_owner(member: Any) -> list[str]:
    if isinstance(member, typing.TypeVar):
        return [] if member.__bound__ is None else _schema_owner_union(member.__bound__)
    if isinstance(member, typing.TypeAliasType):
        return _schema_owner_union(member)
    if not inspect.isclass(member):
        return []
    if issubclass(member, BaseModel):  # model_json_schema() is the schema
        return list(member.model_fields) or [member.__qualname__]
    if not _is_agxai(member):
        return []
    if dataclasses.is_dataclass(member):
        return [field.name for field in dataclasses.fields(member)]
    if issubclass(member, REQUEST_BASES):
        return [member.__qualname__]
    return sorted(
        name for name in dir(member) if not name.startswith("_") and callable(getattr(member, name))
    )


def _schema_owner_union(annotation: Any) -> list[str]:
    members = _members(annotation)
    schemas = [_schema_owner(item) for item in members]
    return [name for schema in schemas for name in schema] if all(schemas) else []


def _is_request_type(annotation: Any) -> bool:
    members = _members(annotation)
    return bool(members) and all(_schema(member) for member in members)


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
        problems.append(
            f"{parameters[0].name}: {annotation!r} is not a typed AGXAI object with a schema"
        )
    return problems


def _resolve(dotted: str) -> object:
    """Import the object at ``dotted``: the longest importable module, then attributes."""
    parts = dotted.split(".")
    for split in range(len(parts), 0, -1):
        try:
            item: object = importlib.import_module(".".join(parts[:split]))
        except ImportError:
            continue
        for attribute in parts[split:]:
            item = getattr(item, attribute)
        return item
    raise ImportError(dotted)


def _exported_aliases() -> dict[str, typing.TypeAliasType]:
    return {
        f"{package}.{symbol}": item
        for package in PACKAGES
        for symbol in importlib.import_module(package).__all__
        if isinstance(
            item := getattr(importlib.import_module(package), symbol), typing.TypeAliasType
        )
    }


def _is_callable_type(annotation: Any) -> bool:
    return typing.get_origin(annotation) is collections.abc.Callable


def _callback_violations(alias: typing.TypeAliasType) -> list[str]:
    """Why a user-supplied callback contract breaks the one-request rule."""
    arguments, _ = typing.get_args(alias.__value__)
    if arguments is Ellipsis or not isinstance(arguments, list):
        return [f"{alias.__name__} accepts arbitrary arguments"]
    if len(arguments) != 1:
        return [f"{alias.__name__} takes {len(arguments)} arguments"]
    (request,) = arguments
    if not (inspect.isclass(request) and _is_agxai(request) and _is_model(request)):
        return [f"{alias.__name__} takes {request!r}, not an AGXAI request model"]
    return []


def _bare_callables(
    annotation: Any,
    aliases: set[typing.TypeAliasType],
    seen: frozenset[typing.TypeAliasType] = frozenset(),
) -> list[str]:
    """Callable contracts in a field annotation that are not exported callback aliases."""
    if isinstance(annotation, typing.TypeAliasType):
        if annotation in seen:
            return []  # a recursive alias, such as a JSON value
        if _is_callable_type(annotation.__value__):
            return [] if annotation in aliases else [f"unexported callback {annotation.__name__}"]
        return _bare_callables(annotation.__value__, aliases, seen | {annotation})
    if _is_callable_type(annotation):
        return [f"inline callback {annotation!r}"]
    return [
        problem
        for item in typing.get_args(annotation)
        for problem in _bare_callables(item, aliases, seen)
    ]


def _type_checking_names(module: types.ModuleType, scope: dict[str, Any]) -> dict[str, Any]:
    """The names a module imports under ``if TYPE_CHECKING:``, imported for real."""
    tree = ast.parse(inspect.getsource(module))
    names: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.If) and ast.unparse(node.test) in {
            "TYPE_CHECKING",
            "typing.TYPE_CHECKING",
        }:
            block = ast.Module(body=node.body, type_ignores=[])
            namespace = {"__name__": module.__name__, "__package__": module.__package__}
            exec(compile(block, module.__name__, "exec"), {**scope, **namespace}, names)  # noqa: S102 - own source
    return names


def _field_annotations(owner: type) -> dict[str, Any]:
    if issubclass(owner, BaseModel):
        return {name: field.annotation for name, field in owner.model_fields.items()}
    if dataclasses.is_dataclass(owner):
        module = importlib.import_module(owner.__module__)
        scope = {**_namespace(), **vars(module)}
        scope.update(_type_checking_names(module, scope))
        return typing.get_type_hints(owner, globalns=scope)
    return {}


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
def test_every_exception_is_a_real_externally_mandated_violation_with_a_real_check(
    qualified: str,
) -> None:
    exception = EXCEPTIONS[qualified]
    assert qualified in OPERATIONS, f"stale exception: {qualified}"
    assert _violations(OPERATIONS[qualified]) != [], f"unneeded exception: {qualified}"
    assert exception.reason
    assert exception.externally_mandated, f"AGXAI-owned signatures follow the rule: {qualified}"
    assert _resolve(exception.reference) is not None
    assert inspect.isfunction(exception.check)
    assert exception.check.__name__ != "<lambda>", f"{qualified} has no real check"
    exception.check()


def test_the_exception_reference_resolver_rejects_unknown_contracts() -> None:
    assert _resolve("asyncio.run") is asyncio.run
    assert _resolve(f"{_RUNNABLE}.invoke") is Runnable.invoke
    with pytest.raises(AttributeError):
        _resolve("langchain_core.runnables.Runnable.no_such_method")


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


def test_an_instrumented_graph_has_no_public_constructor() -> None:
    assert OPERATIONS[f"{_GRAPH}.__init__"].parameters == []
    with pytest.raises(TypeError, match=r"XAIRuntime\.instrument"):
        InstrumentedGraph()
    runtime = XAIRuntime()
    graph = runtime.instrument(linear_graph(("answer", lambda state: {"answer": "ok"})))
    assert graph.runtime is runtime
    assert graph.with_config({"tags": ["x"]}).runtime is runtime


def test_no_private_name_is_exported() -> None:
    for package in PACKAGES:
        exported = importlib.import_module(package).__all__
        private = [name for name in exported if name.startswith("_") and not name.endswith("__")]
        assert private == [], package
    for item in _public_surface():
        private = [part for part in item.__module__.split(".") if part.startswith("_")]
        assert private == [], f"{item.__qualname__} is exported from {item.__module__}"


def test_every_exported_callback_contract_takes_one_request_model() -> None:
    callbacks = {
        name: alias
        for name, alias in _exported_aliases().items()
        if _is_callable_type(alias.__value__)
    }
    assert {name.rsplit(".", 1)[1] for name in callbacks} == {"AttributionRule", "StateSelector"}
    assert {name: _callback_violations(alias) for name, alias in callbacks.items()} == {
        name: [] for name in callbacks
    }


def test_every_callable_field_of_an_exported_model_is_an_exported_callback_contract() -> None:
    aliases = set(_exported_aliases().values())
    found: dict[str, list[str]] = {}
    callback_fields: list[str] = []
    for item in _public_surface():
        if not inspect.isclass(item):
            continue
        for name, annotation in _field_annotations(item).items():
            problems = _bare_callables(annotation, aliases)
            if problems:
                found[f"{item.__qualname__}.{name}"] = problems
            if _bare_callables(annotation, set()):  # it holds a callback contract
                callback_fields.append(f"{item.__qualname__}.{name}")
    assert found == {}
    assert {"XAIConfig.custom_state_capture", "RuleBasedAttributionConfig.rules"} <= set(
        callback_fields
    )


type TwoInputs = Callable[[DecisionFactor, ExplanationContext], float]
type Anything = Callable[..., float]
type Primitive = Callable[[str], float]
type OneRequest = Callable[[AttributionRuleRequest], float]


def test_the_callback_guard_rejects_new_violations() -> None:
    assert _callback_violations(TwoInputs) == ["TwoInputs takes 2 arguments"]
    assert _callback_violations(Anything) == ["Anything accepts arbitrary arguments"]
    assert _callback_violations(Primitive) == [
        "Primitive takes <class 'str'>, not an AGXAI request model"
    ]
    assert _callback_violations(OneRequest) == []
    assert _bare_callables(dict[str, Callable[[int], int]], set()) != []
    assert _bare_callables(OneRequest | None, set()) == ["unexported callback OneRequest"]
    assert _bare_callables(OneRequest | None, {OneRequest}) == []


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
        "run_id: <class 'str'> is not a typed AGXAI object with a schema"
    ]
    assert _violations(operations["tag"])[0].startswith("request has an unresolvable annotation")


def test_the_guard_rejects_variadic_primitive_and_mapping_inputs() -> None:
    class Regressed(XAIPlugin):
        def __init__(self, config: XAIConfig, retries: int) -> None: ...

        async def record(self, artifact: SemanticArtifact) -> None: ...

        def options(self, **options: XAIConfig) -> None: ...

        def many(self, *requests: XAIConfig) -> None: ...

        def labels(self, labels: Mapping[str, str]) -> None: ...

        def lookup(self, capability: type[str]) -> None: ...

        def provider(self, provider: XAIRuntime) -> None: ...

        def kind(self, capability: type[PolicyProvider]) -> None: ...

    Regressed.__module__ = "agxai.plugins.regressed"
    operations = {item.qualified.rsplit(".", 1)[1]: item for item in _operations(Regressed)}

    assert _violations(operations["__init__"]) == ["2 parameters: ['config', 'retries']"]
    assert _violations(operations["options"]) == ["options is variadic keyword"]
    assert _violations(operations["many"]) == ["requests is variadic positional"]
    assert "is not a typed AGXAI object" in _violations(operations["labels"])[0]
    assert "is not a typed AGXAI object" in _violations(operations["lookup"])[0]
    assert _violations(operations["provider"]) == []
    assert _violations(operations["kind"]) == []


def test_the_runtime_is_configured_by_one_config_object() -> None:
    parameters = list(inspect.signature(XAIRuntime).parameters)

    assert parameters == ["config"]
