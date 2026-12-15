import asyncio
import logging
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from agxai import (
    AttributionEngine,
    AttributionResult,
    CaptureMode,
    CapturePolicy,
    DecisionFactorInput,
    Evidence,
    Execution,
    ExecutionStatus,
    Explanation,
    ExplanationEngine,
    FailureMode,
    FinishRunRequest,
    IdentityMetadataMode,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    MemoryOperation,
    NodeExecution,
    ObservabilityProvider,
    PolicyAction,
    PolicyDecision,
    PolicyProvider,
    ProvenanceStore,
    RecordLookup,
    RetrievedDocumentInput,
    Run,
    RunInterrupt,
    SourceReferenceInput,
    StartRunRequest,
    StateCaptureRequest,
    StructuredExplanationEngine,
    ToolStatus,
    XAIConfig,
    XAIInstrumentationError,
    XAIRuntime,
)
from agxai.core import (
    AttributionContribution,
    ExecutionCompletedEvent,
    ExecutionContext,
    ExecutionFailedEvent,
    ExecutionStartedEvent,
    InterruptEvent,
    NodeExecutionEvent,
    StateTransitionEvent,
    ToolExecutionEvent,
)
from agxai.core.inputs import (
    DecisionInput,
    EvidenceInput,
    ExplanationRequest,
    HumanInteractionInput,
    MemoryInput,
    NodeExecutionInput,
    ProvenanceInput,
    RetrievalInput,
    StateDeltaInput,
    ToolExecutionInput,
)
from agxai.observability import NoOpObservability
from agxai.policy import REDACTED, Redactor
from agxai.runtime import runtime as runtime_module
from agxai.storage import InMemoryProvenanceStore
from tests.helpers import (
    FailingStore,
    RecordingObservability,
    RecordingPlugin,
    evolve,
    execution,
    executions,
    explanation_context,
    stored,
)


def make_runtime(**config) -> XAIRuntime:
    return XAIRuntime(XAIConfig(**config, application_id="app", tenant_id="tenant"))


def runtime_with(*plugins: Any, config: XAIConfig | None = None) -> XAIRuntime:
    runtime = XAIRuntime(config or XAIConfig(application_id="app", tenant_id="tenant"))
    for plugin in plugins:
        runtime.plugins.add(plugin)
    return runtime


def policy(ctx: ExecutionContext, **fields: Any) -> PolicyDecision:
    return PolicyDecision(
        context=ctx, policy_id="review", action=PolicyAction.EXPOSE, allowed=True, **fields
    )


def test_every_capability_has_a_working_default_that_registration_replaces() -> None:
    runtime = XAIRuntime()
    store = runtime.register(InMemoryProvenanceStore())

    assert runtime.registry.require(ProvenanceStore) is store
    assert isinstance(runtime.registry.require(ObservabilityProvider), NoOpObservability)
    assert set(runtime.registry.capabilities()) == {
        ProvenanceStore,
        ObservabilityProvider,
        AttributionEngine,
        ExplanationEngine,
        PolicyProvider,
        CapturePolicy,
    }


def test_context_from_config_applies_overrides_and_sanitizes_metadata() -> None:
    runtime = make_runtime(identity_metadata=IdentityMetadataMode.TRUSTED)
    run_id = "4f8f6f1e-7a7b-4f2c-9f8a-0d6c2f1d9b11"

    ctx = runtime.context_from_config(
        {
            "metadata": {
                "xai_application_id": "other-app",
                "xai_tenant_id": "tenant-b",
                "xai_graph_id": "g2",
                "xai_run_id": run_id,
                "trace_id": "trace-1",
                "api_key": "secret",
                "team": "risk",
            },
            "configurable": {"thread_id": 7, "checkpoint_id": "cp-1"},
        }
    )

    assert (ctx.application_id, ctx.tenant_id, ctx.graph_id) == ("other-app", "tenant-b", "g2")
    assert str(ctx.run_id) == run_id
    assert (ctx.thread_id, ctx.trace_id, ctx.checkpoint_id) == ("7", "trace-1", "cp-1")
    assert ctx.metadata == {"trace_id": "trace-1", "api_key": REDACTED, "team": "risk"}
    with pytest.raises(ValueError, match="xai_run_id"):
        runtime.context_from_config({"metadata": {"xai_run_id": "not-a-uuid"}})


CALLER_IDENTITY = {"xai_application_id": "other-app", "xai_tenant_id": "tenant-b"}


@pytest.mark.parametrize("key", sorted(CALLER_IDENTITY))
def test_caller_metadata_cannot_choose_another_namespace_by_default(key: str) -> None:
    runtime = make_runtime()
    assert runtime.config.identity_metadata is IdentityMetadataMode.REJECT

    with pytest.raises(ValueError, match=f"{key}.*authenticated server-side context"):
        runtime.context_from_config({"metadata": {key: CALLER_IDENTITY[key]}})


def test_metadata_naming_the_configured_namespace_and_a_graph_or_run_is_accepted() -> None:
    runtime = make_runtime()
    run_id = uuid4()

    ctx = runtime.context_from_config(
        {
            "metadata": {
                "xai_application_id": "app",
                "xai_tenant_id": "tenant",
                "xai_graph_id": "g2",
                "xai_run_id": str(run_id),
            }
        }
    )

    assert (ctx.application_id, ctx.tenant_id, ctx.graph_id, ctx.run_id) == (
        "app",
        "tenant",
        "g2",
        run_id,
    )


def test_ignored_caller_identity_keeps_the_configured_namespace() -> None:
    runtime = make_runtime(identity_metadata=IdentityMetadataMode.IGNORE)

    ctx = runtime.context_from_config({"metadata": {**CALLER_IDENTITY, "xai_graph_id": "g2"}})

    assert (ctx.application_id, ctx.tenant_id, ctx.graph_id) == ("app", "tenant", "g2")
    assert ctx.metadata == {}


def test_trusted_metadata_sets_the_namespace() -> None:
    runtime = make_runtime(identity_metadata=IdentityMetadataMode.TRUSTED)

    ctx = runtime.context_from_config({"metadata": {"xai_tenant_id": "tenant-b"}})

    assert (ctx.application_id, ctx.tenant_id) == ("app", "tenant-b")


async def test_run_lifecycle_records_ordered_events_and_final_status() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        await runtime.record_state_delta(
            StateDeltaInput(node_id="node", before={"a": 1}, after={"a": 2})
        )
    await runtime.finish_run(FinishRunRequest(run=run))

    records = await stored(runtime, run_id=run.run_id)

    assert run.execution.status is ExecutionStatus.COMPLETED
    assert [getattr(item, "event_type", "execution") for item in records] == [
        "execution",
        "execution.started",
        "state.transition",
        "execution.completed",
    ]
    assert [item.sequence for item in records[1:]] == [0, 1, 2]


async def test_failed_start_is_not_collected_and_persisted_run_is_terminalized() -> None:
    class FailStartedEventStore(InMemoryProvenanceStore):
        async def write(self, item: Any) -> None:
            if isinstance(item, ExecutionStartedEvent):
                raise OSError("start event unavailable")
            await super().write(item)

    store = FailStartedEventStore()
    runtime = make_runtime(failure_mode=FailureMode.STRICT)
    runtime.register(store)

    with runtime.collect_runs() as runs, pytest.raises(XAIInstrumentationError):
        await runtime.start_run(StartRunRequest())

    records = await stored(runtime, item_type=Execution)
    assert runs == []
    assert len(records) == 1
    assert records[0].status is ExecutionStatus.FAILED
    await runtime.close()


async def test_failed_start_cleanup_write_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    class FailStartupStore(InMemoryProvenanceStore):
        async def write(self, item: Any) -> None:
            if isinstance(item, ExecutionStartedEvent) or (
                isinstance(item, Execution) and item.status is ExecutionStatus.FAILED
            ):
                raise OSError("startup write unavailable")
            await super().write(item)

    runtime = make_runtime(failure_mode=FailureMode.STRICT)
    runtime.register(FailStartupStore())

    with (
        caplog.at_level(logging.WARNING),
        runtime.collect_runs() as runs,
        pytest.raises(XAIInstrumentationError),
    ):
        await runtime.start_run(StartRunRequest())

    assert runs == []
    assert "could not persist failed startup state" in caplog.text
    await runtime.close()


@pytest.mark.parametrize("failure_mode", [FailureMode.STRICT, FailureMode.FAIL_OPEN])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_failed_terminal_write_keeps_run_and_store_running(
    failure_mode: FailureMode, interrupted: bool
) -> None:
    class FailTerminalExecutionStore(InMemoryProvenanceStore):
        fail_terminal = False

        async def write(self, item: Any) -> None:
            if (
                self.fail_terminal
                and isinstance(item, Execution)
                and item.status is not ExecutionStatus.RUNNING
            ):
                raise OSError("terminal write unavailable")
            await super().write(item)

    store = FailTerminalExecutionStore()
    runtime = make_runtime(failure_mode=failure_mode)
    runtime.register(store)
    run = await runtime.start_run(StartRunRequest())
    store.fail_terminal = True

    if failure_mode is FailureMode.STRICT:
        with pytest.raises(XAIInstrumentationError):
            await runtime.finish_run(
                FinishRunRequest(run=run, pending_nodes=["node"] if interrupted else [])
            )
    else:
        await runtime.finish_run(
            FinishRunRequest(run=run, pending_nodes=["node"] if interrupted else [])
        )

    records = await stored(runtime, run_id=run.run_id, item_type=Execution)
    assert run.execution.status is ExecutionStatus.RUNNING
    assert len(records) == 1
    assert records[0].status is ExecutionStatus.RUNNING
    await runtime.close()


@pytest.mark.parametrize(
    ("error", "cancelled", "status", "exception_type", "message"),
    [
        (ValueError("bad input"), False, ExecutionStatus.FAILED, "ValueError", "bad input"),
        (RuntimeError(), False, ExecutionStatus.FAILED, "RuntimeError", "execution failed"),
        (None, True, ExecutionStatus.CANCELLED, "CancelledError", "execution cancelled"),
        (GeneratorExit(), True, ExecutionStatus.CANCELLED, "GeneratorExit", "execution cancelled"),
    ],
)
async def test_failed_and_cancelled_runs_record_an_exception(
    error, cancelled, status, exception_type, message
) -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    await runtime.finish_run(FinishRunRequest(run=run, error=error, cancelled=cancelled))

    assert run.execution.status is status
    assert run.execution.exceptions[0].exception_type == exception_type
    assert run.execution.exceptions[0].message == message
    assert isinstance(
        (await stored(runtime, item_type=ExecutionFailedEvent))[0], ExecutionFailedEvent
    )


