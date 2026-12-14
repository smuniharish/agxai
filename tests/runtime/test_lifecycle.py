"""Run lifecycle: deletion races, erasure of runtime-held data, and run-ID uniqueness.

Every interleaving is forced with `Gate`, an event-controlled barrier, never with
timed sleeps: a gated call signals when it is held and waits for its release.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from agxai import (
    DecisionInput,
    DeleteRunRequest,
    EvidenceInput,
    Execution,
    ExecutionStatus,
    ExplanationRequest,
    FailureMode,
    FinishRunRequest,
    HumanInteractionInput,
    HumanInteractionType,
    NodeExecutionInput,
    PolicyAction,
    PolicyDecision,
    ProvenanceInput,
    ProvenanceStore,
    Run,
    RunInterrupt,
    StartRunRequest,
    StoreFilter,
    XAIConfig,
    XAIInstrumentationError,
    XAIRuntime,
)
from agxai.core import CanonicalEvent, ExecutionCompletedEvent
from agxai.plugins import SemanticArtifact
from agxai.storage import InMemoryProvenanceStore
from tests.helpers import context, stored
from tests.runtime.test_deletion import (
    DeletingObservability,
    DeletingPlugin,
    _key,
    finished_run,
    make_runtime,
    outcome,
)

SECRET = "LIFECYCLE-SECRET-7731"


class Gate:
    """Hold the first call made while armed until `release` is set."""

    def __init__(self, when: Callable[[Any], bool] = lambda item: True) -> None:
        self.when = when
        self.armed = False
        self.held = asyncio.Event()
        self.release = asyncio.Event()

    async def check(self, item: Any) -> None:
        if self.armed and self.when(item):
            self.armed = False
            self.held.set()
            await self.release.wait()


class GatedStore(InMemoryProvenanceStore):
    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self.gate = gate

    async def write(self, item: Any) -> None:
        await self.gate.check(item)
        await super().write(item)


class GatedPlugin(DeletingPlugin):
    def __init__(self, gate: Gate) -> None:
        super().__init__("gated")
        self.gate = gate

    async def record(self, artifact: SemanticArtifact) -> None:
        await self.gate.check(artifact)
        await super().record(artifact)


class GatedObservability(DeletingObservability):
    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self.gate = gate

    async def emit(self, event: CanonicalEvent) -> None:
        await self.gate.check(event)
        await super().emit(event)


async def settle() -> None:
    """Let every ready task run until it blocks; no wall-clock time is involved."""
    for _ in range(50):
        await asyncio.sleep(0)


def node(node_id: str = "step") -> NodeExecutionInput:
    return NodeExecutionInput(
        node_id=node_id, status=ExecutionStatus.COMPLETED, started_at=datetime.now(UTC)
    )


def delete(runtime: XAIRuntime, run: Run) -> asyncio.Task:
    request = DeleteRunRequest(context=run.execution.context)
    return asyncio.create_task(runtime.delete_run(request))


def held_by(sink: list[Any], run: Run) -> list[Any]:
    return [item for item in sink if _key(item.context) == _key(run.execution.context)]


async def assert_nothing_can_be_recorded(runtime: XAIRuntime, run: Run) -> None:
    """Every path that could write the deleted run's records again is refused."""
    with pytest.raises(ValueError, match="not owned"), runtime.activate_run(run):
        pass  # pragma: no cover - activation itself is refused
    policy = PolicyDecision(
        context=run.execution.context,
        policy_id="p",
        action=PolicyAction.EXPOSE,
        allowed=True,
    )
    with pytest.raises(ValueError, match="live run"):
        await runtime.record_artifact(policy)
    with pytest.raises(ValueError, match="not owned"):
        await runtime.plugins.record(policy)
    with pytest.raises(ValueError, match="not owned"):
        await runtime.finish_run(FinishRunRequest(run=run))
    with pytest.raises(ValueError, match="deleted"):
        await runtime.start_run(StartRunRequest(context=run.execution.context))


