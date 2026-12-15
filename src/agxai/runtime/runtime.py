"""Async-first, instance-scoped explainability runtime."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import threading
import weakref
from _thread import LockType  # noqa: TC003 - pydantic resolves `Run` annotations at runtime
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, InstanceOf

from agxai.attribution import HybridAttribution
from agxai.config import StateCaptureRequest, XAIConfig
from agxai.core._operations import (
    operation_is_active,
    operation_scope,
    wait_for_shared_future,
    wait_protected,
)
from agxai.core.contracts import (
    AttributionEngine,
    CapturePolicy,
    ExplanationEngine,
    ObservabilityProvider,
    PolicyProvider,
    ProvenanceStore,
)
from agxai.core.deletion import (
    DeleteRunRequest,
    DeletionStatus,
    RunDeletionReport,
    SinkDeletion,
)
from agxai.core.inputs import (
    CheckpointInput,
    DecisionInput,
    EvidenceInput,
    ExplanationRequest,
    HumanInteractionInput,
    MemoryInput,
    NodeExecutionInput,
    ProvenanceInput,
    RetrievalInput,
    RunInterrupt,
    StartRunRequest,
    StateDeltaInput,
    ToolExecutionInput,
)
from agxai.core.models import (
    AttributionResult,
    CanonicalEvent,
    CaptureMode,
    CheckpointEvent,
    CheckpointReference,
    Decision,
    Evidence,
    ExceptionEvent,
    Execution,
    ExecutionCompletedEvent,
    ExecutionContext,
    ExecutionFailedEvent,
    ExecutionStartedEvent,
    ExecutionStatus,
    Explanation,
    ExplanationContext,
    FailureMode,
    HumanInteraction,
    HumanInteractionType,
    IdentityMetadataMode,
    InterruptEvent,
    MemoryReference,
    NodeExecution,
    NodeExecutionEvent,
    PolicyAction,
    PolicyDecision,
    ProvenanceLink,
    RetrievalExecution,
    RetrievalExecutionEvent,
    StateChange,
    StateChangeKind,
    StateTransition,
    StateTransitionEvent,
    ToolExecution,
    ToolExecutionEvent,
    utc_now,
)
from agxai.explanation import LLMExplanationEngine, StructuredExplanationEngine
from agxai.explanation.engines import (
    _enforce_custom_output,
    _filtered_engine_context,
    _has_related_restriction,
    _validate_context,
)
from agxai.observability import NoOpObservability
from agxai.plugins import PluginManager, SemanticArtifact, XAIPlugin
from agxai.policy import (
    REDACTED,
    DefaultCapturePolicy,
    DefaultPolicyProvider,
    is_sensitive_key,
    sanitize_value,
)
from agxai.storage import InMemoryProvenanceStore, StoreFilter

from .registry import AnyProvider, Registry

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping
    from datetime import datetime

    from langchain_core.runnables import Runnable

    from agxai.config import StateSelector
    from agxai.integrations.langgraph import InstrumentedGraph

T = TypeVar("T")
ArtifactT = TypeVar("ArtifactT", bound=SemanticArtifact)
logger = logging.getLogger(__name__)

RUN_ID_METADATA_KEY = "agxai_run_id"
"""The ``RunnableConfig`` metadata key that carries a run's ID into the graph.

Instrumented calls add it to the config the wrapped graph receives, so the
graph's nodes, tracing callbacks, and every checkpoint the call writes carry
the ``run_id`` under this key.
"""


class XAIInstrumentationError(RuntimeError):
    """Raised when an instrumentation guarantee cannot be met.

    Raised for every instrumentation failure when the failure mode is
    ``FAIL_CLOSED`` or ``STRICT``, and by `XAIRuntime.explain` in every mode when
    an explanation cannot be produced safely. The underlying error is chained
    as ``__cause__``.
    """


class _RunState(Enum):
    """Where a run is in its deletion lifecycle; finishing is tracked by `_Finalization`."""

    ACTIVE = "active"
    DELETING = "deleting"
    DELETED = "deleted"


@dataclass(slots=True, weakref_slot=True, eq=False)
class Run:
    """Handle on one execution, whose records only the runtime can change.

    Records are immutable, so the properties return the run's own records
    without copying them: ``execution`` is the run's `Execution` as it is now,
    and later records produce a new `Execution` rather than changing this one.
    Runs compare and hash by identity.
    """

    _execution: Execution
    _artifacts: list[SemanticArtifact] = field(default_factory=list, init=False, repr=False)
    _evidence: list[Evidence] = field(default_factory=list, init=False, repr=False)
    _decisions: list[Decision] = field(default_factory=list, init=False, repr=False)
    # Tuples returned by the record properties, by list name, until that list grows.
    _views: dict[str, tuple[SemanticArtifact, ...]] = field(
        default_factory=dict, init=False, repr=False
    )
    # Execution records added since `_execution` was last rebuilt, by field name.
    _added: dict[str, list[BaseModel]] = field(default_factory=dict, init=False, repr=False)
    _sequence: int = field(default=0, init=False, repr=False)
    # `threading.Lock` is a factory function before Python 3.13, which pydantic rejects.
    _lock: LockType = field(default_factory=threading.Lock, init=False, repr=False)
    # Created once by the first `finish_run` call; retries resume it.
    _finalization: _Finalization | None = field(default=None, init=False, repr=False)
    # Deletion admits no new operation and waits for the admitted ones to end.
    _state: _RunState = field(default=_RunState.ACTIVE, init=False, repr=False)
    _operations: int = field(default=0, init=False, repr=False)
    _drained: Future[None] | None = field(default=None, init=False, repr=False)

    @property
    def run_id(self) -> UUID:
        """The run's ID, shared by every artifact it produced."""
        return self._execution.context.run_id

    @property
    def execution(self) -> Execution:
        """The run's `Execution` record as it is now."""
        with self._lock:
            return self._current()

    @property
    def artifacts(self) -> tuple[SemanticArtifact, ...]:
        """The semantic artifacts recorded during this run, in recording order."""
        return self._view("_artifacts")

    @property
    def evidence(self) -> tuple[Evidence, ...]:
        """The evidence recorded during this run, in recording order."""
        return cast("tuple[Evidence, ...]", self._view("_evidence"))

    @property
    def decisions(self) -> tuple[Decision, ...]:
        """The decisions recorded during this run, in recording order."""
        return cast("tuple[Decision, ...]", self._view("_decisions"))

    def _view(self, name: str) -> tuple[SemanticArtifact, ...]:
        # Repeated reads return the same tuple; only a new record of that kind rebuilds it.
        with self._lock:
            view = self._views.get(name)
            if view is None:
                view = self._views[name] = tuple(getattr(self, name))
            return view

    def _add_artifact(self, artifact: SemanticArtifact, collection: str | None = None) -> None:
        # One lock scope, so the artifact and its Execution reference never disagree.
        with self._lock:
            if collection is not None:
                self._added.setdefault(collection, []).append(artifact)
            self._artifacts.append(artifact)
            self._views.pop("_artifacts", None)
            if isinstance(artifact, Evidence):
                self._evidence.append(artifact)
                self._views.pop("_evidence", None)
            elif isinstance(artifact, Decision):
                self._decisions.append(artifact)
                self._views.pop("_decisions", None)

    def _current(self) -> Execution:
        # Rebuild lazily, so recording stays constant-time however large the run is.
        if self._added:
            execution = self._execution
            self._execution = _unvalidated_copy(
                execution,
                {name: (*getattr(execution, name), *items) for name, items in self._added.items()},
            )
            self._added.clear()
        return self._execution

    def _append(self, name: str, record: BaseModel) -> None:
        with self._lock:
            self._added.setdefault(name, []).append(record)

    def _finish(self, plan: _Finalization, snapshot: Execution) -> bool:
        """Mark the run finished; return whether records were added since ``snapshot``."""
        with self._lock:
            stale = self._current() is not snapshot
            if plan.exception is not None:
                self._added.setdefault("exceptions", []).append(plan.exception)
            self._execution = _unvalidated_copy(
                self._current(), {"status": plan.status, "ended_at": plan.ended_at}
            )
            return stale

    def _next_sequence(self) -> int:
        with self._lock:
            value = self._sequence
            self._sequence += 1
            return value

    @contextlib.contextmanager
    def _admitted(self) -> Generator[None, None, None]:
        """Count one operation that may record or deliver the run's records.

        Raises:
            ValueError: If deletion of the run has begun.
        """
        with self._lock:
            # An operation started inside an admitted one (e.g. by a plugin
            # callback) is part of it, and deletion is already waiting for it.
            nested = self._state is _RunState.DELETING and operation_is_active(self)
            if self._state is not _RunState.ACTIVE and not nested:
                raise ValueError(f"run is {self._state.value}; nothing more can be recorded")
            self._operations += 1
        try:
            with operation_scope(self):
                yield
        finally:
            with self._lock:
                self._operations -= 1
                if self._operations == 0 and self._drained is not None:
                    self._drained.set_result(None)
                    self._drained = None

    def _begin_deletion(self) -> Future[None]:
        """Admit no new operation; the result resolves when the admitted ones have ended.

        Raises:
            ValueError: If the run has not begun finishing.
        """
        with self._lock:
            if self._finalization is None:
                raise ValueError("finish the run before deleting it")
            self._state = _RunState.DELETING
            drained: Future[None] = Future()
            if self._operations == 0:
                drained.set_result(None)
            else:
                self._drained = drained
            return drained

    def _abort_deletion(self) -> None:
        with self._lock:
            self._state = _RunState.ACTIVE
            self._drained = None

    def _erase(self) -> None:
        """Drop everything the run holds except a tombstone of its scope, status, and timing.

        The tombstone keeps only the application, tenant, graph, and run IDs:
        context metadata, thread, trace, and checkpoint IDs, the continued run,
        and the finalization records (exceptions, interrupt payloads, events)
        are released with the run's other records.
        """
        with self._lock:
            execution = self._current()
            context = execution.context
            self._execution = Execution(
                id=execution.id,
                context=ExecutionContext(
                    application_id=context.application_id,
                    tenant_id=context.tenant_id,
                    graph_id=context.graph_id,
                    run_id=context.run_id,
                ),
                status=execution.status,
                started_at=execution.started_at,
                ended_at=execution.ended_at,
            )
            for records in (self._artifacts, self._evidence, self._decisions):
                records.clear()
            self._views.clear()
            self._added.clear()
            self._finalization = None
            self._state = _RunState.DELETED