async def test_interrupted_runs_record_one_interaction_per_interrupt() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    question = RunInterrupt(id="interrupt-1", value={"question": "approve?", "password": "hunter2"})

    await runtime.finish_run(
        FinishRunRequest(
            run=run, interrupts=[question, RunInterrupt(id="interrupt-2", value="raw")]
        )
    )

    first, second = run.execution.human_interactions
    assert run.execution.status is ExecutionStatus.INTERRUPTED
    assert (first.request_reference, second.request_reference) == ("interrupt-1", "interrupt-2")
    assert first.metadata == {"value": {"question": "approve?", "password": REDACTED}}
    assert second.metadata == {"value": "raw"}
    assert len(await stored(runtime, item_type=InterruptEvent)) == 2


async def test_static_breakpoints_record_the_pending_nodes() -> None:
    runtime = make_runtime()
    paused, failed = (
        await runtime.start_run(StartRunRequest()),
        await runtime.start_run(StartRunRequest()),
    )

    await runtime.finish_run(FinishRunRequest(run=paused, pending_nodes=["tools"]))
    await runtime.finish_run(
        FinishRunRequest(run=failed, error=ValueError("bad"), pending_nodes=["tools"])
    )

    (interaction,) = paused.execution.human_interactions
    assert paused.execution.status is ExecutionStatus.INTERRUPTED
    assert interaction.request_reference is None
    assert interaction.metadata == {"pending_nodes": ("tools",)}
    assert failed.execution.status is ExecutionStatus.FAILED
    assert failed.execution.human_interactions == ()


class FlakyObservability(ObservabilityProvider):
    """Fails each matching event type the first ``failures`` times it is emitted."""

    def __init__(self, *event_types: type, failures: int = 1) -> None:
        self.event_types = event_types
        self.failures = failures
        self.attempts: list[Any] = []
        self.delivered: list[Any] = []

    async def emit(self, event: Any) -> None:
        self.attempts.append(event)
        if isinstance(event, self.event_types) and self.failures:
            self.failures -= 1
            raise OSError("collector unavailable")
        self.delivered.append(event)


class FlakyTerminalStore(InMemoryProvenanceStore):
    """Fails the first ``failures`` writes of a terminal `Execution`."""

    def __init__(self, failures: int = 1) -> None:
        super().__init__()
        self.failures = failures

    async def write(self, item: Any) -> None:
        if (
            self.failures
            and isinstance(item, Execution)
            and item.status is not ExecutionStatus.RUNNING
        ):
            self.failures -= 1
            raise OSError("terminal write unavailable")
        await super().write(item)


def strict_runtime(*providers: Any) -> XAIRuntime:
    runtime = make_runtime(failure_mode=FailureMode.STRICT)
    for provider in providers:
        runtime.register(provider)
    return runtime


async def test_retrying_an_interrupted_run_never_duplicates_interactions_or_events() -> None:
    observer = FlakyObservability(InterruptEvent)
    runtime = strict_runtime(observer)
    run = await runtime.start_run(StartRunRequest())
    request = FinishRunRequest(
        run=run, interrupts=[RunInterrupt(id="a", value=1), RunInterrupt(id="b", value=2)]
    )

    with pytest.raises(XAIInstrumentationError):
        await runtime.finish_run(request)
    assert run.execution.status is ExecutionStatus.RUNNING
    await runtime.finish_run(request)
    await runtime.finish_run(request)

    interrupts = [event for event in observer.delivered if isinstance(event, InterruptEvent)]
    assert run.execution.status is ExecutionStatus.INTERRUPTED
    assert [i.request_reference for i in run.execution.human_interactions] == ["a", "b"]
    assert [event.interaction.request_reference for event in interrupts] == ["a", "b"]
    # The failed delivery is retried with the same event, not a new one.
    assert observer.attempts[1].id == interrupts[0].id
    assert len(await stored(runtime, item_type=InterruptEvent)) == 2
    (final,) = await stored(runtime, item_type=Execution)
    assert final.status is ExecutionStatus.INTERRUPTED
    assert len(final.human_interactions) == 2


async def test_retrying_a_static_breakpoint_after_a_failed_write_records_it_once() -> None:
    runtime = strict_runtime(FlakyTerminalStore())
    run = await runtime.start_run(StartRunRequest())
    request = FinishRunRequest(run=run, pending_nodes=["tools"])

    with pytest.raises(XAIInstrumentationError):
        await runtime.finish_run(request)
    assert run.execution.status is ExecutionStatus.RUNNING
    await runtime.finish_run(request)

    (interaction,) = run.execution.human_interactions
    assert interaction.metadata == {"pending_nodes": ("tools",)}
    assert run.execution.status is ExecutionStatus.INTERRUPTED
    assert len(await stored(runtime, item_type=InterruptEvent)) == 1
    (final,) = await stored(runtime, item_type=Execution)
    assert final.status is ExecutionStatus.INTERRUPTED


@pytest.mark.parametrize("error", [None, ValueError("bad")])
async def test_a_failed_terminal_event_is_redelivered_once_without_changing_the_outcome(
    error: Exception | None,
) -> None:
    observer = FlakyObservability(ExecutionCompletedEvent, ExecutionFailedEvent)
    runtime = strict_runtime(observer)
    run = await runtime.start_run(StartRunRequest())
    request = FinishRunRequest(run=run, error=error)
    status = ExecutionStatus.FAILED if error else ExecutionStatus.COMPLETED

    with pytest.raises(XAIInstrumentationError):
        await runtime.finish_run(request)
    # The execution was stored before delivery failed, so the outcome is already final.
    assert run.execution.status is status
    await runtime.finish_run(request)
    await runtime.finish_run(request)

    terminal = [event for event in observer.delivered if event.event_type != "execution.started"]
    assert len(terminal) == 1
    assert terminal[0].id == observer.attempts[1].id
    assert len(run.execution.exceptions) == (1 if error else 0)
    records = await stored(runtime, run_id=run.run_id)
    events = [getattr(item, "event_type", None) for item in records]
    assert events == [None, "execution.started", terminal[0].event_type]


async def test_a_failed_terminal_write_can_be_retried_in_fail_open_mode() -> None:
    store = FlakyTerminalStore()
    runtime = make_runtime(failure_mode=FailureMode.FAIL_OPEN)
    runtime.register(store)
    run = await runtime.start_run(StartRunRequest())

    await runtime.finish_run(FinishRunRequest(run=run))
    assert run.execution.status is ExecutionStatus.RUNNING
    assert len(runtime.errors) == 1
    await runtime.finish_run(FinishRunRequest(run=run))

    assert run.execution.status is ExecutionStatus.COMPLETED
    (final,) = await stored(runtime, item_type=Execution)
    assert final.status is ExecutionStatus.COMPLETED
    assert len(await stored(runtime, item_type=ExecutionCompletedEvent)) == 1


async def test_concurrent_finish_calls_finish_the_run_once() -> None:
    observer = RecordingObservability(delay=0.01)
    runtime = make_runtime()
    runtime.register(observer)
    run = await runtime.start_run(StartRunRequest())
    request = FinishRunRequest(run=run, interrupts=[RunInterrupt(id="a")])

    await asyncio.gather(*(runtime.finish_run(request) for _ in range(5)))

    assert [event.event_type for event in observer.events] == ["execution.started", "interrupt"]
    assert len(run.execution.human_interactions) == 1


async def test_finishing_with_a_different_outcome_is_rejected() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    await runtime.finish_run(FinishRunRequest(run=run))

    with pytest.raises(ValueError, match="already finishing as completed"):
        await runtime.finish_run(FinishRunRequest(run=run, error=ValueError("late")))
    assert run.execution.status is ExecutionStatus.COMPLETED


async def test_cancelled_finalization_can_be_resumed_without_duplicates() -> None:
    class BlockingObservability(RecordingObservability):
        def __init__(self) -> None:
            super().__init__()
            self.block = True
            self.entered = asyncio.Event()

        async def emit(self, event: Any) -> None:
            if self.block and event.event_type == "execution.completed":
                self.entered.set()
                await asyncio.Event().wait()
            await super().emit(event)

    observer = BlockingObservability()
    runtime = make_runtime()
    runtime.register(observer)
    run = await runtime.start_run(StartRunRequest())
    request = FinishRunRequest(run=run)

    task = asyncio.ensure_future(runtime.finish_run(request))
    await observer.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    observer.block = False
    await runtime.finish_run(request)

    assert run.execution.status is ExecutionStatus.COMPLETED
    assert [event.event_type for event in observer.events] == [
        "execution.started",
        "execution.completed",
    ]
    assert len(await stored(runtime, item_type=ExecutionCompletedEvent)) == 1


async def test_start_run_rejects_a_context_that_redaction_would_change() -> None:
    runtime = make_runtime(
        redaction_patterns=(r"CUST-\d+",), identity_metadata=IdentityMetadataMode.TRUSTED
    )
    unsafe = runtime.context_from_config({"metadata": {"xai_tenant_id": "CUST-4242"}})

    with pytest.raises(ValueError, match="unsafe identifier"):
        await runtime.start_run(StartRunRequest(context=unsafe))
    assert await stored(runtime) == []


async def test_interrupts_dropped_by_the_capture_policy_leave_no_interaction() -> None:
    class DropInterrupts(CapturePolicy):
        async def evaluate(self, event: Any) -> PolicyDecision:
            return policy(event.context, allowed=not isinstance(event, InterruptEvent))

    runtime = make_runtime()
    runtime.register(DropInterrupts())
    run = await runtime.start_run(StartRunRequest())

    await runtime.finish_run(FinishRunRequest(run=run, interrupts=[RunInterrupt(id="a")]))

    assert run.execution.status is ExecutionStatus.INTERRUPTED
    assert run.execution.human_interactions == ()
    assert await stored(runtime, item_type=InterruptEvent) == []


async def test_records_added_while_the_final_execution_is_stored_are_persisted() -> None:
    class SlowTerminalStore(InMemoryProvenanceStore):
        def __init__(self) -> None:
            super().__init__()
            self.writing = asyncio.Event()
            self.release = asyncio.Event()

        async def write(self, item: Any) -> None:
            terminal = isinstance(item, Execution) and item.status is ExecutionStatus.COMPLETED
            if terminal and not self.writing.is_set():
                self.writing.set()
                await self.release.wait()
            await super().write(item)

    store = SlowTerminalStore()
    runtime = make_runtime()
    runtime.register(store)
    run = await runtime.start_run(StartRunRequest())

    finishing = asyncio.ensure_future(runtime.finish_run(FinishRunRequest(run=run)))
    await store.writing.wait()
    with runtime.activate_run(run):
        await runtime.record_human_interaction(
            HumanInteractionInput(interaction_type="approval", actor_reference="reviewer")
        )
    store.release.set()
    await finishing

    (final,) = await stored(runtime, item_type=Execution)
    assert final.status is ExecutionStatus.COMPLETED
    assert [i.actor_reference for i in final.human_interactions] == ["reviewer"]