# Deletion races ------------------------------------------------------------


async def test_deletion_waits_for_a_store_write_in_progress() -> None:
    gate = Gate()
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    run = await finished_run(runtime)
    deleted = asyncio.Event()

    async def record_later() -> None:
        # Activated before the deletion, recording after it.
        with runtime.activate_run(run):
            await deleted.wait()
            for attempt in (
                runtime.record_node(node()),
                runtime.record_evidence(EvidenceInput(evidence_type="rule")),
                runtime.record_provenance(
                    ProvenanceInput(source_id=uuid4(), target_id=uuid4(), relation="used")
                ),
            ):
                with pytest.raises(ValueError, match="not owned"):
                    await attempt

    late = asyncio.create_task(record_later())
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_node(node()))
    await gate.held.wait()

    deleting = delete(runtime, run)
    await settle()

    assert not deleting.done()
    # Deletion has begun: the run admits nothing new while it waits.
    with runtime.activate_run(run), pytest.raises(ValueError, match="run is deleting"):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule"))
    gate.release.set()
    await recording
    report = await deleting

    assert report.complete
    assert await stored(runtime, run_id=run.run_id) == []
    deleted.set()
    await late
    await assert_nothing_can_be_recorded(runtime, run)
    assert await stored(runtime, run_id=run.run_id) == []


async def test_deletion_waits_for_plugin_delivery_in_progress() -> None:
    gate = Gate()
    plugin = GatedPlugin(gate)
    runtime = make_runtime(plugin)
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(
            runtime.record_evidence(EvidenceInput(evidence_type="rule", summary=SECRET))
        )
    await gate.held.wait()

    deleting = delete(runtime, run)
    await settle()
    assert not deleting.done()
    gate.release.set()
    await recording
    report = await deleting

    assert report.complete
    assert outcome(report, "plugin", "GatedPlugin").deleted == 3
    assert held_by(plugin.artifacts, run) == []
    await assert_nothing_can_be_recorded(runtime, run)
    assert held_by(plugin.artifacts, run) == []


async def test_deletion_waits_for_observability_emission_in_progress() -> None:
    gate = Gate()
    observability = GatedObservability(gate)
    runtime = make_runtime(observability=observability)
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_node(node()))
    await gate.held.wait()

    deleting = delete(runtime, run)
    await settle()
    assert not deleting.done()
    gate.release.set()
    await recording
    report = await deleting

    assert report.complete
    assert held_by(observability.events, run) == []
    assert await stored(runtime, run_id=run.run_id) == []


async def test_deletion_waits_for_the_terminal_event_of_finishing() -> None:
    gate = Gate(lambda event: isinstance(event, ExecutionCompletedEvent))
    observability = GatedObservability(gate)
    runtime = make_runtime(observability=observability)
    run = await runtime.start_run(StartRunRequest())
    gate.armed = True
    finishing = asyncio.create_task(runtime.finish_run(FinishRunRequest(run=run)))
    await gate.held.wait()
    # The final Execution is stored and the run is finished; only the event is in flight.
    assert run.execution.ended_at is not None

    deleting = delete(runtime, run)
    await settle()
    assert not deleting.done()
    gate.release.set()
    await finishing
    report = await deleting

    assert report.complete
    assert held_by(observability.events, run) == []
    assert await stored(runtime, run_id=run.run_id) == []
    assert run.execution.status is ExecutionStatus.COMPLETED


async def test_deletion_waits_for_the_final_execution_being_stored() -> None:
    gate = Gate(lambda item: isinstance(item, Execution) and item.ended_at is not None)
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    run = await runtime.start_run(StartRunRequest())
    gate.armed = True
    finishing = asyncio.create_task(runtime.finish_run(FinishRunRequest(run=run)))
    await gate.held.wait()

    deleting = delete(runtime, run)
    await settle()
    assert not deleting.done()
    gate.release.set()
    await finishing
    report = await deleting

    assert report.complete
    assert await stored(runtime, run_id=run.run_id) == []