@dataclass(slots=True, eq=False)
class _Delivery:
    """One event's progress through capture, storage, and observability."""

    event: CanonicalEvent
    captured: bool | None = None
    written: bool = False
    emitted: bool = False


@dataclass(slots=True, eq=False)
class _Finalization:
    """The fixed outcome of finishing a run, and how far it has been carried out.

    Every record and event is built once, with its ID and sequence, so a retry
    after a partial failure re-delivers the same records rather than new ones.
    """

    status: ExecutionStatus
    ended_at: datetime
    exception: ExceptionEvent | None
    interactions: tuple[tuple[HumanInteraction, _Delivery], ...]
    terminal: _Delivery | None
    committed: bool = False
    # Set while one caller carries the plan out; concurrent callers wait on it.
    active: Future[None] | None = None

    @property
    def done(self) -> bool:
        return (
            self.committed
            and all(_delivered(delivery) for _, delivery in self.interactions)
            and (self.terminal is None or _delivered(self.terminal))
        )


def _delivered(delivery: _Delivery) -> bool:
    return delivery.captured is False or (delivery.written and delivery.emitted)


class FinishRunRequest(BaseModel):
    """How a run ended, passed to `XAIRuntime.finish_run`.

    The outcome is ``CANCELLED`` when ``cancelled`` is set, otherwise ``FAILED``
    when ``error`` is set, otherwise ``INTERRUPTED`` when ``interrupts`` or
    ``pending_nodes`` is non-empty, and ``COMPLETED`` otherwise.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    run: InstanceOf[Run] = Field(description="The run to finish; kept by identity.")
    error: BaseException | None = Field(
        default=None,
        description="The exception the run failed with; recorded as an `ExceptionEvent`.",
    )
    cancelled: bool = Field(default=False, description="Whether the run was cancelled.")
    interrupts: tuple[RunInterrupt, ...] = Field(
        default=(),
        description=(
            "The interrupts the run paused on. Each becomes one ``INTERRUPT`` "
            "`HumanInteraction` with the interrupt's ``id`` as ``request_reference`` "
            "and its ``value`` in the metadata."
        ),
    )
    pending_nodes: tuple[str, ...] = Field(
        default=(),
        description=(
            "The nodes a static breakpoint paused before. Without ``interrupts`` "
            "they are listed in one ``INTERRUPT`` interaction's metadata."
        ),
    )

    @property
    def status(self) -> ExecutionStatus:
        """The terminal status this request finishes the run with."""
        if self.cancelled:
            return ExecutionStatus.CANCELLED
        if self.error is not None:
            return ExecutionStatus.FAILED
        if self.interrupts or self.pending_nodes:
            return ExecutionStatus.INTERRUPTED
        return ExecutionStatus.COMPLETED


def _unvalidated_copy(execution: Execution, changes: Mapping[str, object]) -> Execution:
    # Only the runtime changes a run, with records and values it has validated already.
    return cast("Execution", BaseModel.model_copy(execution, update=changes))


_active_run: contextvars.ContextVar[tuple[XAIRuntime, Run] | None] = contextvars.ContextVar(
    "agxai_active_run", default=None
)
_active_runtimes: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar(
    "agxai_active_runtimes", default=frozenset()
)
_run_collector: contextvars.ContextVar[tuple[XAIRuntime, list[Run]] | None] = (
    contextvars.ContextVar("agxai_run_collector", default=None)
)


class _ThreadLoop:
    """One reusable event loop per thread for `XAIRuntime.run_sync`."""

    __slots__ = ("loop", "runner")

    def __init__(self) -> None:
        loop = asyncio.new_event_loop()
        self.loop = loop
        self.runner = asyncio.Runner(loop_factory=lambda: loop)

    def __del__(self) -> None:
        if not self.loop.is_running() and not self.loop.is_closed():
            self.loop.close()


_thread_loops = threading.local()


def _thread_runner() -> asyncio.Runner:
    holder: _ThreadLoop | None = getattr(_thread_loops, "holder", None)
    if holder is None:
        holder = _ThreadLoop()
        _thread_loops.holder = holder
    return holder.runner


class _HelperLoop:
    """A background event loop serving `XAIRuntime.run_sync` for one thread whose loop is busy.

    A thread that already runs an event loop cannot run another one, so its
    `run_sync` calls are executed here. Reusing one helper per thread avoids
    creating a thread and an event loop for every call. The helper stops when
    the calling thread releases it, and closes its loop in its own thread.
    """

    __slots__ = ("__weakref__", "loop")

    def __init__(self) -> None:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=_serve, args=(loop,), name="agxai-sync")
        thread.daemon = True
        thread.start()
        self.loop = loop
        weakref.finalize(self, _stop, loop)

    def run[Result](
        self, coroutine: Coroutine[Any, Any, Result], context: contextvars.Context
    ) -> Result:
        # Scheduling inside `context` makes the task run with a copy of it.
        future = context.run(asyncio.run_coroutine_threadsafe, coroutine, self.loop)
        return future.result()


def _serve(loop: asyncio.AbstractEventLoop) -> None:
    try:
        loop.run_forever()
    finally:
        loop.close()


def _stop(loop: asyncio.AbstractEventLoop) -> None:
    with contextlib.suppress(RuntimeError):  # the loop is already closed
        loop.call_soon_threadsafe(loop.stop)


def _thread_helper() -> _HelperLoop:
    helper: _HelperLoop | None = getattr(_thread_loops, "helper", None)
    if helper is None:
        helper = _HelperLoop()
        _thread_loops.helper = helper
    return helper


class _Slots:
    """A counting semaphore shared by every thread and event loop of one runtime.

    Waiters queue in FIFO order and are woken on their own loop as soon as a
    slot is released. Pending grants on stopped loops are reclaimed by active
    waiters, and grants to cancelled waiters are passed to the next waiter.
    """

    __slots__ = ("_free", "_grants", "_lock", "_waiters")

    def __init__(self, size: int) -> None:
        self._free = size
        self._lock = threading.Lock()
        self._waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = deque()
        self._grants: dict[asyncio.Future[None], asyncio.AbstractEventLoop] = {}

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        self._reclaim_stopped()
        with self._lock:
            if self._free and not self._waiters:
                self._free -= 1
                return
            waiter: asyncio.Future[None] = loop.create_future()
            self._waiters.append((loop, waiter))
        try:
            while not waiter.done():
                await asyncio.wait({waiter}, timeout=0.1)
                self._reclaim_stopped()
            await waiter
            with self._lock:
                if self._grants.pop(waiter, None) is None:
                    raise asyncio.CancelledError
        except BaseException:
            with self._lock:
                granted = self._grants.pop(waiter, None) is not None
                if not granted:
                    with contextlib.suppress(ValueError):  # already handed a slot
                        self._waiters.remove((loop, waiter))
            waiter.cancel()
            if granted:
                self.release()
            raise

    def _reclaim_stopped(self) -> None:
        with self._lock:
            stopped = [
                (waiter, loop) for waiter, loop in self._grants.items() if not loop.is_running()
            ]
            for waiter, _ in stopped:
                del self._grants[waiter]
        for waiter, loop in stopped:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(waiter.cancel)
            self.release()

    def release(self) -> None:
        with self._lock:
            while self._waiters:
                loop, waiter = self._waiters.popleft()
                try:
                    if not loop.is_running():
                        loop.call_soon_threadsafe(waiter.cancel)
                        continue
                    self._grants[waiter] = loop
                    loop.call_soon_threadsafe(self._grant, waiter)
                except RuntimeError:  # the waiter's loop is closed
                    self._grants.pop(waiter, None)
                    continue
                return
            self._free += 1

    def _grant(self, waiter: asyncio.Future[None]) -> None:
        with self._lock:
            if waiter not in self._grants:
                return
            done = waiter.done()
            if done:
                del self._grants[waiter]
            else:
                waiter.set_result(None)
        if done:
            self.release()


def _optional_string(value: Any) -> str | None:
    return None if value is None else str(value)


def _scope(context: ExecutionContext) -> tuple[str, str, str, UUID]:
    return (context.application_id, context.tenant_id, context.graph_id, context.run_id)


type _RunKey = tuple[str, str, UUID]


def _run_key(context: ExecutionContext) -> _RunKey:
    """The scope a run ID is unique in, and that stores and deletion select by."""
    return (context.application_id, context.tenant_id, context.run_id)


_MISSING: Any = object()
"""Stands for a state key that is absent, as opposed to present with ``None``."""


def _state_change(
    key: Any, before: Mapping[Any, Any], after: Mapping[Any, Any], *, full: bool
) -> StateChange | None:
    path = str(key)
    old_raw, new_raw = before.get(key, _MISSING), after.get(key, _MISSING)
    if old_raw is _MISSING:
        kind: StateChangeKind | None = StateChangeKind.ADDED
    elif new_raw is _MISSING:
        kind = StateChangeKind.REMOVED
    else:
        kind = None
    if is_sensitive_key(path):
        # Comparing the hidden values would disclose whether a credential changed.
        return StateChange(path=path, before=REDACTED, after=REDACTED, kind=kind) if full else None
    # A custom selection may return any values, so both sides are compared as JSON.
    old_value = None if old_raw is _MISSING else sanitize_value(old_raw)
    new_value = None if new_raw is _MISSING else sanitize_value(new_raw)
    if kind is None:
        kind = StateChangeKind.UNCHANGED if old_value == new_value else StateChangeKind.UPDATED
    if not full and kind is StateChangeKind.UNCHANGED:
        return None
    return StateChange(path=path, before=old_value, after=new_value, kind=kind)


class XAIRuntime:
    """Coordinate capture, storage, attribution, policy, and explanation for one application.

    A runtime owns its configuration and capability registry; nothing is
    process-global, so independent runtimes (per tenant, per graph, per test)
    can coexist in one process.
    """

    def __init__(self, config: XAIConfig | None = None) -> None:
        """Build a runtime with working in-memory defaults for every capability.

        Args:
            config: Identity, capture, redaction, failure, and concurrency
                settings. Defaults to ``XAIConfig()``; see `XAIConfig`.

        Note:
            Every capability is pre-registered with a default —
            `InMemoryProvenanceStore`, `NoOpObservability`, `HybridAttribution`,
            `StructuredExplanationEngine`, `DefaultPolicyProvider`, and
            `DefaultCapturePolicy` — so the runtime works with zero
            configuration. Call `register` to replace any of them, and
            ``runtime.plugins.add`` to add plugins.
        """
        self.config = config or XAIConfig()
        self.registry = Registry()
        for provider in (
            InMemoryProvenanceStore(),
            NoOpObservability(),
            HybridAttribution(),
            StructuredExplanationEngine(),
            DefaultPolicyProvider(),
            DefaultCapturePolicy(),
        ):
            self.registry.register(provider)
        self._redactor = self.config.redactor
        self.plugins = PluginManager._bound(
            self._prepare_plugin_artifact, self._admit_plugin_operation
        )
        self._slots = _Slots(self.config.max_concurrency)
        self._errors: deque[Exception] = deque(maxlen=100)
        self._closed = False
        self._lifecycle_lock = threading.Lock()
        self._active_operations = 0
        self._drained: Future[None] | None = None
        self._close_result: Future[None] | None = None
        self._run_lock = threading.Lock()
        self._finish_lock = threading.Lock()
        self._run_scopes: weakref.WeakKeyDictionary[Run, tuple[str, str, str, UUID]] = (
            weakref.WeakKeyDictionary()
        )
        # A run ID identifies one run within its application and tenant.
        self._runs: weakref.WeakValueDictionary[_RunKey, Run] = weakref.WeakValueDictionary()
        self._starting: set[_RunKey] = set()
        self._deleting: dict[_RunKey, Future[None]] = {}
        # Deleted run IDs are never started again here, so no record of them can reappear.
        self._deleted: set[_RunKey] = set()
        self._decision_runs: weakref.WeakValueDictionary[UUID, Run] = weakref.WeakValueDictionary()

    @property
    def errors(self) -> tuple[Exception, ...]:
        """The most recent instrumentation failures (up to 100), oldest first.

        Populated in every failure mode, including when an error is re-raised.
        """
        return tuple(self._errors)

    @property
    def current_run(self) -> Run | None:
        """The run of the instrumented call executing in the current context, if any."""
        active = _active_run.get()
        return active[1] if active is not None and active[0] is self else None

    def register[Provider: AnyProvider](self, provider: Provider) -> Provider:
        """Register a provider for every capability base class it subclasses.

        The capabilities are `ProvenanceStore`, `ObservabilityProvider`,
        `AttributionEngine`, `ExplanationEngine`, `PolicyProvider`, and
        `CapturePolicy`. The provider replaces the current provider of each.

        Raises:
            TypeError: If ``provider`` subclasses none of them.
            RuntimeError: If the runtime is closed.
        """
        self._ensure_open()
        return self.registry.register(provider)

    def instrument[Input, Output](
        self, graph: Runnable[Input, Output] | InstrumentedGraph[Input, Output]
    ) -> InstrumentedGraph[Input, Output]:
        """Wrap a compiled LangGraph graph (or any Runnable) for automatic capture.

        The returned `InstrumentedGraph` preserves the inputs, outputs, and
        behavior of every execution method and proxies every other attribute to
        ``graph``. Instrumenting a graph this runtime already instruments returns
        it unchanged; a graph instrumented by another runtime is re-wrapped for
        this one.

        Requires ``agxai[langgraph]``. For other frameworks, subclass
        `FrameworkInstrumentor` and invoke your instrumentor explicitly.
        """
        self._ensure_open()
        try:
            from agxai.integrations.langgraph import LangGraphInstrumentor
        except ModuleNotFoundError as error:
            if error.name is None or error.name.partition(".")[0] not in {
                "langgraph",
                "langchain_core",
            }:
                raise
            raise ImportError(
                "LangGraph instrumentation requires the optional extra: "
                'pip install "agxai[langgraph]"'
            ) from error
        return LangGraphInstrumentor(self).instrument(graph)

    @contextlib.contextmanager
    def activate_run(self, run: Run) -> Generator[Run, None, None]:
        """Make a run current in this context, restoring the previous run on exit.

        Framework instrumentors use this to scope `record_*` calls. Lifecycle
        management remains explicit: start the run before activation and finish
        it after the wrapped work completes.
        """
        self._require_run(run)
        tokens = self._enter(run)
        try:
            yield run
        finally:
            self._exit(tokens)

    @contextlib.contextmanager
    def collect_runs(self) -> Generator[list[Run], None, None]:
        """Collect every `Run` this runtime starts within the ``with`` block.

        Use it to keep a handle on runs started by instrumented calls, so you
        can read their artifacts or call `explain_decision` after the call
        returns. Collection follows context variables, so it includes runs
        started by tasks spawned inside the block (``asyncio.gather``, batch
        calls) and excludes runs started concurrently elsewhere. An inner
        ``collect_runs`` block takes precedence over an outer one.

        Example:
            ```python
            with runtime.collect_runs() as runs:
                await graph.ainvoke({"amount": 9200})
            (run,) = runs
            explanation = await runtime.explain_decision(
                ExplanationRequest(decision_id=run.decisions[-1].id)
            )
            ```
        """
        runs: list[Run] = []
        token = _run_collector.set((self, runs))
        try:
            yield runs
        finally:
            _run_collector.reset(token)

    def _is_instrumenting(self) -> bool:
        return id(self) in _active_runtimes.get()

    def _enter(self, run: Run) -> tuple[contextvars.Token[Any], contextvars.Token[Any]]:
        return (
            _active_run.set((self, run)),
            _active_runtimes.set(_active_runtimes.get() | {id(self)}),
        )

    @staticmethod
    def _exit(tokens: tuple[contextvars.Token[Any], contextvars.Token[Any]]) -> None:
        # A token created in another context (e.g. a generator resumed elsewhere) cannot reset.
        for variable, token in zip((_active_run, _active_runtimes), tokens, strict=True):
            with contextlib.suppress(ValueError, RuntimeError):
                variable.reset(token)

    def context_from_config(self, config: Mapping[str, Any] | None = None) -> ExecutionContext:
        """Build an `ExecutionContext` from a framework-neutral config mapping.

        The mapping uses ``metadata`` and ``configurable`` sections, compatible
        with LangChain's ``RunnableConfig`` but requiring no framework dependency.
        ``metadata`` keys ``xai_graph_id`` and ``xai_run_id`` name the graph and
        a new run (a new random run ID otherwise). ``xai_application_id`` and
        ``xai_tenant_id`` are handled by `XAIConfig.identity_metadata`: by
        default a value other than the configured one is rejected, because a
        caller must never choose the namespace its records go to.
        ``metadata["trace_id"]`` becomes the trace ID; ``configurable``
        ``thread_id`` and ``checkpoint_id`` are recorded. Remaining metadata,
        except `RUN_ID_METADATA_KEY`, is sanitized and kept as context metadata.

        Raises:
            ValueError: If ``xai_run_id`` is not a UUID, or if the metadata
                names another application or tenant and
                `XAIConfig.identity_metadata` is ``REJECT``.
        """
        metadata = dict((config or {}).get("metadata") or {})
        configurable = dict((config or {}).get("configurable") or {})
        run_id = metadata.get("xai_run_id")
        try:
            resolved_run_id = UUID(str(run_id)) if run_id else uuid4()
        except ValueError as exc:
            raise ValueError("metadata['xai_run_id'] must be a UUID") from exc
        application_id, tenant_id = self._namespace(metadata)
        return ExecutionContext(
            application_id=application_id,
            tenant_id=tenant_id,
            graph_id=str(metadata.get("xai_graph_id", self.config.graph_id)),
            run_id=resolved_run_id,
            thread_id=_optional_string(configurable.get("thread_id")),
            trace_id=_optional_string(metadata.get("trace_id")),
            checkpoint_id=_optional_string(configurable.get("checkpoint_id")),
            metadata=self._redactor.mapping(
                {
                    key: value
                    for key, value in metadata.items()
                    if not str(key).startswith("xai_") and key != RUN_ID_METADATA_KEY
                }
            ),
        )

    def _namespace(self, metadata: Mapping[str, Any]) -> tuple[str, str]:
        """Resolve a call's application and tenant under `XAIConfig.identity_metadata`."""
        configured = {
            "xai_application_id": self.config.application_id,
            "xai_tenant_id": self.config.tenant_id,
        }
        mode = self.config.identity_metadata
        if mode is IdentityMetadataMode.TRUSTED:
            resolved = {key: str(metadata.get(key, value)) for key, value in configured.items()}
        else:
            resolved = configured
            if mode is IdentityMetadataMode.REJECT:
                conflicting = sorted(
                    key
                    for key, value in configured.items()
                    if key in metadata and str(metadata[key]) != value
                )
                if conflicting:
                    raise ValueError(
                        f"metadata {conflicting} names another application or tenant than "
                        "this runtime's configuration; derive identity from authenticated "
                        "server-side context (see XAIConfig.identity_metadata)"
                    )
        return resolved["xai_application_id"], resolved["xai_tenant_id"]

    async def start_run(self, request: StartRunRequest) -> Run:
        """Start a run: record a ``RUNNING`` `Execution` and an ``execution.started`` event.

        Instrumented calls do this for you. Call it directly only to record
        artifacts for work that does not go through an instrumented graph, and
        make the run current with `activate_run` while recording into it.

        Args:
            request: The run's context (a new run with the configured
                identifiers when omitted) and the run it continues.

        A run ID identifies one run within its application and tenant,
        whatever its graph: stores and `delete_run` select records by
        application, tenant, and run ID. Starting a run ID this runtime holds,
        is starting, or is deleting is rejected, and so is one whose records
        the registered store already holds (when its query accepts a
        `StoreFilter`). The store is queried, not reserved, so two runtimes or
        processes starting the same ID at once are not detected; generate a
        new run ID per run, and link a resumed run to the earlier one with
        ``continuation_of`` rather than reusing its ID. A run ID deleted with
        `delete_run` is not started again by this runtime, so none of its
        operations can recreate the deleted records.

        Raises:
            RuntimeError: If the runtime is closed.
            ValueError: If redaction would change an identifier of the context,
                or the run ID is already in use for its application and tenant.
        """
        self._ensure_open()
        requested = request.context
        if requested is None:
            context = self.context_from_config(None)
        else:
            context = self._redactor.model(requested)
            if _scope(context) != _scope(requested):
                raise ValueError("run context contains an unsafe identifier")
        key = _run_key(context)
        with self._run_lock:
            if key in self._deleted:
                raise ValueError("run ID was deleted; start the run with a new run ID")
            if key in self._starting or key in self._deleting or key in self._runs:
                raise ValueError("run ID is already in use for this application and tenant")
            self._starting.add(key)
        try:
            return await self._start(context, request.continuation_of)
        finally:
            with self._run_lock:
                self._starting.discard(key)

    async def _start(self, context: ExecutionContext, continuation_of: UUID | None) -> Run:
        if await self._stored_run_exists(context):
            raise ValueError("run ID is already in use for this application and tenant")
        execution = Execution(
            context=context,
            status=ExecutionStatus.RUNNING,
            started_at=utc_now(),
            continuation_of=None if continuation_of == context.run_id else continuation_of,
        )
        run = Run(execution)
        execution_written = False
        try:
            execution_written = await self._write(execution)
            await self._event(
                ExecutionStartedEvent(context=execution.context, sequence=run._next_sequence())
            )
        except BaseException:
            if execution_written:
                failed = _unvalidated_copy(
                    execution, {"status": ExecutionStatus.FAILED, "ended_at": utc_now()}
                )
                try:
                    await self._write(failed)
                except Exception as cleanup_error:
                    logger.warning(
                        "could not persist failed startup state: %s", type(cleanup_error).__name__
                    )
            raise
        with self._run_lock:
            self._run_scopes[run] = _scope(context)
            self._runs[_run_key(context)] = run
        collector = _run_collector.get()
        if collector is not None and collector[0] is self:
            collector[1].append(run)
        return run

    async def _stored_run_exists(self, context: ExecutionContext) -> bool:
        """Whether the registered store already holds records of the run's ID.

        A query, not a reservation: two runtimes that start the same run ID at
        the same moment are not detected, which the caller's unique IDs prevent.
        """
        store = self.registry.get(ProvenanceStore)
        if store is None:
            return False
        query = StoreFilter(
            application_id=context.application_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            limit=1,
        )

        async def exists() -> bool:
            items: Any = None
            try:
                items = store.query(query)
                async for _ in items:
                    return True
            except TypeError:
                # The store's query type is not `StoreFilter`, so it cannot be asked.
                return False
            finally:
                close = getattr(items, "aclose", None)
                if close is not None:
                    await close()
            return False

        return await self._run_operation(exists) is True

    async def finish_run(self, request: FinishRunRequest) -> None:
        """Finish a run as completed, failed, cancelled, or interrupted, and persist it.

        Instrumented calls do this for you. Finishing is idempotent: the first
        call fixes the outcome, every record and event it produces, and their
        IDs. When a step fails, the run stays ``RUNNING`` until its final
        `Execution` is stored, and calling again with the same outcome resumes
        the remaining steps without duplicating records or events; once every
        step has succeeded, further calls do nothing. Concurrent calls wait for
        the call in progress. Retries are in-process only: a run whose
        finalization was interrupted by a process exit is not resumed.

        The steps are: deliver the ``INTERRUPT`` interactions of an interrupted
        run, store the final `Execution`, mark the run finished, then deliver
        the ``execution.completed`` or ``execution.failed`` event.

        Raises:
            ValueError: If the run is not owned by this runtime, or is already
                finishing with a different status.
        """
        run = self._require_run(request.run)
        # Callers waiting for the finisher stay admitted too, so deletion waits
        # for the final Execution and terminal event however they are carried out.
        with run._admitted():
            while True:
                with self._finish_lock:
                    plan = run._finalization
                    if plan is None:
                        plan = run._finalization = self._finalization_plan(run, request)
                    elif plan.status is not request.status:
                        raise ValueError(f"run is already finishing as {plan.status.value}")
                    if plan.done:
                        return
                    active = plan.active
                    if active is None:
                        active = plan.active = Future()
                        break
                await wait_for_shared_future(active)
            try:
                await self._carry_out(run, plan)
            finally:
                with self._finish_lock:
                    plan.active = None
                active.set_result(None)

    def _finalization_plan(self, run: Run, request: FinishRunRequest) -> _Finalization:
        status = request.status
        context = run._execution.context
        exception: ExceptionEvent | None = None
        interactions: list[tuple[HumanInteraction, _Delivery]] = []
        terminal: _Delivery | None = None
        if status is ExecutionStatus.INTERRUPTED:
            requests = [
                HumanInteractionInput(
                    interaction_type=HumanInteractionType.INTERRUPT,
                    request_reference=item.id,
                    metadata={"value": item.value},
                )
                for item in request.interrupts
            ] or [
                HumanInteractionInput(
                    interaction_type=HumanInteractionType.INTERRUPT,
                    metadata={"pending_nodes": list(request.pending_nodes)},
                )
            ]
            for item in requests:
                interaction = self._redactor.model(self._interaction(context, item))
                event = InterruptEvent(
                    context=context, sequence=run._next_sequence(), interaction=interaction
                )
                interactions.append((interaction, _Delivery(self._redactor.model(event))))
        elif status is ExecutionStatus.COMPLETED:
            terminal = _Delivery(
                self._redactor.model(
                    ExecutionCompletedEvent(context=context, sequence=run._next_sequence())
                )
            )
        else:
            error = request.error
            message = self._redactor.value(error) if error is not None else ""
            if not isinstance(message, str):
                raise ValueError("exception message could not be sanitized")
            cancelled = status is ExecutionStatus.CANCELLED
            exception = self._redactor.model(
                ExceptionEvent(
                    context=context,
                    exception_type=type(error).__name__ if error else "CancelledError",
                    message=message or ("execution cancelled" if cancelled else "execution failed"),
                )
            )
            terminal = _Delivery(
                self._redactor.model(
                    ExecutionFailedEvent(
                        context=context, sequence=run._next_sequence(), error=exception
                    )
                )
            )
        return _Finalization(
            status=status,
            ended_at=utc_now(),
            exception=exception,
            interactions=tuple(interactions),
            terminal=terminal,
        )

    async def _carry_out(self, run: Run, plan: _Finalization) -> None:
        for interaction, delivery in plan.interactions:
            if delivery.captured is None:
                delivery.captured = await self._captured(delivery.event)
                if delivery.captured:
                    run._append("human_interactions", interaction)
            await self._deliver(delivery)
        if not plan.committed:
            snapshot = run.execution
            changes: dict[str, object] = {"status": plan.status, "ended_at": plan.ended_at}
            if plan.exception is not None:
                changes["exceptions"] = (*snapshot.exceptions, plan.exception)
            if not await self._write(_unvalidated_copy(snapshot, changes)):
                return
            stale = run._finish(plan, snapshot)
            plan.committed = True
            if stale:
                # Records added while the final Execution was being stored.
                await self._persist_if_finished(run)
        if plan.terminal is not None:
            await self._deliver(plan.terminal)

    async def record_human_interaction(
        self, interaction: HumanInteractionInput
    ) -> HumanInteraction:
        """Record a human-in-the-loop interrupt, approval, rejection, edit, or resume.

        Instrumented calls record LangGraph ``interrupt()`` pauses and
        ``Command(resume=...)`` continuations automatically; call this for
        approvals or edits made outside the graph.

        Args:
            interaction: What the human did.
        """
        target = self._require_run()
        artifact = self._interaction(target._execution.context, interaction)
        return await self._record(
            target,
            "human_interactions",
            artifact,
            InterruptEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                interaction=artifact,
            ),
        )

    async def record_state_delta(self, delta: StateDeltaInput) -> StateTransition | None:
        """Record a node's state change, filtered by ``config.capture_state``.

        The states arrive as sanitized JSON (see `StateDeltaInput`), and
        credential-named keys are never recorded with their values. Instrumented graphs call this
        automatically, passing the node's input state as ``before`` and that
        state updated with the node's output as ``after``; for reducer channels
        such as ``messages``, ``after`` is the value the node wrote, not the
        reduced channel value.

        Args:
            delta: The node and the states observed before and after it ran.

        Returns:
            The recorded `StateTransition`, or ``None`` when there is no active
            run, ``capture_state`` is ``NONE``, or nothing was selected to record.
        """
        target = self._resolve_run()
        mode = self.config.capture_state
        if target is None or mode is CaptureMode.NONE:
            return None
        before_state: Mapping[str, Any] = delta.before or {}
        after_state: Mapping[str, Any] = delta.after or {}
        if mode is CaptureMode.CUSTOM:
            selected = self._custom_selection(before_state, after_state)
            if selected is None:
                return None
            after_state = selected
            keys: list[Any] = list(selected)
        else:
            keys = list(dict.fromkeys([*before_state, *after_state]))
            if mode is CaptureMode.SELECTIVE:
                keys = [key for key in keys if str(key) in self.config.capture_fields]
        full = mode is CaptureMode.FULL
        changes = [
            change
            for key in keys
            if (change := _state_change(key, before_state, after_state, full=full)) is not None
        ]
        if not changes:
            return None
        transition = StateTransition(
            context=target._execution.context,
            node_id=delta.node_id,
            changes=changes,
            capture_mode=mode,
            metadata=delta.model_dump()["metadata"],
        )
        return await self._record(
            target,
            "state_transitions",
            transition,
            StateTransitionEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                transition=transition,
            ),
        )

    async def record_node(self, node: NodeExecutionInput) -> NodeExecution:
        """Record the timing and outcome of one node execution.

        Instrumented graphs record every LangGraph node automatically.

        Args:
            node: The node, its status, and its timing.
        """
        target = self._require_run()
        artifact = NodeExecution(
            context=target._execution.context,
            node_id=node.node_id,
            parent_node_id=node.parent_node_id,
            status=node.status,
            started_at=node.started_at,
            ended_at=node.ended_at or utc_now(),
            attempt=node.attempt,
            metadata=node.model_dump()["metadata"],
        )
        return await self._record(
            target,
            "nodes",
            artifact,
            NodeExecutionEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                node=artifact,
            ),
        )

    async def record_evidence(self, evidence: EvidenceInput) -> Evidence:
        """Record material that supports an upcoming decision.

        See [Concepts: Evidence](../guide/concepts/evidence.md).

        Args:
            evidence: What the evidence is and where it came from.

        Returns:
            The recorded `Evidence`, with a runtime-generated ID and context.
        """
        target = self._require_run()
        artifact = Evidence(
            context=target._execution.context,
            **evidence.model_dump(),
        )
        return await self._semantic(target, artifact)

    async def record_decision(self, decision: DecisionInput) -> Decision:
        """Record the action an application selected, and on what basis.

        See [Concepts: Decisions](../guide/concepts/decisions.md) and
        [Concepts: Attribution](../guide/concepts/attribution.md) for how
        ``factors`` and ``evidence_ids`` feed attribution.

        Args:
            decision: The selected action, its alternatives, factors, and evidence.

        Returns:
            The recorded `Decision`, with a runtime-generated ID and context.
        """
        target = self._require_run()
        artifact = Decision(
            context=target._execution.context,
            **decision.model_dump(),
        )
        return await self._semantic(target, artifact)

    async def record_tool(self, tool: ToolExecutionInput) -> ToolExecution:
        """Record one tool invocation; instrumented graphs record tool calls automatically.

        Args:
            tool: The tool, its outcome, and references to its input and output.
        """
        target = self._require_run()
        artifact = ToolExecution(
            context=target._execution.context,
            tool_id=tool.tool_id or tool.tool_name,
            tool_name=tool.tool_name,
            tool_call_id=tool.tool_call_id,
            status=tool.status,
            input_reference=tool.input_reference,
            output_reference=tool.output_reference,
            latency_ms=tool.latency_ms,
            metadata=tool.model_dump()["metadata"],
        )
        return await self._record(
            target,
            "tools",
            artifact,
            ToolExecutionEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                tool=artifact,
            ),
        )

    async def record_retrieval(self, retrieval: RetrievalInput) -> RetrievalExecution:
        """Record one retriever call; instrumented graphs record retrievers automatically.

        Args:
            retrieval: The retriever and the documents it returned.
        """
        target = self._require_run()
        artifact = RetrievalExecution(
            context=target._execution.context,
            **retrieval.model_dump(),
        )
        return await self._record(
            target,
            "retrievals",
            artifact,
            RetrievalExecutionEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                retrieval=artifact,
            ),
        )

    async def record_checkpoint(self, checkpoint: CheckpointInput) -> CheckpointReference:
        """Link the run to a framework checkpoint, e.g. one a decision can be replayed from.

        Instrumented calls of a checkpointed graph record their checkpoints
        automatically (see `XAIConfig.capture_checkpoints`). Call this for
        checkpoints read elsewhere, from ``graph.get_state(config).config`` (and
        ``.parent_config``).

        Args:
            checkpoint: The ``configurable["checkpoint_id"]`` and its parent.

        Returns:
            The recorded `CheckpointReference`.
        """
        target = self._require_run()
        artifact = CheckpointReference(
            context=target._execution.context,
            checkpoint_id=checkpoint.checkpoint_id,
            parent_checkpoint_id=checkpoint.parent_checkpoint_id,
            restored=checkpoint.restored,
            metadata=checkpoint.model_dump()["metadata"],
        )
        return await self._record(
            target,
            "checkpoints",
            artifact,
            CheckpointEvent(
                context=target._execution.context,
                sequence=target._next_sequence(),
                checkpoint=artifact,
            ),
        )

    async def record_memory(self, memory: MemoryInput) -> MemoryReference:
        """Record a read from or write to long-term memory, by reference.

        The reference is kept on the run, in `Run.artifacts` and the run's
        `Execution.memory` together, then delivered to the plugins. When
        delivery fails and the failure mode raises, the reference stays kept in
        both, so the two never disagree.

        Args:
            memory: The memory item, the operation, and where it lives.
        """
        target = self._require_run()
        artifact = MemoryReference(
            context=target._execution.context,
            memory_id=memory.memory_id,
            operation=memory.operation,
            namespace=memory.namespace,
            content_reference=memory.content_reference,
            private=memory.private,
            metadata=memory.model_dump()["metadata"],
        )
        return await self._semantic(target, artifact, "memory")

    async def record_provenance(self, provenance: ProvenanceInput) -> ProvenanceLink:
        """Record a provenance edge from an upstream ``source`` to a downstream ``target``.

        See [Concepts: Provenance](../guide/concepts/provenance.md); walk the edges
        later with ``store.parents``, ``store.children``, and ``store.lineage``.

        Args:
            provenance: The source, the target, and how the target relates to it.

        Returns:
            The recorded `ProvenanceLink`.
        """
        target = self._require_run()
        link = ProvenanceLink(
            source_id=provenance.source_id,
            target_id=provenance.target_id,
            relation=provenance.relation,
            context=target._execution.context,
            metadata=provenance.model_dump()["metadata"],
        )
        link = self._redactor.model(link)
        with target._admitted():
            await self._write(link)
        return link

    async def record_artifact[DerivedT: AttributionResult | Explanation | PolicyDecision](
        self, artifact: DerivedT
    ) -> DerivedT:
        """Keep an attribution, explanation, or policy decision with its run.

        These are complete canonical records produced by `attribute`,
        `explain`, or an engine or policy, so the operation takes the model
        itself rather than a request model. Evidence, decisions, and memory
        are recorded with their own ``record_*`` methods, which own their IDs,
        timestamps, and context; they are rejected here.

        Returns:
            The validated, sanitized artifact, which is also delivered to plugins.

        Raises:
            TypeError: If the artifact is not an `AttributionResult`,
                `Explanation`, or `PolicyDecision`.
            ValueError: If the artifact is invalid or belongs to a different run.
        """
        if type(artifact) not in (AttributionResult, Explanation, PolicyDecision):
            raise TypeError(
                "record_artifact accepts an AttributionResult, Explanation, or "
                "PolicyDecision; record evidence, decisions, and memory with "
                "their record_* methods"
            )
        self._ensure_open()
        context = artifact.context
        scope = _scope(context) if isinstance(context, ExecutionContext) else None
        with self._run_lock:
            owners = [run for run, owned in self._run_scopes.items() if owned == scope]
        if not owners:
            raise ValueError("artifact does not belong to a live run of this runtime")
        return await self._semantic(owners[-1], artifact)

    async def attribute(self, context: ExplanationContext) -> AttributionResult:
        """Run the registered `AttributionEngine` on ``context``.

        `explain` calls this when ``context.attribution`` is ``None``.

        Raises:
            XAIInstrumentationError: If the engine fails.
        """
        self._ensure_open()
        engine = self.registry.require(AttributionEngine)
        result = await self._run_operation(lambda: engine.attribute(context))
        if result is None:
            raise XAIInstrumentationError("attribution failed; see XAIRuntime.errors")
        return result

    async def explain(self, context: ExplanationContext) -> Explanation:
        """Assemble a policy-filtered explanation of ``context`` for ``context.audience``.

        The registered policy, attribution, and explanation providers determine
        the result. Existing ``context.attribution`` is reused; an LLM-backed
        engine requires ``config.llm_explanation_enabled``. See
        [Concepts: Explanations](../guide/concepts/explanations.md).

        Raises:
            XAIInstrumentationError: If the LLM gate is closed, or the exposure
                policy, attribution, or explanation fails — in every failure
                mode, because an unfiltered or partial explanation is never
                returned.
        """
        self._ensure_open()
        engine = self.registry.require(ExplanationEngine)
        if engine.requires_llm and not self.config.llm_explanation_enabled:
            raise XAIInstrumentationError(
                "LLM explanation engine is registered but disabled in XAIConfig"
            )
        _validate_context(context)
        policy = self.registry.require(PolicyProvider)
        decision = await self._run_operation(lambda: policy.evaluate(context))
        if decision is None:
            raise XAIInstrumentationError(
                "exposure policy evaluation failed; see XAIRuntime.errors"
            )
        if (
            decision.action is not PolicyAction.EXPOSE
            or _scope(decision.context) != _scope(context.execution.context)
            or (decision.audience is not None and decision.audience != context.audience)
        ):
            raise XAIInstrumentationError("exposure policy returned a mismatched decision")
        prepared = context.model_copy(update={"policies": [*context.policies, decision]})
        if prepared.attribution is None and not _has_related_restriction(prepared):
            prepared = prepared.model_copy(update={"attribution": await self.attribute(prepared)})
        _validate_context(prepared)
        sanitized = self._redactor.model(prepared)
        # Redaction patterns must not alter policy field names and weaken authorization.
        sanitized_policies = [
            clean.model_copy(
                update={
                    "allowed_fields": original.allowed_fields,
                    "denied_fields": original.denied_fields,
                }
            )
            for original, clean in zip(prepared.policies, sanitized.policies, strict=True)
        ]
        prepared = sanitized.model_copy(update={"policies": sanitized_policies})
        _validate_context(prepared)

        async def render() -> Explanation:
            if type(engine) in (StructuredExplanationEngine, LLMExplanationEngine):
                return await engine.explain(prepared)
            approved = await StructuredExplanationEngine().explain(prepared)
            if _has_related_restriction(prepared):
                return approved
            filtered = _filtered_engine_context(prepared, approved)
            result = await engine.explain(filtered)
            return _enforce_custom_output(result, approved)

        explanation = await self._run_operation(render)
        if explanation is None:
            raise XAIInstrumentationError("explanation failed; see XAIRuntime.errors")
        return explanation

    async def explain_decision(self, request: ExplanationRequest) -> Explanation:
        """Explain a recorded decision using the evidence captured in its run.

        Builds the `ExplanationContext` from the run's `Execution`, the
        decision as it was recorded, and the evidence the decision or its factors
        reference (all of the run's evidence when they reference none), then
        calls `explain`. The decision is found among the runs this runtime
        still holds a reference to, wherever the call is made from; keep the
        `Run` (see `collect_runs`) to explain its decisions later.

        Args:
            request: The ID of a decision recorded with `record_decision`, and
                the audience.

        Raises:
            ValueError: If no live run of this runtime recorded the decision.
        """
        self._ensure_open()
        with self._run_lock:
            target = self._decision_runs.get(request.decision_id)
        decision = (
            None
            if target is None
            else next((item for item in target.decisions if item.id == request.decision_id), None)
        )
        if target is None or decision is None:
            raise ValueError("decision was not recorded in a live run of this runtime")
        referenced = set(decision.evidence_ids)
        for factor in decision.factors:
            referenced.update(factor.evidence_ids)
        evidence = [item for item in target.evidence if not referenced or item.id in referenced]
        return await self.explain(
            ExplanationContext(
                execution=target.execution,
                decision=decision,
                evidence=evidence,
                audience=request.audience,
            )
        )

    async def delete_run(self, request: DeleteRunRequest) -> RunDeletionReport:
        """Ask every sink that received the run's records to delete them, and report each outcome.

        The sinks are the registered `ProvenanceStore`, each plugin, the
        registered `ObservabilityProvider`, and the run as this runtime holds
        it. Only records of the context's application, tenant, and run are
        deleted. A sink's failure does not stop the others: it is reported as
        ``FAILED``, logged by exception type, and added to `errors`, in every
        failure mode. Plugins and providers that cannot delete are reported as
        ``UNSUPPORTED``, and their copies remain. Repeating the request is
        safe, and retries the sinks that failed; concurrent requests for one
        run are carried out one after the other.

        Deletion first stops the run from admitting new operations, then waits
        for the ones already admitted, such as a record being delivered or the
        run finishing, so none of them can write the run's records again after
        the sinks deleted them. Operations of other runs are not waited for.
        Then the run's `Run` handles are erased: they keep only a tombstone
        `Execution` with the run's application, tenant, graph, and run IDs, its
        status, and its timing, and stop being owned by this runtime, so
        nothing more can be recorded into the run and its decisions can no
        longer be explained. This runtime does not start a run with the deleted
        run ID again. Records the application already read from a
        handle are its own and are not affected. Backups, exports, and copies
        made by a backend or a third party are outside the report.

        The runtime does not authenticate or authorize the caller: the context's
        scope selects records, and is not an access check. Authorize the caller
        for the application, tenant, and run, and build the context from
        trusted values, before calling it.

        Raises:
            RuntimeError: If the runtime is closed, or the request is made from
                inside one of the run's own operations, such as a plugin
                callback, which deletion would wait for.
            ValueError: If the run is starting or has not finished; finish it
                first, so that finishing cannot write its records again.
        """
        self._ensure_open()
        context = request.context
        key = _run_key(context)
        while True:
            with self._run_lock:
                if key in self._starting:
                    raise ValueError("finish the run before deleting it")
                pending = self._deleting.get(key)
                if pending is None:
                    done: Future[None] = Future()
                    self._deleting[key] = done
                    run = self._runs.get(key)
                    break
            await wait_for_shared_future(pending)
        try:
            return await self._delete(context, run)
        finally:
            with self._run_lock:
                del self._deleting[key]
            done.set_result(None)

    async def _erase_run(self, run: Run) -> None:
        """Wait for the run's admitted operations, then erase what the runtime holds of it."""
        if operation_is_active(run):
            raise RuntimeError("a run cannot be deleted from inside one of its own operations")
        drained = run._begin_deletion()
        try:
            await wait_for_shared_future(drained)
            if run.execution.ended_at is None:
                # Finishing failed before the final Execution was stored.
                raise ValueError("finish the run before deleting it")
        except BaseException:
            run._abort_deletion()
            raise
        with self._run_lock:
            self._runs.pop(_run_key(run._execution.context), None)
            self._run_scopes.pop(run, None)
            for decision_id, owner in list(self._decision_runs.items()):
                if owner is run:
                    del self._decision_runs[decision_id]
        run._erase()

    async def _delete(self, context: ExecutionContext, run: Run | None) -> RunDeletionReport:
        if run is not None:
            await self._erase_run(run)
        with self._run_lock:
            self._deleted.add(_run_key(context))
        results = [
            SinkDeletion(
                sink="runtime",
                name=type(self).__name__,
                status=DeletionStatus.COMPLETED,
                deleted=0 if run is None else 1,
            )
        ]
        store = self.registry.get(ProvenanceStore)
        if store is not None:
            results.append(await self._delete_from("store", store, True, context))
        # Plugins are asked one at a time and reported by registration name, so
        # each outcome is attributable even when two plugins share a class.
        for registration in self.plugins.registrations:
            plugin = registration.plugin
            outcome = await self._delete_from(
                "plugin", plugin, plugin.supports_run_deletion, context, registration.name
            )
            results.append(outcome)
        observer = self.registry.get(ObservabilityProvider)
        if observer is not None:
            results.append(
                await self._delete_from(
                    "observability", observer, observer.supports_run_deletion, context
                )
            )
        return RunDeletionReport(
            application_id=context.application_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            results=tuple(results),
        )

    async def _delete_from(
        self,
        sink: Literal["store", "plugin", "observability"],
        provider: ProvenanceStore | XAIPlugin | ObservabilityProvider,
        supported: bool,
        context: ExecutionContext,
        registration: str | None = None,
    ) -> SinkDeletion:
        name = type(provider).__name__

        def report(
            status: DeletionStatus, deleted: int | None = None, error: str | None = None
        ) -> SinkDeletion:
            return SinkDeletion(
                sink=sink,
                name=name,
                registration=registration,
                status=status,
                deleted=deleted,
                error=error,
            )

        if not supported:
            return report(DeletionStatus.UNSUPPORTED)
        with self._lifecycle_lock:
            closed = self._closed
            if not closed:
                self._active_operations += 1
        if closed:
            # Shutdown began during the request: this sink was not asked, so its records remain.
            return report(DeletionStatus.FAILED, error="RuntimeError")
        try:
            with operation_scope(self):
                async with asyncio.timeout(self.config.operation_timeout_seconds):
                    deleted = await provider.delete_run(context)
            if type(deleted) is not int or deleted < 0:
                raise TypeError("delete_run must return a non-negative int")
        except Exception as error:
            self._errors.append(error)
            logger.warning(
                "agxai run deletion failed in %s %s: %s",
                sink,
                registration or name,
                type(error).__name__,
            )
            return report(DeletionStatus.FAILED, error=type(error).__name__)
        finally:
            with self._lifecycle_lock:
                self._active_operations -= 1
                if self._active_operations == 0 and self._drained is not None:
                    self._drained.set_result(None)
        return report(DeletionStatus.COMPLETED, deleted=deleted)

    async def flush(self) -> None:
        """Flush the observability provider and every plugin as one in-flight operation.

        Call this at natural checkpoints when a provider buffers events.
        """
        await self._run_operation(self._flush_components)

    async def _flush_components(self) -> None:
        observer = self.registry.get(ObservabilityProvider)
        errors: list[Exception] = []
        if observer is not None:
            try:
                await observer.flush()
            except Exception as error:
                errors.append(error)
        try:
            await self.plugins.flush()
        except Exception as error:
            errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("multiple components failed to flush", errors)

    async def close(self) -> None:
        """Flush, then close the store, the observability provider, and every plugin.

        New operations are rejected once shutdown begins. In-flight provider
        calls finish before cleanup; concurrent close callers share the same
        result. Cancellation is propagated after cleanup completes.
        """
        if operation_is_active(self):
            raise RuntimeError("cannot close a runtime from its active instrumentation operation")
        with self._lifecycle_lock:
            result = self._close_result
            owner = result is None
            if owner:
                self._closed = True
                self.plugins._seal()
                result = Future()
                drained = Future()
                self._close_result = result
                self._drained = drained
                if self._active_operations == 0:
                    drained.set_result(None)
            elif result.done():
                return
        assert result is not None
        if not owner:
            await wait_for_shared_future(result)
            return
        drained = self._drained
        assert drained is not None
        task = asyncio.create_task(self._finish_close(result, drained))
        try:
            await wait_protected(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await wait_protected(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error(
                    "Runtime cleanup failed while shutdown was cancelled: %s",
                    type(error).__name__,
                )
            raise

    async def _finish_close(self, result: Future[None], drained: Future[None]) -> None:
        try:
            await asyncio.wrap_future(drained)
            await self._close_components()
        except BaseException as error:
            result.set_exception(error)
            raise
        else:
            result.set_result(None)

    async def _close_components(self) -> None:
        steps: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: self._call_optional(ObservabilityProvider, "flush", lifecycle=True),
            lambda: self._run_operation(self.plugins.flush, lifecycle=True),
            lambda: self._call_optional(ProvenanceStore, "close", lifecycle=True),
            lambda: self._call_optional(ObservabilityProvider, "close", lifecycle=True),
            lambda: self._run_operation(self.plugins.close, lifecycle=True),
        )
        failures: list[XAIInstrumentationError] = []
        cancelled: asyncio.CancelledError | None = None
        for step in steps:
            try:
                await step()
            except XAIInstrumentationError as error:
                failures.append(error)
            except asyncio.CancelledError as error:
                cancelled = cancelled or error
        if cancelled is not None:
            if failures:
                logger.error("Runtime cleanup also failed during cancellation")
            raise cancelled
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise XAIInstrumentationError(
                f"multiple lifecycle operations failed; first: {failures[0]}"
            ) from ExceptionGroup("lifecycle operations failed", failures)

    def run_sync[Result](self, coroutine: Coroutine[Any, Any, Result]) -> Result:
        """Run ``coroutine`` to completion from synchronous code.

        The caller's context variables (for example an active OpenTelemetry
        span) propagate. This also works when the calling thread already runs
        an event loop. Event-loop-bound clients must be used on their owning
        loop.
        """
        context = contextvars.copy_context()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return _thread_runner().run(coroutine, context=context)
        return _thread_helper().run(coroutine, context)

    def _custom_selection(
        self, before: Mapping[str, Any], after: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        # XAIConfig rejects CaptureMode.CUSTOM without a selector.
        capture = cast("StateSelector", self.config.custom_state_capture)
        try:
            return capture(StateCaptureRequest(before=before, after=after))
        except Exception as error:
            self._handle_failure(error)
            return None

    @staticmethod
    def _interaction(
        context: ExecutionContext, interaction: HumanInteractionInput
    ) -> HumanInteraction:
        return HumanInteraction(
            context=context,
            interaction_type=interaction.interaction_type,
            actor_reference=interaction.actor_reference,
            request_reference=interaction.request_reference,
            response_reference=interaction.response_reference,
            metadata=interaction.model_dump()["metadata"],
        )

    async def _event(self, event: CanonicalEvent) -> None:
        await self._deliver(_Delivery(self._redactor.model(event)))

    async def _record[RecordT: BaseModel](
        self, run: Run, collection: str, item: RecordT, event: CanonicalEvent
    ) -> RecordT:
        with run._admitted():
            item = self._redactor.model(item)
            event = self._redactor.model(event)
            # A record the capture policy drops is kept nowhere, not even in the
            # Execution, so it cannot reach the store through the final snapshot.
            if not await self._captured(event):
                return item
            run._append(collection, item)
            await self._deliver(_Delivery(event, captured=True))
            await self._persist_if_finished(run)
            return item

    async def _captured(self, event: CanonicalEvent) -> bool:
        capture = self.registry.get(CapturePolicy)
        # The default policy allows every event, so it is not evaluated.
        if capture is None or type(capture) is DefaultCapturePolicy:
            return True
        decision = await self._run_operation(lambda: capture.evaluate(event))
        # An event whose policy could not be evaluated is not captured.
        return decision is not None and decision.allowed

    async def _deliver(self, delivery: _Delivery) -> None:
        """Carry out the steps of ``delivery`` that have not succeeded yet."""
        if delivery.captured is None:
            delivery.captured = await self._captured(delivery.event)
        if not delivery.captured:
            return
        if not delivery.written:
            delivery.written = await self._write(delivery.event)
        if not delivery.emitted:
            delivery.emitted = await self._emit(delivery.event)

    async def _emit(self, event: CanonicalEvent) -> bool:
        observer = self.registry.get(ObservabilityProvider)
        # The default provider discards every event, so nothing is sent to it.
        if observer is None or type(observer) is NoOpObservability:
            return True

        async def emit() -> bool:
            await observer.emit(event)
            return True

        return await self._run_operation(emit) is True

    async def _write(self, item: Execution | ProvenanceLink | CanonicalEvent) -> bool:
        """Store ``item``; return whether no failure occurred.

        Returns ``True`` without storing anything when no store is registered.
        """
        item = self._redactor.model(item)
        store = self.registry.get(ProvenanceStore)
        if store is not None:

            async def write() -> bool:
                await store.write(item)
                return True

            return await self._run_operation(write) is True
        if self.config.failure_mode is FailureMode.STRICT:
            observer = self.registry.get(ObservabilityProvider)
            if (
                isinstance(item, Execution | ProvenanceLink)
                or observer is None
                or isinstance(observer, NoOpObservability)
            ):
                raise XAIInstrumentationError("strict mode requires a provenance store")
        return True

    async def _semantic(
        self, run: Run, artifact: ArtifactT, collection: str | None = None
    ) -> ArtifactT:
        """Keep ``artifact`` on the run, then deliver it to the plugins.

        With ``collection``, the artifact is also an `Execution` record of that
        field, added together with the artifact so the two never disagree.
        """
        self._require_run(run)
        with run._admitted():
            artifact = self._redactor.model(artifact)
            if _scope(artifact.context) != _scope(run._execution.context):
                raise ValueError("artifact context contains an unsafe identifier")
            if not self.plugins.plugins and self.config.failure_mode is FailureMode.STRICT:
                raise XAIInstrumentationError(
                    "strict mode requires a plugin for semantic artifacts"
                )
            run._add_artifact(artifact, collection)
            if isinstance(artifact, Decision):
                with self._run_lock:
                    self._decision_runs[artifact.id] = run
            if self.plugins.plugins:
                await self._run_operation(lambda: self.plugins.record(artifact))
            if collection is not None:
                await self._persist_if_finished(run)
            return artifact

    def _admit_plugin_operation(self) -> None:
        with self._lifecycle_lock:
            if self._closed and not operation_is_active(self):
                raise RuntimeError("runtime is closed")

    def _prepare_plugin_artifact(self, artifact: SemanticArtifact) -> SemanticArtifact:
        self._admit_plugin_operation()
        sanitized = self._redactor.model(artifact)
        with self._run_lock:
            if _scope(sanitized.context) not in self._run_scopes.values():
                raise ValueError("artifact context is not owned by this runtime")
        return sanitized

    async def _persist_if_finished(self, run: Run) -> None:
        # Records added after `finish_run` (e.g. an approval made outside the graph)
        # must not leave the stored Execution behind the in-memory one.
        execution = run.execution
        if execution.ended_at is not None:
            await self._write(execution)

    async def _call_optional(
        self, capability: type[Any], method: str, *, lifecycle: bool = False
    ) -> None:
        provider = self.registry.get(capability)
        if provider is not None:
            await self._run_operation(lambda: getattr(provider, method)(), lifecycle=lifecycle)

    async def _run_operation(
        self, operation: Callable[[], Awaitable[T]], *, lifecycle: bool = False
    ) -> T | None:
        if not lifecycle:
            with self._lifecycle_lock:
                if self._closed:
                    raise RuntimeError("runtime is closed")
                self._active_operations += 1
        deadline = asyncio.get_running_loop().time() + self.config.operation_timeout_seconds
        acquired = False
        try:
            with operation_scope(self):
                async with asyncio.timeout_at(deadline):
                    await self._slots.acquire()
                    acquired = True
                    return await operation()
        except Exception as error:
            if isinstance(error, TimeoutError) and not acquired:
                error = TimeoutError("timed out waiting for an instrumentation slot")
            self._handle_failure(error)
            return None
        finally:
            if acquired:
                self._slots.release()
            if not lifecycle:
                with self._lifecycle_lock:
                    self._active_operations -= 1
                    if self._active_operations == 0 and self._drained is not None:
                        self._drained.set_result(None)

    def _note_failure(self, error: Exception) -> None:
        """Keep a failure that cannot be raised because another error is propagating.

        A failure the failure mode already recorded, directly or as the cause of
        the error it raised, is not recorded twice.
        """
        if not any(item is error or item is error.__cause__ for item in self._errors):
            self._errors.append(error)
        # Exception text and tracebacks can carry credentials; log only the type.
        logger.error("Failed to record the outcome of a failed run: %s", type(error).__name__)

    def _handle_failure(self, error: Exception) -> None:
        self._errors.append(error)
        sanitized = self._redactor.value(error)
        message = sanitized if isinstance(sanitized, str) else "[details withheld]"
        if self.config.failure_mode is FailureMode.FAIL_OPEN:
            logger.warning(
                "agxai instrumentation operation failed; continuing (fail-open): %s: %s",
                type(error).__name__,
                message,
            )
            return
        raise XAIInstrumentationError(
            f"instrumentation operation failed: {type(error).__name__}: {message}"
        ) from error

    def _resolve_run(self, run: Run | None = None) -> Run | None:
        self._ensure_open()
        target = run or self.current_run
        if target is not None:
            with self._run_lock:
                scope = self._run_scopes.get(target)
            if scope is None:
                raise ValueError("run is not owned by this runtime")
        return target

    def _require_run(self, run: Run | None = None) -> Run:
        target = self._resolve_run(run)
        if target is None:
            raise RuntimeError(
                "no active run: call this inside an instrumented call or activate_run"
            )
        return target

    def _ensure_open(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