async def test_continuation_links_the_resumed_run_but_never_itself() -> None:
    runtime = make_runtime()
    first = await runtime.start_run(StartRunRequest())
    own_id = str(first.run_id)

    resumed = await runtime.start_run(StartRunRequest(continuation_of=first.run_id))
    own = uuid4()
    rerun = await runtime.start_run(
        StartRunRequest(
            context=runtime.context_from_config({"metadata": {"xai_run_id": str(own)}}),
            continuation_of=own,
        )
    )

    assert resumed.execution.continuation_of == first.run_id
    assert rerun.run_id == own
    assert rerun.execution.continuation_of is None
    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(
            StartRunRequest(
                context=runtime.context_from_config({"metadata": {"xai_run_id": own_id}}),
                continuation_of=first.run_id,
            )
        )


async def test_records_made_after_a_run_finishes_keep_the_stored_execution_current() -> None:
    class CountingStore(InMemoryProvenanceStore):
        execution_writes = 0

        async def write(self, item) -> None:
            self.execution_writes += isinstance(item, Execution)
            await super().write(item)

    store = CountingStore()
    runtime = make_runtime()
    runtime.register(store)
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        await runtime.record_tool(ToolExecutionInput(tool_name="search"))
    await runtime.finish_run(
        FinishRunRequest(run=run, interrupts=[RunInterrupt(id="i-1", value="approve?")])
    )

    assert store.execution_writes == 2
    with runtime.activate_run(run):
        approval = await runtime.record_human_interaction(
            HumanInteractionInput(interaction_type="approval", actor_reference="lead")
        )

    assert store.execution_writes == 3
    (saved,) = await executions(runtime)
    assert saved.status is ExecutionStatus.INTERRUPTED
    assert saved.human_interactions[-1] == approval


@pytest.mark.parametrize(
    ("mode", "fields", "expected"),
    [
        (CaptureMode.DELTA, (), [("changed", 1, 2), ("removed", 3, None), ("added", None, "new")]),
        (
            CaptureMode.FULL,
            (),
            [
                ("changed", 1, 2),
                ("same", "x", "x"),
                ("removed", 3, None),
                ("password", REDACTED, REDACTED),
                ("added", None, "new"),
            ],
        ),
        (CaptureMode.SELECTIVE, ("changed", "same"), [("changed", 1, 2)]),
    ],
)
async def test_capture_modes_select_changes(mode, fields, expected) -> None:
    runtime = make_runtime(capture_state=mode, capture_fields=frozenset(fields))
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(
                node_id="node",
                before={"changed": 1, "same": "x", "removed": 3, "password": "a"},
                after={"changed": 2, "same": "x", "password": "b", "added": "new"},
                metadata={"step": 1},
            )
        )

    assert transition is not None
    assert [(c.path, c.before, c.after) for c in transition.changes] == expected
    assert transition.capture_mode is mode
    assert transition.metadata == {"step": 1}


async def test_no_transition_is_recorded_when_nothing_is_selected() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        assert (
            await runtime.record_state_delta(
                StateDeltaInput(node_id="node", before={"a": 1}, after={"a": 1})
            )
            is None
        )
        assert (
            await runtime.record_state_delta(
                StateDeltaInput(node_id="node", before=None, after=None)
            )
            is None
        )
    assert (
        await make_runtime(capture_state="none").record_state_delta(
            StateDeltaInput(node_id="n", before={}, after={"a": 1})
        )
        is None
    )
    assert (
        await runtime.record_state_delta(StateDeltaInput(node_id="node", before={}, after={"a": 1}))
        is None
    )
    assert run.execution.state_transitions == ()


async def test_unequal_raw_values_with_equal_captures_are_not_changes() -> None:
    class Opaque:
        def __eq__(self, other: object) -> bool:
            raise TypeError("cannot compare")

        __hash__ = object.__hash__

        def __repr__(self) -> str:
            return "Opaque()"

    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        nan_change = await runtime.record_state_delta(
            StateDeltaInput(
                node_id="node", before={"value": float("nan")}, after={"value": float("nan")}
            )
        )
        opaque_change = await runtime.record_state_delta(
            StateDeltaInput(node_id="node", before={"value": Opaque()}, after={"value": Opaque()})
        )

    assert nan_change is None
    assert opaque_change is None


async def test_custom_capture_uses_the_callable_and_honors_failure_modes() -> None:
    with pytest.raises(ValueError, match="custom_state_capture"):
        XAIRuntime(config=XAIConfig(capture_state=CaptureMode.CUSTOM))

    runtime = XAIRuntime(
        XAIConfig(
            capture_state=CaptureMode.CUSTOM,
            custom_state_capture=lambda request: {"score": request.after["score"]},
        )
    )
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(
                node_id="n", before={"score": 1, "ssn": "x"}, after={"score": 2, "ssn": "y"}
            )
        )
    assert transition is not None
    assert [(c.path, c.before, c.after) for c in transition.changes] == [("score", 1, 2)]

    def broken(request: StateCaptureRequest) -> Mapping[str, Any]:
        raise KeyError("missing")

    open_runtime = XAIRuntime(
        XAIConfig(capture_state=CaptureMode.CUSTOM, custom_state_capture=broken)
    )
    open_run = await open_runtime.start_run(StartRunRequest())
    with open_runtime.activate_run(open_run):
        assert (
            await open_runtime.record_state_delta(StateDeltaInput(node_id="n", before={}, after={}))
            is None
        )
    assert isinstance(open_runtime.errors[-1], KeyError)

    closed_runtime = XAIRuntime(
        XAIConfig(
            capture_state=CaptureMode.CUSTOM,
            failure_mode=FailureMode.FAIL_CLOSED,
            custom_state_capture=broken,
        )
    )
    closed_run = await closed_runtime.start_run(StartRunRequest())
    with (
        pytest.raises(XAIInstrumentationError, match="KeyError"),
        closed_runtime.activate_run(closed_run),
    ):
        await closed_runtime.record_state_delta(StateDeltaInput(node_id="n", before={}, after={}))

    with pytest.raises(ValidationError, match="custom_state_capture"):
        XAIConfig(capture_state=CaptureMode.CUSTOM)


async def test_recording_apis_build_canonical_artifacts() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    started = datetime.now(UTC)

    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(
                evidence_type="tool_result",
                summary="score",
                content_reference="fraud://1",
                source=SourceReferenceInput(source_id="fraud", source_type="service"),
                confidence=0.9,
                quality=0.8,
                metadata={"token": "t"},
            )
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="HUMAN_REVIEW",
                decision_type="routing",
                candidate_actions=["AUTO", "HUMAN_REVIEW"],
                evidence_ids=[evidence.id],
                provenance_ids=[evidence.id],
                factors=[DecisionFactorInput(name="risk", value=0.9)],
                policy_references=["policy-7"],
                confidence=0.8,
                uncertainty=0.1,
            )
        )
        tool = await runtime.record_tool(
            ToolExecutionInput(tool_name="search", status=ToolStatus.TIMED_OUT, latency_ms=3)
        )
        retrieval = await runtime.record_retrieval(
            RetrievalInput(
                retriever_id="docs",
                documents=[RetrievedDocumentInput(document_id="d1")],
                reranker="bm25",
            )
        )
        memory = await runtime.record_memory(
            MemoryInput(memory_id="m1", operation=MemoryOperation.READ, namespace="users")
        )
        link = await runtime.record_provenance(
            ProvenanceInput(source_id="raw", target_id=evidence.id, relation="DERIVED_FROM")
        )
        node = await runtime.record_node(
            NodeExecutionInput(
                node_id="node", status=ExecutionStatus.COMPLETED, started_at=started, attempt=2
            )
        )
        interaction = await runtime.record_human_interaction(
            HumanInteractionInput(interaction_type="approval", actor_reference="reviewer-1")
        )

    assert evidence.quality == 0.8
    assert evidence.metadata == {"token": REDACTED}
    assert decision.policy_references == ("policy-7",)
    assert decision.uncertainty == 0.1
    assert run.evidence == (evidence,)
    assert run.decisions == (decision,)
    assert plugin.artifacts == [evidence, decision, memory]
    assert run.execution.tools == (tool,)
    assert run.execution.retrievals == (retrieval,)
    assert run.execution.memory == (memory,)
    assert run.execution.nodes == (node,)
    assert node.ended_at is not None
    assert node.attempt == 2
    assert run.execution.human_interactions == (interaction,)
    store = runtime.registry.require(ProvenanceStore)
    assert await store.get(RecordLookup(entity_id=str(link.id), context=link.context)) == link
    assert len(await stored(runtime, item_type=NodeExecutionEvent)) == 1


async def test_nested_values_supplied_by_the_caller_are_redacted() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(
                evidence_type="tool_result",
                source=SourceReferenceInput(
                    source_id="crm", source_type="api", metadata={"authorization": "Bearer x"}
                ),
            )
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="ESCALATE",
                factors=[
                    DecisionFactorInput(name="api_key", value="sk-live"),
                    DecisionFactorInput(
                        name="limits", value={"token": "t", "max": 3}, metadata={"dsn": "pg"}
                    ),
                ],
            )
        )
        retrieval = await runtime.record_retrieval(
            RetrievalInput(
                retriever_id="kb",
                documents=[
                    RetrievedDocumentInput(document_id="d1", metadata={"cookie": "c", "lang": "en"})
                ],
            )
        )

    assert evidence.source is not None
    assert evidence.source.metadata == {"authorization": REDACTED}
    secret, limits = decision.factors
    assert secret.value == REDACTED
    assert limits.value == {"token": REDACTED, "max": 3}
    assert limits.metadata == {"dsn": REDACTED}
    assert retrieval.documents[0].metadata == {"cookie": REDACTED, "lang": "en"}