async def test_concurrent_deletions_of_one_run_are_carried_out_one_after_the_other() -> None:
    gate = Gate()
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_node(node()))
    await gate.held.wait()

    first, second = delete(runtime, run), delete(runtime, run)
    await settle()
    assert not first.done()
    assert not second.done()
    gate.release.set()
    await recording
    reports = await asyncio.gather(first, second)

    assert all(report.complete for report in reports)
    # Only one of them erased the runtime-held run.
    assert sorted(outcome(report, "runtime", "XAIRuntime").deleted for report in reports) == [
        0,
        1,
    ]
    assert await stored(runtime, run_id=run.run_id) == []
    assert runtime._deleting == {}


async def test_deleting_one_run_does_not_wait_for_another_runs_operations() -> None:
    other_run_id = uuid4()
    gate = Gate(lambda artifact: artifact.context.run_id == other_run_id)
    plugin = GatedPlugin(gate)
    runtime = make_runtime(plugin)
    target = await finished_run(runtime)
    other = await runtime.start_run(StartRunRequest(context=context(run_id=other_run_id)))
    gate.armed = True
    with runtime.activate_run(other):
        recording = asyncio.create_task(runtime.record_evidence(EvidenceInput(evidence_type="x")))
    await gate.held.wait()

    # The other run's delivery is still held, and the deletion does not wait for it.
    report = await runtime.delete_run(DeleteRunRequest(context=target.execution.context))

    assert report.complete
    assert not recording.done()
    gate.release.set()
    await recording
    assert len(other.evidence) == 1
    assert len(held_by(plugin.artifacts, other)) == 1
    await runtime.finish_run(FinishRunRequest(run=other))
    assert len(await stored(runtime, run_id=other_run_id)) == 3


async def test_a_deleter_cancelled_while_waiting_for_another_leaves_no_trace() -> None:
    gate = Gate()
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_node(node()))
    await gate.held.wait()
    first, waiting = delete(runtime, run), delete(runtime, run)
    await settle()

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    gate.release.set()
    await recording

    assert (await first).complete
    assert runtime._deleting == {}
    assert (await runtime.delete_run(DeleteRunRequest(context=run.execution.context))).complete


async def test_a_deletion_cancelled_while_draining_leaves_the_run_recordable() -> None:
    gate = Gate()
    plugin = GatedPlugin(gate)
    runtime = make_runtime(plugin)
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_evidence(EvidenceInput(evidence_type="x")))
    await gate.held.wait()
    deleting = delete(runtime, run)
    await settle()

    deleting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deleting
    gate.release.set()
    await recording

    # Nothing was deleted, and the run accepts records again.
    assert len(run.evidence) == 2
    assert len(held_by(plugin.artifacts, run)) == 3
    with runtime.activate_run(run):
        await runtime.record_node(node())
    assert runtime._deleting == {}
    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))
    assert report.complete
    assert held_by(plugin.artifacts, run) == []
    assert await stored(runtime, run_id=run.run_id) == []


async def test_records_made_by_a_plugin_while_deletion_waits_are_deleted_too() -> None:
    gate = Gate()

    class Annotating(GatedPlugin):
        async def record(self, artifact: SemanticArtifact) -> None:
            await super().record(artifact)
            if artifact.__class__.__name__ == "Evidence":
                # Part of the admitted operation, so deletion waits for it as well.
                await runtime.record_node(node("annotation"))

    plugin = Annotating(gate)
    runtime = make_runtime(plugin)
    run = await finished_run(runtime)
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_evidence(EvidenceInput(evidence_type="x")))
    await gate.held.wait()
    deleting = delete(runtime, run)
    await settle()
    gate.release.set()
    await recording
    report = await deleting

    assert report.complete
    assert held_by(plugin.artifacts, run) == []
    assert await stored(runtime, run_id=run.run_id) == []