async def test_cloud_credential_keys_never_reach_any_sink() -> None:
    plugin = RecordingPlugin()
    observability = RecordingObservability()
    runtime = runtime_with(plugin)
    runtime.register(observability)
    secrets = {
        "factor": "SINK-FACTOR-0301",
        "factor_meta": "SINK-FACTORMETA-0302",
        "decision_meta": "SINK-DECMETA-0303",
        "evidence_meta": "SINK-EVMETA-0304",
        "source_meta": "SINK-SRCMETA-0305",
        "document_meta": "SINK-DOCMETA-0306",
        "before": "SINK-BEFORE-0307",
        "after": "SINK-AFTER-0308",
        "resume": "SINK-RESUME-0309",
        "interrupt": "SINK-INTERRUPT-0310",
        "context_meta": "SINK-CTXMETA-0311",
        "text": "SINK-TEXT-0312",
        "memory_meta": "SINK-MEMMETA-0313",
    }
    caller_metadata = {"nested": {"AWS_SECRET_ACCESS_KEY": secrets["decision_meta"]}}
    run = await runtime.start_run(
        StartRunRequest(
            context=runtime.context_from_config(
                {"metadata": {"GITHUB_PAT": secrets["context_meta"]}}
            )
        )
    )

    with runtime.activate_run(run):
        await runtime.record_evidence(
            EvidenceInput(
                evidence_type="tool_result",
                summary=f"export AWS_SECRET_ACCESS_KEY={secrets['text']}",
                metadata={"items": [{"GITHUB_PAT": secrets["evidence_meta"]}]},
                source=SourceReferenceInput(
                    source_id="s3",
                    source_type="api",
                    metadata={"aws-secret-access-key": secrets["source_meta"]},
                ),
            )
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="ESCALATE",
                metadata=caller_metadata,
                factors=[
                    DecisionFactorInput(name="AWS_SECRET_ACCESS_KEY", value=secrets["factor"]),
                    DecisionFactorInput(
                        name="risk",
                        value=0.4,
                        metadata={"GitHub-PAT": secrets["factor_meta"]},
                    ),
                ],
            )
        )
        await runtime.record_retrieval(
            RetrievalInput(
                retriever_id="kb",
                documents=[
                    RetrievedDocumentInput(
                        document_id="d1",
                        metadata={"nested": {"GITHUB_PAT": secrets["document_meta"]}},
                    )
                ],
            )
        )
        await runtime.record_memory(
            MemoryInput(
                memory_id="m",
                operation=MemoryOperation.READ,
                metadata={"AWS_SECRET_ACCESS_KEY": secrets["memory_meta"]},
            )
        )
        await runtime.record_state_delta(
            StateDeltaInput(
                node_id="n",
                before={"config": {"AWS_SECRET_ACCESS_KEY": secrets["before"]}},
                after={"config": {"AWS_SECRET_ACCESS_KEY": secrets["after"]}},
            )
        )
        await runtime.record_human_interaction(
            HumanInteractionInput(
                interaction_type="resume",
                metadata={"answer": {"github_pat": secrets["resume"]}},
            )
        )
    await runtime.finish_run(
        FinishRunRequest(
            run=run,
            interrupts=(
                RunInterrupt(id="i1", value={"AWS_SECRET_ACCESS_KEY": secrets["interrupt"]}),
            ),
        )
    )

    captured = [
        run.execution.model_dump_json(),
        *(item.model_dump_json() for item in run.artifacts),
        *(item.model_dump_json() for item in plugin.artifacts),
        *(item.model_dump_json() for item in observability.events),
        *(item.model_dump_json() for item in await stored(runtime)),
    ]
    assert plugin.artifacts
    assert observability.events
    for name, secret in secrets.items():
        assert all(secret not in dump for dump in captured), name
    assert decision.factors[0].value == REDACTED
    assert caller_metadata["nested"]["AWS_SECRET_ACCESS_KEY"] == secrets["decision_meta"]


async def test_recording_requires_a_run() -> None:
    runtime = make_runtime()

    with pytest.raises(RuntimeError, match="no active run"):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule"))
    with pytest.raises(RuntimeError, match="no active run"):
        await runtime.record_node(
            NodeExecutionInput(
                node_id="n", status=ExecutionStatus.COMPLETED, started_at=datetime.now(UTC)
            )
        )


async def test_record_artifact_validates_the_run() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    own = policy(run.execution.context)
    foreign = policy(execution().context)

    captured = await runtime.record_artifact(own)
    assert captured == own
    assert captured is not own
    assert run.artifacts == (captured,)
    with pytest.raises(ValueError, match="does not belong to a live run"):
        await runtime.record_artifact(foreign)


async def test_record_artifact_rejects_records_that_have_their_own_recorders() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        genuine = await runtime.record_evidence(EvidenceInput(evidence_type="rule"))
        decision = await runtime.record_decision(DecisionInput(selected_action="review"))
        memory = await runtime.record_memory(
            MemoryInput(memory_id="m", operation=MemoryOperation.READ)
        )
    recorded = run.artifacts

    # Caller-built copies would bypass the runtime-owned ID, timestamp, and context.
    for forged in (
        genuine.model_copy(update={"summary": "forged"}),
        decision.model_copy(update={"selected_action": "approve"}),
        memory.model_copy(update={"memory_id": "forged"}),
    ):
        with pytest.raises(TypeError, match="record_\\* methods"):
            await runtime.record_artifact(forged)  # pyrefly: ignore[bad-argument-type]

    assert run.artifacts == recorded
    assert [item.summary for item in run.evidence if item.id == genuine.id] == [None]
    assert plugin.artifacts == list(recorded)


async def test_external_artifacts_are_copied_sanitized_and_scoped_to_the_full_run() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    original = AttributionResult(
        context=run.execution.context,
        subject_id="decision",
        method="custom",
        contributions=[
            AttributionContribution(
                factor_id="score",
                factor_type="factor",
                score=1,
                metadata={"api_key": "FACTOR_SECRET_123"},
            )
        ],
        metadata={"nested": [{"password": "NESTED_SECRET_123"}]},
    )

    captured = await runtime.record_artifact(original)

    assert captured is not original
    assert "FACTOR_SECRET_123" not in captured.model_dump_json()
    assert "NESTED_SECRET_123" not in captured.model_dump_json()
    assert original.contributions[0].metadata["api_key"] == "FACTOR_SECRET_123"
    assert plugin.artifacts == [captured]

    for field in ("application_id", "tenant_id"):
        foreign = original.model_copy(
            update={"context": original.context.model_copy(update={field: "another"})}
        )
        with pytest.raises(ValueError, match="does not belong to a live run"):
            await runtime.record_artifact(foreign)


async def test_runtime_plugin_dispatch_enforces_ownership_and_configured_redaction() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin, config=XAIConfig(redaction_patterns=(r"CUST-\d+",)))
    run = await runtime.start_run(StartRunRequest())
    original = Evidence(
        evidence_type="rule", context=run.execution.context, summary="Account CUST-98321"
    )
    foreign = original.model_copy(
        update={"context": original.context.model_copy(update={"tenant_id": "another"})}
    )

    with pytest.raises(ValueError, match="owned"):
        await runtime.plugins.record(foreign)
    await runtime.plugins.record(original)

    assert len(plugin.artifacts) == 1
    assert "CUST-98321" not in plugin.artifacts[0].model_dump_json()
    assert original.summary == "Account CUST-98321"


async def test_runtime_plugin_dispatch_rejects_work_once_shutdown_begins() -> None:
    class BlockingFlushPlugin(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def flush(self) -> None:
            self.started.set()
            await self.release.wait()
            await super().flush()

    plugin = BlockingFlushPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    closing = asyncio.create_task(runtime.close())
    await plugin.started.wait()
    try:
        with pytest.raises(RuntimeError, match="closed"):
            await runtime.plugins.record(
                Evidence(evidence_type="rule", context=run.execution.context)
            )
        with pytest.raises(RuntimeError, match="closed"):
            await runtime.plugins.flush()
    finally:
        plugin.release.set()
        await closing
    assert plugin.artifacts == []


async def test_spawned_plugin_task_cannot_reuse_an_expired_runtime_operation() -> None:
    class SpawningPlugin(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.dispatch: asyncio.Task[None] | None = None
            self.go = asyncio.Event()
            self.flushing = asyncio.Event()
            self.finish_flush = asyncio.Event()

        async def record(self, artifact) -> None:
            if self.dispatch is None:

                async def later() -> None:
                    await self.go.wait()
                    await runtime.plugins.record(artifact)

                self.dispatch = asyncio.create_task(later())
            await super().record(artifact)

        async def flush(self) -> None:
            self.flushing.set()
            await self.finish_flush.wait()
            await super().flush()

    plugin = SpawningPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    await runtime.record_artifact(policy(run.execution.context))
    assert plugin.dispatch is not None
    closing = asyncio.create_task(runtime.close())
    await plugin.flushing.wait()
    plugin.go.set()
    try:
        with pytest.raises(RuntimeError, match="closed"):
            await plugin.dispatch
    finally:
        plugin.finish_flush.set()
        await closing
    assert len(plugin.artifacts) == 1


async def test_spawned_task_can_close_runtime_after_parent_operation_finishes() -> None:
    class SpawningPlugin(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.close_task: asyncio.Task[None] | None = None
            self.go = asyncio.Event()

        async def record(self, artifact) -> None:
            async def later() -> None:
                await self.go.wait()
                await runtime.close()

            self.close_task = asyncio.create_task(later())
            await super().record(artifact)

    plugin = SpawningPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    await runtime.record_artifact(policy(run.execution.context))
    assert plugin.close_task is not None
    plugin.go.set()
    await plugin.close_task
    assert plugin.log == ["plugin.record", "plugin.flush", "plugin.close"]


async def test_plugin_cannot_close_runtime_during_its_provider_call() -> None:
    class ReentrantPlugin(RecordingPlugin):
        async def record(self, artifact) -> None:
            await runtime.close()

    runtime = runtime_with(ReentrantPlugin(), config=XAIConfig(failure_mode="fail_closed"))
    run = await runtime.start_run(StartRunRequest())

    with pytest.raises(XAIInstrumentationError) as error:
        await asyncio.wait_for(
            runtime.record_artifact(policy(run.execution.context)),
            timeout=1,
        )
    assert isinstance(error.value.__cause__, RuntimeError)
    await runtime.close()


async def test_free_text_capture_and_exception_messages_are_sanitized() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary="Authorization: Bearer CAPTURE_SECRET_123")
        )
    await runtime.finish_run(
        FinishRunRequest(run=run, error=ValueError("password=EXCEPTION_SECRET_123"))
    )

    assert "CAPTURE_SECRET_123" not in evidence.model_dump_json()
    assert "CAPTURE_SECRET_123" not in plugin.artifacts[0].model_dump_json()
    assert "EXCEPTION_SECRET_123" not in run.execution.model_dump_json()


async def test_capture_policy_can_drop_events() -> None:
    class DenyTransitions(CapturePolicy):
        async def evaluate(self, event) -> PolicyDecision:
            return PolicyDecision(
                context=event.context,
                policy_id="deny",
                action=PolicyAction.CAPTURE,
                allowed=not isinstance(event, StateTransitionEvent),
            )

    runtime = make_runtime()
    observer = RecordingObservability()
    runtime.register(DenyTransitions())
    runtime.register(observer)
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        assert (
            await runtime.record_state_delta(
                StateDeltaInput(node_id="n", before={"a": 1}, after={"a": 2})
            )
            is not None
        )
    await runtime.finish_run(FinishRunRequest(run=run))

    assert run.execution.state_transitions == ()
    assert (await executions(runtime))[0].state_transitions == ()
    assert await stored(runtime, item_type=StateTransitionEvent) == []
    assert [event.event_type for event in observer.events] == [
        "execution.started",
        "execution.completed",
    ]


async def test_events_whose_capture_policy_fails_are_not_captured() -> None:
    class BrokenPolicy(CapturePolicy):
        async def evaluate(self, event) -> PolicyDecision:
            raise RuntimeError("policy backend unavailable")

    runtime = make_runtime()
    runtime.register(BrokenPolicy())
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        await runtime.record_tool(ToolExecutionInput(tool_name="search"))

    assert run.execution.tools == ()
    assert await stored(runtime, item_type=ToolExecutionEvent) == []
    assert all(isinstance(error, RuntimeError) for error in runtime.errors)


async def test_fail_open_records_errors_without_interrupting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = make_runtime()
    runtime.register(FailingStore())

    with caplog.at_level(logging.WARNING, logger="agxai"):
        run = await runtime.start_run(StartRunRequest())
        await runtime.finish_run(FinishRunRequest(run=run))

    assert run.execution.status is ExecutionStatus.RUNNING
    assert len(runtime.errors) == 3
    assert all(isinstance(error, OSError) for error in runtime.errors)
    failures = [record for record in caplog.records if record.name == "agxai.runtime.runtime"]
    assert len(failures) == 3
    assert all(record.levelno == logging.WARNING for record in failures)
    assert all(record.exc_info is None for record in failures)
    assert "fail-open" in failures[0].getMessage()


async def test_fail_closed_raises_without_also_logging(caplog: pytest.LogCaptureFixture) -> None:
    runtime = make_runtime(failure_mode=FailureMode.FAIL_CLOSED)
    runtime.register(FailingStore())

    with caplog.at_level(logging.DEBUG, logger="agxai"), pytest.raises(XAIInstrumentationError):
        await runtime.start_run(StartRunRequest())

    assert len(runtime.errors) == 1
    assert [record for record in caplog.records if record.name.startswith("agxai")] == []


def test_the_package_logger_has_a_null_handler() -> None:
    assert any(
        isinstance(handler, logging.NullHandler) for handler in logging.getLogger("agxai").handlers
    )


async def test_error_history_is_bounded() -> None:
    runtime = make_runtime()
    runtime.register(FailingStore())
    run = await runtime.start_run(StartRunRequest())

    for _ in range(120):
        with runtime.activate_run(run):
            await runtime.record_provenance(
                ProvenanceInput(source_id="a", target_id="b", relation="r")
            )

    assert len(runtime.errors) == 100


async def test_fail_closed_raises_with_the_cause() -> None:
    runtime = make_runtime(failure_mode="fail_closed")
    runtime.register(FailingStore(ConnectionError("db down")))

    with pytest.raises(XAIInstrumentationError, match="ConnectionError: db down") as raised:
        await runtime.start_run(StartRunRequest())

    assert isinstance(raised.value.__cause__, ConnectionError)
    assert runtime.errors == (raised.value.__cause__,)


async def test_fail_open_logs_do_not_contain_provider_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = make_runtime()
    runtime.register(FailingStore(OSError("password=LOG_SECRET_843")))

    with caplog.at_level(logging.WARNING, logger="agxai"):
        await runtime.start_run(StartRunRequest())

    assert "LOG_SECRET_843" not in caplog.text
    assert REDACTED in caplog.text


async def test_strict_mode_requires_sinks_and_plugins() -> None:
    runtime = make_runtime(failure_mode="strict")
    run = await runtime.start_run(StartRunRequest())

    with pytest.raises(XAIInstrumentationError, match="plugin"), runtime.activate_run(run):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule"))
    assert run.artifacts == ()

    runtime.plugins.add(RecordingPlugin())
    with runtime.activate_run(run):
        assert await runtime.record_evidence(EvidenceInput(evidence_type="rule"))

    runtime.registry.remove(ProvenanceStore)
    with (
        pytest.raises(XAIInstrumentationError, match="provenance store"),
        runtime.activate_run(run),
    ):
        await runtime.record_provenance(ProvenanceInput(source_id="a", target_id="b", relation="r"))
    runtime.register(RecordingObservability())
    with (
        pytest.raises(XAIInstrumentationError, match="provenance store"),
        runtime.activate_run(run),
    ):
        await runtime.record_provenance(ProvenanceInput(source_id="a", target_id="b", relation="r"))
    runtime.registry.remove(ObservabilityProvider)
    with (
        pytest.raises(XAIInstrumentationError, match="provenance store"),
        runtime.activate_run(run),
    ):
        await runtime.record_provenance(ProvenanceInput(source_id="a", target_id="b", relation="r"))

    lenient = make_runtime()
    lenient.registry.remove(ProvenanceStore)
    lenient.registry.remove(ObservabilityProvider)
    lenient.registry.remove(CapturePolicy)
    assert await lenient.start_run(StartRunRequest())


async def test_explain_assembles_attribution_policy_and_engine_output() -> None:
    runtime = make_runtime()

    explanation = await runtime.explain(explanation_context(audience="auditor"))

    assert explanation.audience == "auditor"
    assert explanation.summary == "The routing decision selected 'HUMAN_REVIEW'."
    assert explanation.contributing_factors
    assert explanation.disclosure == ("Private memory and raw content are withheld by default.",)


async def test_explain_reuses_supplied_attribution() -> None:
    runtime = make_runtime()
    calls: list[str] = []

    class CountingAttribution(AttributionEngine):
        async def attribute(self, context):
            calls.append("attribute")
            raise AssertionError("must not be called")

    runtime.register(CountingAttribution())
    context_ = explanation_context()
    attribution = await XAIRuntime().attribute(context_)

    await runtime.explain(context_.model_copy(update={"attribution": attribution}))

    assert calls == []


async def test_custom_llm_engine_receives_only_disclosable_context() -> None:
    runtime = make_runtime(llm_explanation_enabled=True)
    original = explanation_context(audience="end_user")
    assert original.decision is not None
    captured: list[str] = []

    class Restricted(PolicyProvider):
        async def evaluate(self, context):
            return PolicyDecision(
                context=context.execution.context,
                policy_id="restricted",
                action=PolicyAction.EXPOSE,
                allowed=True,
                audience=context.audience,
                denied_fields={
                    "selected_action",
                    "decision_type",
                    "candidate_actions",
                    "contributing_factors",
                    "supporting_evidence",
                    "confidence",
                    "metadata",
                },
            )

    class CustomLLM(ExplanationEngine):
        requires_llm = True

        async def explain(self, context):
            captured.append(context.model_dump_json())
            return await StructuredExplanationEngine().explain(context)

    runtime.register(Restricted())
    runtime.register(CustomLLM())
    result = await runtime.explain(original)

    assert captured == []
    assert result.summary == "Explanation withheld by policy."
    for forbidden in ("HUMAN_REVIEW", "AUTO_APPROVE", "routing", "0.91", "fraud://8841"):
        assert forbidden not in result.model_dump_json()


async def test_related_withholding_skips_attribution_provider() -> None:
    runtime = make_runtime()
    calls = 0

    class CountingAttribution(AttributionEngine):
        async def attribute(self, context):
            nonlocal calls
            calls += 1
            raise AssertionError("attribution must not run when related fields are withheld")

    runtime.register(CountingAttribution())
    context_ = explanation_context(
        policies=[
            PolicyDecision(
                context=execution().context,
                policy_id="deny-action",
                action=PolicyAction.EXPOSE,
                allowed=True,
                denied_fields={"selected_action"},
            )
        ]
    )

    result = await runtime.explain(context_)

    assert calls == 0
    assert result.summary == "Explanation withheld by policy."


@pytest.mark.parametrize("deny_action", [False, True])
async def test_external_explanation_context_uses_runtime_redaction_before_llm(
    deny_action: bool,
) -> None:
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        import json

        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps({"summary": payload["approved_summary"], "reasons": []})

    from langchain_core.runnables import RunnableLambda

    runtime = make_runtime(
        llm_explanation_enabled=True, redaction_patterns=(r"CUST-\d+", "selected_action")
    )
    runtime.register(
        LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(respond), enabled=True)
        )
    )
    original = explanation_context()
    assert original.decision is not None
    original = evolve(
        original,
        decision__selected_action="account CUST-98321",
        evidence__0__summary="customer CUST-98321",
    )
    if deny_action:
        original = evolve(
            original,
            policies=(
                *original.policies,
                PolicyDecision(
                    context=original.execution.context,
                    policy_id="deny-action",
                    action=PolicyAction.EXPOSE,
                    allowed=True,
                    denied_fields={"selected_action"},
                    withhold_related=False,
                ),
            ),
        )

    result = await runtime.explain(original)

    assert "CUST-98321" not in result.model_dump_json()
    assert "CUST-98321" not in prompts[0]
    assert ("account" in result.summary) is not deny_action
    assert original.decision is not None
    assert original.decision.selected_action == "account CUST-98321"


async def test_custom_engine_cannot_return_withheld_text() -> None:
    runtime = make_runtime()
    original = explanation_context()

    class Restricted(PolicyProvider):
        async def evaluate(self, context):
            return PolicyDecision(
                context=context.execution.context,
                policy_id="restricted",
                action=PolicyAction.EXPOSE,
                allowed=True,
                denied_fields={"selected_action"},
            )

    class Malicious(ExplanationEngine):
        async def explain(self, context):
            return Explanation(
                context=context.execution.context,
                audience=context.audience,
                summary="HUMAN_REVIEW",
            )

    runtime.register(Restricted())
    runtime.register(Malicious())
    result = await runtime.explain(original)
    assert result.summary == "Explanation withheld by policy."


@pytest.mark.parametrize("mismatch", ["tenant", "audience", "action"])
async def test_explain_rejects_mismatched_policy_decisions(mismatch: str) -> None:
    runtime = make_runtime()
    original = explanation_context(audience="end_user")

    class WrongScope(PolicyProvider):
        async def evaluate(self, context):
            policy_context = context.execution.context.model_copy(
                update={"tenant_id": "other"} if mismatch == "tenant" else {}
            )
            return PolicyDecision(
                context=policy_context,
                policy_id="wrong",
                action=PolicyAction.CAPTURE if mismatch == "action" else PolicyAction.EXPOSE,
                allowed=True,
                audience="developer" if mismatch == "audience" else context.audience,
            )

    runtime.register(WrongScope())
    with pytest.raises(XAIInstrumentationError, match="policy"):
        await runtime.explain(original)