async def test_a_run_cannot_delete_itself_from_one_of_its_operations() -> None:
    errors: list[BaseException] = []

    class SelfDeleting(DeletingPlugin):
        async def record(self, artifact: SemanticArtifact) -> None:
            await super().record(artifact)
            try:
                await runtime.delete_run(DeleteRunRequest(context=artifact.context))
            except RuntimeError as error:
                errors.append(error)

    runtime = make_runtime(SelfDeleting())
    run = await finished_run(runtime)

    assert [str(error) for error in errors] == [
        "a run cannot be deleted from inside one of its own operations"
    ] * 2
    assert runtime._deleting == {}
    assert len(run.artifacts) == 2
    assert (await runtime.delete_run(DeleteRunRequest(context=run.execution.context))).complete


async def test_a_run_whose_final_execution_was_not_stored_is_not_deleted() -> None:
    class FinalFails(InMemoryProvenanceStore):
        fail = True

        async def write(self, item: Any) -> None:
            if self.fail and isinstance(item, Execution) and item.ended_at is not None:
                raise OSError("database down")
            await super().write(item)

    runtime = make_runtime()
    store = runtime.register(FinalFails())
    run = await runtime.start_run(StartRunRequest())
    await runtime.finish_run(FinishRunRequest(run=run))
    assert run.execution.status is ExecutionStatus.RUNNING

    with pytest.raises(ValueError, match="finish the run"):
        await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    # Deletion backed out: finishing can be retried, and then deletion succeeds.
    store.fail = False
    await runtime.finish_run(FinishRunRequest(run=run))
    assert run.execution.status is ExecutionStatus.COMPLETED
    assert (await runtime.delete_run(DeleteRunRequest(context=run.execution.context))).complete


async def test_a_starting_run_cannot_be_deleted() -> None:
    gate = Gate()
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    ctx = context(run_id=uuid4())
    gate.armed = True
    starting = asyncio.create_task(runtime.start_run(StartRunRequest(context=ctx)))
    await gate.held.wait()

    with pytest.raises(ValueError, match="finish the run"):
        await runtime.delete_run(DeleteRunRequest(context=ctx))
    gate.release.set()
    await starting


# Erasure of runtime-held data ------------------------------------------------


def retained(runtime: XAIRuntime, run: Run) -> str:
    """Everything the runtime and the handle still hold of ``run``, as text."""
    held: list[Any] = [
        run._execution.model_dump_json(),
        run._artifacts,
        run._evidence,
        run._decisions,
        run._views,
        run._added,
        run._finalization,
        dict(runtime._runs),
        dict(runtime._run_scopes),
        dict(runtime._decision_runs),
    ]
    return repr(held)


async def secret_run(runtime: XAIRuntime, status: ExecutionStatus) -> tuple[Run, Any]:
    ctx = context(
        run_id=uuid4(),
        thread_id=f"thread-{SECRET}",
        metadata={"customer": SECRET},
    )
    run = await runtime.start_run(StartRunRequest(context=ctx))
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary=SECRET, metadata={"note": SECRET})
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action=SECRET, evidence_ids=[evidence.id], metadata={"note": SECRET}
            )
        )
        await runtime.record_human_interaction(
            HumanInteractionInput(
                interaction_type=HumanInteractionType.APPROVAL, metadata={"note": SECRET}
            )
        )
        await runtime.record_node(node())
    explanation = await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
    await runtime.record_artifact(explanation)
    run.artifacts, run.evidence, run.decisions  # noqa: B018 - fill the cached views
    if status is ExecutionStatus.INTERRUPTED:
        request = FinishRunRequest(
            run=run, interrupts=(RunInterrupt(id="approve", value={"payload": SECRET}),)
        )
    else:
        request = FinishRunRequest(run=run, error=LookupError(f"account {SECRET} missing"))
    await runtime.finish_run(request)
    assert SECRET in retained(runtime, run)
    return run, decision