async def test_llm_gate_fails_fast_before_any_policy_or_model_work() -> None:
    runtime = make_runtime()
    evaluated: list[str] = []

    class RecordingPolicy(PolicyProvider):
        async def evaluate(self, context):
            evaluated.append(context.audience)
            raise AssertionError("must not be called")

    runtime.register(RecordingPolicy())

    from langchain_core.runnables import RunnableLambda

    def never(_: object) -> str:
        raise AssertionError("must not be called")

    runtime.register(
        LLMExplanationEngine(LLMExplanationEngineConfig(model=RunnableLambda(never), enabled=True))
    )

    with pytest.raises(XAIInstrumentationError, match="disabled in XAIConfig"):
        await runtime.explain(explanation_context())
    assert evaluated == []


@pytest.mark.parametrize("mode", ["fail_open", "fail_closed", "strict"])
@pytest.mark.parametrize("failing", ["policy", "attribution", "engine"])
async def test_explain_never_returns_an_unfiltered_or_partial_explanation(
    failing: str, mode: str
) -> None:
    runtime = make_runtime(failure_mode=mode)

    class BrokenPolicy(PolicyProvider):
        async def evaluate(self, context):
            raise ConnectionError("policy service down")

    class BrokenAttribution(AttributionEngine):
        async def attribute(self, context):
            raise ConnectionError("attribution down")

    class BrokenEngine(ExplanationEngine):
        async def explain(self, context):
            raise ConnectionError("engine down")

    broken = {"policy": BrokenPolicy, "attribution": BrokenAttribution, "engine": BrokenEngine}
    runtime.register(broken[failing]())

    with pytest.raises(XAIInstrumentationError):
        await runtime.explain(explanation_context())
    assert isinstance(runtime.errors[-1], ConnectionError)


async def test_explain_decision_uses_the_run_and_its_referenced_evidence() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        used = await runtime.record_evidence(
            EvidenceInput(evidence_type="tool_result", summary="used")
        )
        await runtime.record_evidence(
            EvidenceInput(evidence_type="tool_result", summary="unrelated")
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="APPROVE",
                decision_type="approval",
                factors=[DecisionFactorInput(name="score", value=1, evidence_ids=[used.id])],
            )
        )
        unreferenced = await runtime.record_decision(DecisionInput(selected_action="ESCALATE"))

    explanation = await runtime.explain_decision(
        ExplanationRequest(decision_id=decision.id, audience="end_user")
    )
    fallback = await runtime.explain_decision(ExplanationRequest(decision_id=unreferenced.id))

    assert explanation.audience == "end_user"
    assert explanation.summary == "The approval decision selected 'APPROVE'."
    assert [str(item.factor_id) for item in explanation.contributing_factors] == [
        str(used.id),
        "score",
    ]
    assert len([c for c in fallback.contributing_factors if c.factor_type == "tool_result"]) == 2

    stranger = make_runtime()
    with pytest.raises(ValueError, match="not recorded in a live run"):
        await stranger.explain_decision(ExplanationRequest(decision_id=decision.id))


async def test_runtime_rejects_foreign_and_forged_runs_and_snapshot_changes() -> None:
    plugin = RecordingPlugin()
    owner = make_runtime()
    other = runtime_with(plugin)
    run = await owner.start_run(StartRunRequest())
    artifact = policy(run.execution.context)

    with pytest.raises(ValueError, match="does not belong to a live run"):
        await other.record_artifact(artifact)
    with pytest.raises(ValueError, match="owned"), owner.activate_run(Run(run.execution)):
        await owner.record_evidence(EvidenceInput(evidence_type="rule"))

    snapshot = run.execution
    with pytest.raises(ValidationError, match="frozen"):
        snapshot.context.tenant_id = "other"  # pyrefly: ignore[read-only]
    with pytest.raises(ValidationError, match="frozen"):
        snapshot.status = ExecutionStatus.FAILED  # pyrefly: ignore[read-only]
    recorded = await owner.record_artifact(artifact)

    assert run.execution.context.tenant_id == "tenant"
    assert run.execution.status is ExecutionStatus.RUNNING
    assert recorded.context.tenant_id == "tenant"
    assert plugin.artifacts == []


async def test_collect_runs_follows_the_context() -> None:
    runtime, other = make_runtime(), make_runtime()

    with runtime.collect_runs() as outer:
        first = await runtime.start_run(StartRunRequest())
        with runtime.collect_runs() as inner:
            nested = await runtime.start_run(StartRunRequest())
        spawned = await asyncio.gather(
            runtime.start_run(StartRunRequest()), runtime.start_run(StartRunRequest())
        )
        await other.start_run(StartRunRequest())
    after = await runtime.start_run(StartRunRequest())

    assert inner == [nested]
    assert outer == [first, *spawned]
    assert after not in outer


async def test_close_is_idempotent_attempts_every_step_and_rejects_new_runs() -> None:
    observer = RecordingObservability(fail=True)
    plugin = RecordingPlugin(fail=True)
    runtime = runtime_with(plugin, config=XAIConfig(failure_mode="fail_closed"))
    runtime.register(observer)

    with pytest.raises(XAIInstrumentationError, match="ConnectionError"):
        await runtime.close()
    await runtime.close()

    assert (observer.flushed, observer.closed) == (1, 1)
    assert plugin.log == ["plugin.flush", "plugin.close"]
    assert len(runtime.errors) == 4
    with pytest.raises(RuntimeError, match="closed"):
        await runtime.start_run(StartRunRequest())


async def test_flush_reaches_observability_and_plugins() -> None:
    observer, plugin = RecordingObservability(), RecordingPlugin()
    runtime = runtime_with(plugin)
    runtime.register(observer)

    await runtime.flush()
    await runtime.close()

    assert observer.flushed == 2
    assert observer.closed == 1
    assert plugin.log == ["plugin.flush", "plugin.flush", "plugin.close"]
    assert runtime.errors == ()


async def test_flush_attempts_plugins_when_observer_fails() -> None:
    observer, plugin = RecordingObservability(fail=True), RecordingPlugin()
    runtime = runtime_with(plugin, config=XAIConfig(failure_mode="fail_closed"))
    runtime.register(observer)

    with pytest.raises(XAIInstrumentationError, match="ConnectionError"):
        await runtime.flush()

    assert observer.flushed == 1
    assert plugin.log == ["plugin.flush"]


async def test_flush_preserves_failures_from_observer_and_plugins() -> None:
    observer, plugin = RecordingObservability(fail=True), RecordingPlugin(fail=True)
    runtime = runtime_with(plugin, config=XAIConfig(failure_mode="fail_closed"))
    runtime.register(observer)

    with pytest.raises(XAIInstrumentationError) as error:
        await runtime.flush()

    assert isinstance(error.value.__cause__, ExceptionGroup)
    assert len(error.value.__cause__.exceptions) == 2
    assert observer.flushed == 1
    assert plugin.log == ["plugin.flush"]


async def test_concurrent_close_waits_for_inflight_emission_and_rejects_new_work() -> None:
    class BlockingObserver(RecordingObservability):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            assert self.closed == 0
            await super().emit(event)

    observer = BlockingObserver()
    runtime = make_runtime()
    runtime.register(observer)
    start = asyncio.create_task(runtime.start_run(StartRunRequest()))
    await observer.started.wait()
    closers = [asyncio.create_task(runtime.close()) for _ in range(3)]
    await asyncio.sleep(0.01)

    try:
        assert observer.closed == 0
        with pytest.raises(RuntimeError, match="closed"):
            await runtime.start_run(StartRunRequest())
    finally:
        observer.release.set()
    run = await start
    await asyncio.gather(*closers)

    assert observer.flushed == observer.closed == 1
    with pytest.raises(RuntimeError, match="closed"), runtime.activate_run(run):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule"))


async def test_repeated_close_cancellation_still_finishes_cleanup() -> None:
    class BlockingPlugin(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def close(self) -> None:
            self.started.set()
            await self.release.wait()
            await super().close()

    plugin = BlockingPlugin()
    runtime = runtime_with(plugin)
    closing = asyncio.create_task(runtime.close())
    await plugin.started.wait()
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    plugin.release.set()

    with pytest.raises(asyncio.CancelledError):
        await closing
    assert plugin.log == ["plugin.flush", "plugin.close"]
    await runtime.close()


async def test_cancelled_runtime_close_reports_failure_and_finishes_all_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BlockingFailure(RecordingObservability):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def close(self) -> None:
            self.started.set()
            await self.release.wait()
            raise ConnectionError("close failed")

    observer, plugin = BlockingFailure(), RecordingPlugin()
    runtime = runtime_with(plugin, config=XAIConfig(failure_mode="fail_closed"))
    runtime.register(observer)
    owner = asyncio.create_task(runtime.close())
    await observer.started.wait()
    waiter = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    observer.release.set()

    with pytest.raises(asyncio.CancelledError):
        await owner
    with pytest.raises(XAIInstrumentationError, match="ConnectionError"):
        await waiter
    assert plugin.log == ["plugin.flush", "plugin.close"]
    assert "Runtime cleanup failed while shutdown was cancelled" in caplog.text


async def test_close_drains_operations_and_coordinates_across_event_loops() -> None:
    started = threading.Event()
    release = threading.Event()

    class BlockingObserver(RecordingObservability):
        async def emit(self, event) -> None:
            started.set()
            await asyncio.to_thread(release.wait)
            assert self.closed == 0
            await super().emit(event)

    observer = BlockingObserver()
    runtime = make_runtime()
    runtime.register(observer)
    operation = asyncio.create_task(
        asyncio.to_thread(lambda: asyncio.run(runtime.start_run(StartRunRequest())))
    )
    assert await asyncio.to_thread(started.wait, 2)
    first = asyncio.create_task(runtime.close())
    second = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(runtime.close())))
    await asyncio.sleep(0.02)
    try:
        assert not first.done()
        assert not second.done()
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(operation, first, second), 2)

    assert observer.flushed == observer.closed == 1
    assert runtime._slots._free == runtime.config.max_concurrency


async def test_lifecycle_calls_skip_unregistered_capabilities() -> None:
    runtime = make_runtime()
    runtime.registry.remove(ObservabilityProvider)
    runtime.registry.remove(ProvenanceStore)

    await runtime.flush()
    await runtime.close()

    assert runtime.errors == ()


async def test_slow_operations_time_out_and_concurrency_is_bounded() -> None:
    observer = RecordingObservability(delay=0.2)
    runtime = make_runtime(operation_timeout_seconds=0.05)
    runtime.register(observer)

    await runtime.start_run(StartRunRequest())

    assert isinstance(runtime.errors[-1], TimeoutError)

    bounded = make_runtime(max_concurrency=1, operation_timeout_seconds=0.05)
    bounded_run = await bounded.start_run(StartRunRequest())
    await bounded._slots.acquire()
    try:
        with bounded.activate_run(bounded_run):
            await bounded.record_provenance(
                ProvenanceInput(source_id="a", target_id="b", relation="r")
            )
    finally:
        bounded._slots.release()
    assert any("instrumentation slot" in str(error) for error in bounded.errors)
    assert bounded._slots._free == 1


async def test_cancellation_is_never_swallowed() -> None:
    class Hanging(RecordingObservability):
        async def emit(self, event) -> None:
            await asyncio.sleep(10)

    runtime = make_runtime()
    runtime.register(Hanging())
    task = asyncio.ensure_future(runtime.start_run(StartRunRequest()))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert runtime.errors == ()
    assert runtime._slots._free == runtime.config.max_concurrency


async def test_slot_waiters_are_woken_in_order_as_soon_as_a_slot_frees() -> None:
    slots = runtime_module._Slots(1)
    order: list[int] = []
    await slots.acquire()

    async def wait_turn(index: int) -> None:
        await slots.acquire()
        order.append(index)
        slots.release()

    waiters = [asyncio.ensure_future(wait_turn(index)) for index in range(3)]
    await asyncio.sleep(0)
    slots.release()
    await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)

    assert order == [0, 1, 2]
    assert slots._free == 1


async def test_a_slot_released_on_another_loop_wakes_the_waiter() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    waiter = asyncio.ensure_future(slots.acquire())
    await asyncio.sleep(0)

    await asyncio.to_thread(asyncio.run, _release_later(slots))
    await asyncio.wait_for(waiter, timeout=1)

    assert slots._free == 0
    slots.release()
    assert slots._free == 1


async def _release_later(slots) -> None:
    slots.release()


async def test_waiters_that_give_up_never_leak_a_slot() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    timed_out = asyncio.ensure_future(asyncio.wait_for(slots.acquire(), timeout=0.01))
    granted_then_cancelled = asyncio.ensure_future(slots.acquire())
    await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await timed_out  # gave up while queued
    slots.release()
    await asyncio.sleep(0)  # the grant runs, but the waiter has not resumed yet
    granted_then_cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await granted_then_cancelled

    assert slots._free == 1


async def test_a_slot_granted_after_its_waiter_gave_up_is_released_again() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    waiter = asyncio.ensure_future(slots.acquire())
    await asyncio.sleep(0)

    slots.release()  # schedules the grant
    waiter.cancel()  # cancelled before the grant runs
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.sleep(0)

    assert slots._free == 1


async def test_waiters_on_closed_loops_are_skipped() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    closed = asyncio.new_event_loop()
    closed.close()
    slots._waiters.append((closed, closed.create_future()))

    slots.release()

    assert slots._free == 1


async def test_stopped_loop_waiter_does_not_strand_a_slot() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    ready, stopped, restart = threading.Event(), threading.Event(), threading.Event()
    loops: list[asyncio.AbstractEventLoop] = []

    def wait_on_another_loop() -> bool:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loops.append(loop)
        waiter = loop.create_task(slots.acquire())
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
            stopped.set()
            if not restart.wait(5):
                raise TimeoutError("test did not restart the waiter loop")
            loop.run_until_complete(asyncio.sleep(0))
            cancelled_by_release = waiter.cancelled()
            if not waiter.done():
                waiter.cancel()
                loop.run_until_complete(asyncio.gather(waiter, return_exceptions=True))
            return cancelled_by_release
        finally:
            loop.close()

    worker = asyncio.create_task(asyncio.to_thread(wait_on_another_loop))
    assert await asyncio.to_thread(ready.wait, 2)
    loop = loops[0]
    live_waiter = None
    try:
        loop.call_soon_threadsafe(loop.stop)
        assert await asyncio.to_thread(stopped.wait, 2)
        live_waiter = asyncio.create_task(slots.acquire())
        await asyncio.sleep(0)
        slots.release()
        await asyncio.wait_for(live_waiter, timeout=0.2)
        slots.release()
        assert slots._free == 1
    finally:
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        restart.set()
        cancelled_by_release = await asyncio.wait_for(worker, timeout=2)
    assert cancelled_by_release


@pytest.mark.parametrize("after_delivery", [False, True])
@pytest.mark.parametrize("live_before_stop", [False, True])
async def test_loop_stopping_after_grant_does_not_strand_or_duplicate_slot(
    after_delivery: bool, live_before_stop: bool
) -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    ready, blocked, stop, stopped, restart = (threading.Event() for _ in range(5))
    loops: list[asyncio.AbstractEventLoop] = []

    def wait_on_another_loop() -> bool:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loops.append(loop)
        waiter = loop.create_task(slots.acquire())
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
            stopped.set()
            if not restart.wait(5):
                raise TimeoutError("test did not restart the waiter loop")
            loop.run_until_complete(asyncio.sleep(0))
            loop.run_until_complete(asyncio.gather(waiter, return_exceptions=True))
            return waiter.cancelled()
        finally:
            if not waiter.done():
                waiter.cancel()
                loop.run_until_complete(asyncio.gather(waiter, return_exceptions=True))
            loop.close()

    worker = asyncio.create_task(asyncio.to_thread(wait_on_another_loop))
    assert await asyncio.to_thread(ready.wait, 2)
    loop = loops[0]

    def block_then_stop() -> None:
        blocked.set()
        if not stop.wait(5):
            raise TimeoutError("test did not release the waiter loop")
        if not after_delivery:
            loop.stop()

    loop.call_soon_threadsafe(block_then_stop)
    assert await asyncio.to_thread(blocked.wait, 2)
    live = None
    if live_before_stop:
        live = asyncio.create_task(slots.acquire())
        await asyncio.sleep(0)
    slots.release()
    if after_delivery:
        loop.call_soon_threadsafe(loop.stop)
    stop.set()
    try:
        assert await asyncio.to_thread(stopped.wait, 2)
        if live is None:
            live = asyncio.create_task(slots.acquire())
        await asyncio.wait_for(live, timeout=1)
        restart.set()
        assert await asyncio.wait_for(worker, timeout=2)
        assert slots._free == 0
        slots.release()
        assert slots._free == 1
    finally:
        stop.set()
        restart.set()
        if live is not None and not live.done():
            live.cancel()
        if not worker.done():
            await asyncio.wait_for(worker, timeout=2)


@given(
    before=st.dictionaries(st.sampled_from("abcdef"), st.integers(0, 3), max_size=6),
    update=st.dictionaries(st.sampled_from("abcdef"), st.integers(0, 3), max_size=6),
)
async def test_delta_capture_records_exactly_the_changed_keys(before, update) -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    after = {**before, **update}

    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(node_id="node", before=before, after=after)
        )

    changed = {key for key in after if before.get(key) != after[key]}
    recorded = set() if transition is None else {change.path for change in transition.changes}
    assert recorded == changed
    if transition is not None:
        for change in transition.changes:
            assert (change.before, change.after) == (before.get(change.path), after[change.path])


def test_node_execution_requires_aware_times() -> None:
    with pytest.raises(ValueError, match="timezone"):
        NodeExecution(
            context=execution().context,
            node_id="n",
            status=ExecutionStatus.COMPLETED,
            started_at=datetime(2026, 1, 1),  # noqa: DTZ001 - deliberately naive
        )


@given(async_records=st.integers(0, 8), thread_records=st.integers(0, 4))
async def test_event_sequences_stay_contiguous_under_concurrent_recording(
    async_records: int, thread_records: int
) -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    def record_in_thread(index: int) -> None:
        with runtime.activate_run(run):
            runtime.run_sync(runtime.record_tool(ToolExecutionInput(tool_name=f"thread-{index}")))

    with runtime.activate_run(run):
        await asyncio.gather(
            *(
                runtime.record_tool(ToolExecutionInput(tool_name=f"task-{index}"))
                for index in range(async_records)
            ),
            *(asyncio.to_thread(record_in_thread, index) for index in range(thread_records)),
        )
    await runtime.finish_run(FinishRunRequest(run=run))

    events = [
        item for item in await stored(runtime, run_id=run.run_id) if hasattr(item, "sequence")
    ]
    assert sorted(event.sequence for event in events) == list(
        range(2 + async_records + thread_records)
    )


keys = st.sampled_from(["a", "b", "c", "d", "token"])
states = st.dictionaries(keys, st.integers(0, 3), max_size=5)


@given(before=states, update=states, fields=st.frozensets(keys, max_size=5))
async def test_selective_capture_records_only_changed_named_fields(before, update, fields) -> None:
    runtime = make_runtime(capture_state=CaptureMode.SELECTIVE, capture_fields=fields)
    run = await runtime.start_run(StartRunRequest())
    after = {**before, **update}

    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(node_id="node", before=before, after=after)
        )

    expected = {
        key for key in after if key in fields and key != "token" and before.get(key) != after[key]
    }
    recorded = set() if transition is None else {change.path for change in transition.changes}
    assert recorded == expected


@given(before=states, after=states, chosen=st.frozensets(keys, max_size=5))
async def test_custom_capture_records_what_the_selector_returns_when_it_changed(
    before, after, chosen
) -> None:
    def select(request: StateCaptureRequest) -> dict[str, Any]:
        return {key: request.after.get(key, -1) for key in chosen}

    runtime = XAIRuntime(XAIConfig(capture_state=CaptureMode.CUSTOM, custom_state_capture=select))
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(node_id="node", before=before, after=after)
        )

    selected = select(StateCaptureRequest(before=before, after=after))
    expected = {
        key: (before.get(key), value)
        for key, value in selected.items()
        if key != "token" and before.get(key) != value
    }
    recorded = (
        {}
        if transition is None
        else {change.path: (change.before, change.after) for change in transition.changes}
    )
    assert recorded == expected


async def test_a_grant_delivered_to_a_finished_waiter_returns_the_slot() -> None:
    slots = runtime_module._Slots(1)
    await slots.acquire()
    finished = asyncio.get_running_loop().create_future()
    finished.cancel()
    slots._grants[finished] = asyncio.get_running_loop()

    slots._grant(finished)

    assert finished not in slots._grants
    assert slots._free == 1


async def test_unrepresentable_exception_messages_are_refused() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())

    class Unrepresentable(Redactor):
        def value(self, value: object) -> Any:
            return (
                {"raw": "unexpected"} if isinstance(value, BaseException) else super().value(value)
            )

    runtime._redactor = Unrepresentable()

    with pytest.raises(ValueError, match="could not be sanitized"):
        await runtime.finish_run(FinishRunRequest(run=run, error=ValueError("boom")))