@pytest.mark.parametrize("status", [ExecutionStatus.INTERRUPTED, ExecutionStatus.FAILED])
async def test_deletion_erases_everything_the_runtime_holds_of_the_run(
    status: ExecutionStatus,
) -> None:
    runtime = make_runtime(DeletingPlugin())
    with runtime.collect_runs() as collected:
        run, decision = await secret_run(runtime, status)
    survivor = await finished_run(runtime)

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert report.complete
    # The collected handle and the started one are the same object.
    assert collected == [run]
    assert SECRET not in retained(runtime, run)
    assert run._views == {}
    assert run._added == {}
    assert run.artifacts == run.evidence == run.decisions == ()
    assert run._finalization is None
    tombstone = run.execution
    assert tombstone.status is status
    assert tombstone.ended_at is not None
    assert tombstone.context.metadata == {}
    assert tombstone.context.thread_id is None
    assert _key(tombstone.context) == (report.application_id, report.tenant_id, report.run_id)
    for name in ("exceptions", "human_interactions", "nodes", "memory", "tools"):
        assert getattr(tombstone, name) == ()
    assert decision.id not in runtime._decision_runs
    assert run not in runtime._run_scopes
    assert survivor in runtime._run_scopes
    assert len(survivor.artifacts) == 2
    with pytest.raises(ValueError, match="live run"):
        await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
    await assert_nothing_can_be_recorded(runtime, run)
    assert SECRET not in retained(runtime, run)


async def test_runtime_data_is_erased_even_when_a_sink_fails_and_a_retry_finishes() -> None:
    plugin = DeletingPlugin(fail_deletes=1)
    runtime = make_runtime(plugin)
    run, _ = await secret_run(runtime, ExecutionStatus.FAILED)

    first = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    # The failed sink keeps its copies until a retry; the runtime keeps none.
    assert not first.complete
    assert outcome(first, "runtime", "XAIRuntime").deleted == 1
    assert SECRET not in retained(runtime, run)
    assert held_by(plugin.artifacts, run)
    retry = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))
    again = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert retry.complete
    assert again.complete
    assert outcome(retry, "runtime", "XAIRuntime").deleted == 0
    assert held_by(plugin.artifacts, run) == []
    assert SECRET not in retained(runtime, run)


# Run-ID uniqueness ------------------------------------------------------------


async def test_a_run_id_identifies_one_run_per_application_and_tenant() -> None:
    runtime = make_runtime()
    ctx = context(run_id=uuid4())
    await runtime.start_run(StartRunRequest(context=ctx))

    for duplicate in (ctx, ctx.model_copy(update={"graph_id": "another-graph"})):
        with pytest.raises(ValueError, match="already in use"):
            await runtime.start_run(StartRunRequest(context=duplicate))
    # The same ID in another tenant or application is another run.
    await runtime.start_run(StartRunRequest(context=context("tenant-b", run_id=ctx.run_id)))
    await runtime.start_run(
        StartRunRequest(context=ctx.model_copy(update={"application_id": "app-b"}))
    )


async def test_concurrent_starts_of_one_run_id_admit_exactly_one() -> None:
    gate = Gate()
    runtime = make_runtime()
    runtime.register(GatedStore(gate))
    ctx = context(run_id=uuid4())
    gate.armed = True
    first = asyncio.create_task(runtime.start_run(StartRunRequest(context=ctx)))
    await gate.held.wait()

    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(StartRunRequest(context=ctx))
    gate.release.set()
    run = await first
    assert run.run_id == ctx.run_id
    assert runtime._starting == set()


async def test_a_run_id_already_in_the_store_is_rejected() -> None:
    runtime = make_runtime()
    ctx = context(run_id=uuid4())
    store = runtime.registry.require(ProvenanceStore)
    await store.write(
        Execution(context=ctx, status=ExecutionStatus.COMPLETED, started_at=datetime.now(UTC))
    )

    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(StartRunRequest(context=ctx))
    # A different graph does not make the stored ID available.
    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(
            StartRunRequest(context=ctx.model_copy(update={"graph_id": "another-graph"}))
        )