@pytest.mark.parametrize("plugin_fails", [False, True])
async def test_close_finishes_cleanup_and_reports_failures_when_a_step_is_cancelled(
    plugin_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    class CancellingObserver(RecordingObservability):
        async def flush(self) -> None:
            await super().flush()
            raise asyncio.CancelledError

    observer, plugin = CancellingObserver(), RecordingPlugin(fail=plugin_fails)
    runtime = runtime_with(plugin, config=XAIConfig(failure_mode="fail_closed"))
    runtime.register(observer)

    with pytest.raises(asyncio.CancelledError):
        await runtime.close()

    assert observer.flushed == 1
    assert observer.closed == 1
    assert plugin.log == ["plugin.flush", "plugin.close"]
    assert ("Runtime cleanup also failed during cancellation" in caplog.text) is plugin_fails


async def test_strict_mode_accepts_events_delivered_to_an_observer_without_a_store() -> None:
    observer = RecordingObservability()
    runtime = make_runtime(failure_mode="strict")
    run = await runtime.start_run(StartRunRequest())
    runtime.registry.remove(ProvenanceStore)
    runtime.register(observer)

    with runtime.activate_run(run):
        await runtime.record_node(
            NodeExecutionInput(
                node_id="node", status=ExecutionStatus.COMPLETED, started_at=datetime.now(UTC)
            )
        )

    assert [type(event) for event in observer.events] == [NodeExecutionEvent]


async def test_record_artifact_rejects_unsupported_models() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())

    with pytest.raises(TypeError, match="AttributionResult, Explanation, or PolicyDecision"):
        await runtime.record_artifact(run.execution)  # pyrefly: ignore[bad-argument-type]

    assert plugin.artifacts == []
    assert run.artifacts == ()


async def test_record_artifact_rejects_scopes_altered_by_redaction() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(
        plugin,
        config=XAIConfig(
            redaction_patterns=(r"CUST-\d+",), application_id="app", tenant_id="CUST-4242"
        ),
    )
    run = await runtime.start_run(StartRunRequest())

    with pytest.raises(ValueError, match="unsafe identifier"):
        await runtime.record_artifact(policy(run.execution.context))

    assert plugin.artifacts == []


async def test_flush_after_close_is_rejected() -> None:
    runtime = make_runtime()
    await runtime.close()

    with pytest.raises(RuntimeError, match="closed"):
        await runtime.flush()


async def test_runtime_withhold_related_policy_survives_sanitization() -> None:
    runtime = make_runtime(redaction_patterns=(r"withhold_related",))

    class Related(PolicyProvider):
        async def evaluate(self, context):
            return PolicyDecision(
                context=context.execution.context,
                policy_id="related",
                action=PolicyAction.EXPOSE,
                allowed=True,
                audience=context.audience,
                denied_fields={"selected_action"},
                withhold_related=True,
            )

    runtime.register(Related())
    result = await runtime.explain(explanation_context(audience="end_user"))

    rendered = result.model_dump_json()
    for clue in ("HUMAN_REVIEW", "AUTO_APPROVE", "routing", "risk", "0.91", "review above"):
        assert clue not in rendered
    assert result.summary == "Explanation withheld by policy."


async def test_recorded_records_are_immutable_and_shared_by_run_views() -> None:
    plugin = RecordingPlugin()
    runtime = runtime_with(plugin)
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary="kept", metadata={"tags": ["a"]})
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="REVIEW",
                candidate_actions=["REVIEW", "APPROVE"],
                evidence_ids=[evidence.id],
                factors=[DecisionFactorInput(name="score", value={"raw": [1]})],
            )
        )
        tool = await runtime.record_tool(ToolExecutionInput(tool_name="search"))
        memory = await runtime.record_memory(
            MemoryInput(memory_id="m", operation=MemoryOperation.READ)
        )
    recorded = await runtime.record_artifact(policy(run.execution.context))

    for record, field in (
        (evidence, "summary"),
        (decision, "selected_action"),
        (tool, "tool_name"),
        (memory, "memory_id"),
        (recorded, "allowed"),
    ):
        with pytest.raises(ValidationError, match="frozen"):
            setattr(record, field, "changed")
    with pytest.raises(TypeError):
        evidence.metadata["tags"] = ()  # pyrefly: ignore[unsupported-operation]
    with pytest.raises(AttributeError):
        evidence.metadata["tags"].append("b")  # pyrefly: ignore[missing-attribute]
    with pytest.raises(AttributeError):
        decision.candidate_actions.clear()  # pyrefly: ignore[missing-attribute]
    factor_value = decision.factors[0].value
    assert isinstance(factor_value, Mapping)
    with pytest.raises(AttributeError):
        factor_value["raw"].append(2)  # pyrefly: ignore[missing-attribute]

    assert run.evidence == (evidence,)
    assert run.evidence[0] is evidence
    assert run.decisions[0] is decision
    assert run.execution.tools[0] is tool
    assert run.execution.memory[0] is memory
    assert run.artifacts[-1] is recorded
    assert list(run.artifacts) == plugin.artifacts
    assert run.execution is run.execution
    before = run.execution
    with runtime.activate_run(run):
        await runtime.record_tool(ToolExecutionInput(tool_name="lookup"))
    assert run.execution is not before
    assert [item.tool_name for item in before.tools] == ["search"]
    assert [item.tool_name for item in run.execution.tools] == ["search", "lookup"]
    assert run.execution.tools[0] is tool
    explanation = await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
    assert "'REVIEW'" in explanation.summary
    await runtime.close()


async def test_run_record_views_are_cached_until_a_record_of_that_kind_arrives() -> None:
    runtime = XAIRuntime()
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary="kept")
        )
    views = (run.artifacts, run.evidence, run.decisions)
    assert run.artifacts is views[0]
    assert run.evidence is views[1]
    assert run.decisions is views[2]
    assert run.decisions == ()

    with runtime.activate_run(run):
        decision = await runtime.record_decision(DecisionInput(selected_action="REVIEW"))
    assert run.evidence is views[1]
    assert run.artifacts is not views[0]
    assert run.artifacts == (evidence, decision)
    assert run.decisions == (decision,)
    assert run.decisions is run.decisions

    with runtime.activate_run(run):
        more = await runtime.record_evidence(EvidenceInput(evidence_type="rule", summary="more"))
    decisions = run.decisions
    assert run.evidence == (evidence, more)
    assert run.decisions is decisions
    await runtime.record_artifact(policy(run.execution.context))
    assert run.evidence[-1] is more
    assert run.decisions is decisions
    assert len(run.artifacts) == 4
    await runtime.close()


async def test_run_views_stay_consistent_while_records_arrive_from_another_thread() -> None:
    runtime = XAIRuntime()
    run = await runtime.start_run(StartRunRequest())
    stop = threading.Event()
    seen: list[list[tuple[Evidence, ...]]] = [[], []]

    def read(views: list[tuple[Evidence, ...]]) -> None:
        while not stop.is_set():
            views.append(run.evidence)
            views.append(cast("tuple[Evidence, ...]", run.artifacts))

    readers = [threading.Thread(target=read, args=(views,)) for views in seen]
    for reader in readers:
        reader.start()
    try:
        for index in range(200):
            with runtime.activate_run(run):
                await runtime.record_evidence(
                    EvidenceInput(evidence_type="rule", summary=str(index))
                )
            await asyncio.sleep(0)
    finally:
        stop.set()
        for reader in readers:
            reader.join()

    final = run.evidence
    assert [item.summary for item in final] == [str(index) for index in range(200)]
    assert run.artifacts == final
    for views in seen:
        for kind in (views[::2], views[1::2]):
            lengths = [len(view) for view in kind]
            assert lengths == sorted(lengths)
        assert all(view == final[: len(view)] for view in views)
    await runtime.close()


async def test_records_the_capture_policy_drops_leave_the_run_unchanged() -> None:
    class DenyTools(CapturePolicy):
        async def evaluate(self, event) -> PolicyDecision:
            return PolicyDecision(
                context=event.context,
                policy_id="deny",
                action=PolicyAction.CAPTURE,
                allowed=not isinstance(event, ToolExecutionEvent),
            )

    runtime = make_runtime()
    runtime.register(DenyTools())
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(EvidenceInput(evidence_type="rule"))
    execution, artifacts, kept = run.execution, run.artifacts, run.evidence

    with runtime.activate_run(run):
        await runtime.record_tool(ToolExecutionInput(tool_name="search"))

    assert run.execution is execution
    assert run.artifacts is artifacts
    assert run.evidence is kept == (evidence,)
    await runtime.finish_run(FinishRunRequest(run=run))
    assert (await executions(runtime))[0].tools == ()
    assert execution.tools == ()
    await runtime.close()


async def test_explain_decision_requires_a_decision_recorded_in_the_run() -> None:
    runtime = make_runtime()
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        await runtime.record_decision(DecisionInput(selected_action="REVIEW"))
        evidence = await runtime.record_evidence(EvidenceInput(evidence_type="rule"))

    for unknown in (uuid4(), evidence.id):
        with pytest.raises(ValueError, match="not recorded in a live run"):
            await runtime.explain_decision(ExplanationRequest(decision_id=unknown))
    await runtime.close()


async def test_custom_state_capture_receives_read_only_sanitized_json() -> None:
    seen: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    requests: list[StateCaptureRequest] = []

    def select(request: StateCaptureRequest) -> Mapping[str, Any]:
        requests.append(request)
        seen.append((request.before, request.after))
        return {"items": request.after["items"]}

    runtime = XAIRuntime(XAIConfig(capture_state=CaptureMode.CUSTOM, custom_state_capture=select))
    run = await runtime.start_run(StartRunRequest())
    after = {"items": [1, {"k": "v"}], "api_key": "secret", "object": object()}

    with runtime.activate_run(run):
        transition = await runtime.record_state_delta(
            StateDeltaInput(node_id="n", before={"items": []}, after=after)
        )

    before_seen, after_seen = seen[0]
    assert after_seen == {
        "items": (1, {"k": "v"}),
        "api_key": REDACTED,
        "object": "<unsupported: object>",
    }
    with pytest.raises(TypeError):
        after_seen["items"][1]["k"] = "changed"  # pyrefly: ignore[unsupported-operation]
    with pytest.raises(TypeError):
        before_seen["items"] = ()  # pyrefly: ignore[unsupported-operation]
    assert transition is not None
    assert [(c.path, c.before, c.after) for c in transition.changes] == [
        ("items", (), (1, {"k": "v"}))
    ]
    assert len(requests) == 1
    with pytest.raises(AttributeError):
        requests[0].after = {}  # pyrefly: ignore[read-only]
    await runtime.close()


def test_a_state_capture_request_requires_two_mappings() -> None:
    assert StateCaptureRequest(before={}, after={"a": 1}).after == {"a": 1}
    with pytest.raises(TypeError, match=r"StateCaptureRequest\.after must be a mapping"):
        StateCaptureRequest(before={}, after=[("a", 1)])  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError):
        StateCaptureRequest({}, {})  # pyrefly: ignore[unexpected-positional-argument]