async def test_a_resumed_run_takes_a_new_id_and_links_the_earlier_one() -> None:
    runtime = make_runtime()
    earlier = await finished_run(runtime)

    resumed = await runtime.start_run(
        StartRunRequest(context=context(run_id=uuid4()), continuation_of=earlier.run_id)
    )

    assert resumed.execution.continuation_of == earlier.run_id
    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(
            StartRunRequest(context=earlier.execution.context, continuation_of=earlier.run_id)
        )


async def test_a_deleted_run_id_is_not_started_again() -> None:
    runtime = make_runtime()
    run = await finished_run(runtime)
    ctx = run.execution.context
    await runtime.delete_run(DeleteRunRequest(context=ctx))

    with pytest.raises(ValueError, match="deleted"):
        await runtime.start_run(StartRunRequest(context=ctx))
    # IDs deleted only from the sinks are covered too.
    other = context(run_id=uuid4())
    await runtime.delete_run(DeleteRunRequest(context=other))
    with pytest.raises(ValueError, match="deleted"):
        await runtime.start_run(StartRunRequest(context=other))
    assert await stored(runtime, run_id=ctx.run_id) == []


class UnfilteredStore(InMemoryProvenanceStore):
    """A store whose query takes its own query type, so a `StoreFilter` is refused."""

    def __init__(self, *, eager: bool) -> None:
        super().__init__()
        self.eager = eager

    def query(self, query: Any) -> AsyncIterator[Any]:
        if self.eager:
            raise TypeError("UnfilteredStore requires its own query")
        return super().query(object())  # pyrefly: ignore[bad-argument-type]


class PlainIterator:
    """An async iterator without ``aclose``."""

    def __init__(self, items: list[Any]) -> None:
        self.items = items

    def __aiter__(self) -> "PlainIterator":
        return self

    async def __anext__(self) -> Any:
        if not self.items:
            raise StopAsyncIteration
        return self.items.pop()


@pytest.mark.parametrize("eager", [True, False])
async def test_stores_that_cannot_be_asked_still_start_runs(eager: bool) -> None:
    runtime = make_runtime(failure_mode=FailureMode.STRICT)
    runtime.register(UnfilteredStore(eager=eager))
    runtime.plugins.add(DeletingPlugin())

    run = await runtime.start_run(StartRunRequest(context=context(run_id=uuid4())))

    assert run.execution.status is ExecutionStatus.RUNNING
    assert runtime.errors == ()


async def test_stores_with_plain_iterators_are_asked_too() -> None:
    class PlainStore(InMemoryProvenanceStore):
        def query(self, query: StoreFilter) -> Any:  # pyrefly: ignore[bad-override]
            return PlainIterator(list(self.found))

        found: tuple[Any, ...] = ()

    runtime = make_runtime()
    store = runtime.register(PlainStore())
    run = await runtime.start_run(StartRunRequest(context=context(run_id=uuid4())))
    store.found = (run.execution,)

    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(StartRunRequest(context=context(run_id=uuid4())))


async def test_runtimes_without_a_store_check_only_their_own_runs() -> None:
    runtime = make_runtime()
    runtime.registry.remove(ProvenanceStore)
    ctx = context(run_id=uuid4())

    run = await runtime.start_run(StartRunRequest(context=ctx))

    with pytest.raises(ValueError, match="already in use"):
        await runtime.start_run(StartRunRequest(context=ctx))
    assert run.run_id == ctx.run_id


async def test_strict_mode_rejects_a_store_query_that_fails() -> None:
    class Broken(InMemoryProvenanceStore):
        async def query(self, query: Any) -> AsyncIterator[Any]:
            raise OSError("database down")
            yield  # pragma: no cover

    runtime = XAIRuntime(XAIConfig(failure_mode=FailureMode.FAIL_CLOSED))
    runtime.register(Broken())

    with pytest.raises(XAIInstrumentationError):
        await runtime.start_run(StartRunRequest(context=context(run_id=uuid4())))
