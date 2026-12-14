"""Run deletion across the store, plugins, observability, and runtime-held runs."""

import asyncio
import contextvars
import logging
from typing import ClassVar

import pytest

from agxai import (
    DecisionInput,
    DeleteRunRequest,
    DeletionStatus,
    EvidenceInput,
    ExecutionContext,
    ExplanationRequest,
    FailureMode,
    FinishRunRequest,
    ObservabilityProvider,
    PluginRegistration,
    PolicyAction,
    PolicyDecision,
    ProvenanceStore,
    Run,
    RunDeletionReport,
    SinkDeletion,
    StartRunRequest,
    StoreFilter,
    XAIConfig,
    XAIRuntime,
)
from agxai.core import CanonicalEvent
from agxai.plugins import SemanticArtifact
from agxai.storage import InMemoryProvenanceStore
from tests.helpers import RecordingObservability, RecordingPlugin, context, stored


def _key(ctx: ExecutionContext) -> tuple[str, str, object]:
    return (ctx.application_id, ctx.tenant_id, ctx.run_id)


class DeletingPlugin(RecordingPlugin):
    supports_run_deletion: ClassVar[bool] = True

    def __init__(self, name: str = "deleting", *, fail_deletes: int = 0) -> None:
        super().__init__(name)
        self.fail_deletes = fail_deletes
        self.requests: list[ExecutionContext] = []

    async def delete_run(self, context: ExecutionContext) -> int:
        self.requests.append(context)
        if self.fail_deletes:
            self.fail_deletes -= 1
            raise ConnectionError("plugin backend unavailable: password=PLUGIN-DELETE-SECRET")
        kept = [item for item in self.artifacts if _key(item.context) != _key(context)]
        deleted = len(self.artifacts) - len(kept)
        self.artifacts = kept
        return deleted


class DeletingObservability(RecordingObservability):
    supports_run_deletion: ClassVar[bool] = True

    async def delete_run(self, context: ExecutionContext) -> int:
        kept = [item for item in self.events if _key(item.context) != _key(context)]
        deleted = len(self.events) - len(kept)
        self.events = kept
        return deleted


def make_runtime(*plugins, observability=None, **config) -> XAIRuntime:
    runtime = XAIRuntime(XAIConfig(application_id="app", tenant_id="tenant", **config))
    for plugin in plugins:
        runtime.plugins.add(plugin)
    if observability is not None:
        runtime.register(observability)
    return runtime


async def finished_run(runtime: XAIRuntime, ctx: ExecutionContext | None = None) -> Run:
    run = await runtime.start_run(StartRunRequest(context=ctx))
    with runtime.activate_run(run):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule", summary="threshold"))
        await runtime.record_decision(DecisionInput(selected_action="review"))
    await runtime.finish_run(FinishRunRequest(run=run))
    return run


def outcome(report, sink: str, name: str) -> SinkDeletion:
    (item,) = [item for item in report.results if item.sink == sink and item.name == name]
    return item


async def test_deletion_reaches_every_sink_and_leaves_other_runs_tenants_and_apps() -> None:
    plugin = DeletingPlugin()
    observability = DeletingObservability()
    runtime = make_runtime(plugin, observability=observability)
    target = await finished_run(runtime)
    same_tenant = await finished_run(runtime)
    # Same run ID in another tenant and in another application.
    other_tenant = await finished_run(runtime, context(tenant="tenant-b", run_id=target.run_id))
    other_app = await finished_run(
        runtime,
        target.execution.context.model_copy(update={"application_id": "app-b"}),
    )
    survivors = (same_tenant, other_tenant, other_app)
    before = {run.run_id: len(run.artifacts) for run in survivors}

    report = await runtime.delete_run(DeleteRunRequest(context=target.execution.context))

    assert report.complete
    assert (report.application_id, report.tenant_id, report.run_id) == (
        "app",
        "tenant",
        target.run_id,
    )
    assert outcome(report, "runtime", "XAIRuntime").deleted == 1
    assert outcome(report, "store", "InMemoryProvenanceStore").deleted == 3
    assert outcome(report, "plugin", "DeletingPlugin").status is DeletionStatus.COMPLETED
    assert outcome(report, "plugin", "DeletingPlugin").deleted == 2
    assert outcome(report, "observability", "DeletingObservability").deleted == 2
    assert not [item for item in await stored(runtime) if item.context.run_id == target.run_id]
    assert all(_key(item.context) != _key(target.execution.context) for item in plugin.artifacts)
    assert all(
        _key(item.context) != _key(target.execution.context) for item in observability.events
    )
    # Every other run keeps its records in every sink.
    for run in survivors:
        assert len(run.artifacts) == before[run.run_id]
        assert any(_key(item.context) == _key(run.execution.context) for item in plugin.artifacts)
        assert any(
            _key(item.context) == _key(run.execution.context) for item in observability.events
        )
    store = runtime.registry.require(ProvenanceStore)
    assert await store.delete_run(other_tenant.execution.context) == 3


async def test_run_handles_lose_their_records_and_stop_being_owned() -> None:
    runtime = make_runtime()
    run = await finished_run(runtime)
    decision = run.decisions[0]
    held = run.artifacts

    await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert run.artifacts == run.evidence == run.decisions == ()
    assert run.execution.human_interactions == ()
    assert run.execution.status.value == "completed"
    # Tuples the application already read are its own and keep their records.
    assert len(held) == 2
    with pytest.raises(ValueError, match="live run"):
        await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
    with pytest.raises(ValueError, match="not owned"):
        await runtime.finish_run(FinishRunRequest(run=run))
    with pytest.raises(ValueError, match="live run"):
        await runtime.record_artifact(
            PolicyDecision(
                context=run.execution.context,
                policy_id="p",
                action=PolicyAction.EXPOSE,
                allowed=True,
            )
        )


async def test_sinks_that_cannot_delete_are_reported_and_keep_their_data() -> None:
    plugin = RecordingPlugin("keeps")
    observability = RecordingObservability()
    runtime = make_runtime(plugin, observability=observability)
    run = await finished_run(runtime)

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert not report.complete
    assert {(item.sink, item.name) for item in report.unsupported} == {
        ("plugin", "RecordingPlugin"),
        ("observability", "RecordingObservability"),
    }
    assert all(item.deleted is None for item in report.unsupported)
    assert len(plugin.artifacts) == 2
    assert len(observability.events) == 2
    assert outcome(report, "store", "InMemoryProvenanceStore").deleted == 3


async def test_default_observability_reports_nothing_left_to_delete() -> None:
    runtime = make_runtime()
    run = await finished_run(runtime)

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert report.complete
    assert outcome(report, "observability", "NoOpObservability").deleted == 0


@pytest.mark.parametrize("mode", list(FailureMode))
async def test_one_failing_plugin_does_not_stop_the_others_and_a_retry_finishes(
    mode: FailureMode, caplog: pytest.LogCaptureFixture
) -> None:
    failing = DeletingPlugin("failing", fail_deletes=1)
    healthy = DeletingPlugin("healthy")
    runtime = make_runtime(failing, healthy, failure_mode=mode)
    run = await finished_run(runtime)

    with caplog.at_level(logging.WARNING, logger="agxai.runtime.runtime"):
        first = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert not first.complete
    # Plugins are reported in registration order.
    assert [item.status for item in first.results if item.sink == "plugin"] == [
        DeletionStatus.FAILED,
        DeletionStatus.COMPLETED,
    ]
    assert [(item.sink, item.error) for item in first.failed] == [("plugin", "ConnectionError")]
    assert outcome(first, "store", "InMemoryProvenanceStore").deleted == 3
    assert len(failing.artifacts) == 2
    assert healthy.artifacts == []
    assert isinstance(runtime.errors[-1], ConnectionError)
    assert "PLUGIN-DELETE-SECRET" not in caplog.text
    assert "ConnectionError" in caplog.text

    retry = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert retry.complete
    assert failing.artifacts == []
    assert outcome(retry, "runtime", "XAIRuntime").deleted == 0
    assert outcome(retry, "store", "InMemoryProvenanceStore").deleted == 0
    assert len(failing.requests) == len(healthy.requests) == 2
    assert {_key(ctx) for ctx in failing.requests} == {_key(run.execution.context)}


async def test_store_failures_and_invalid_counts_are_failures_not_successes() -> None:
    class FailingDeleteStore(InMemoryProvenanceStore):
        async def delete_run(self, context: ExecutionContext) -> int:
            raise OSError("database down")

    class MiscountingPlugin(DeletingPlugin):
        async def delete_run(self, context: ExecutionContext) -> int:
            await super().delete_run(context)
            return None  # pyrefly: ignore[bad-return]

    runtime = make_runtime(MiscountingPlugin("miscounting"))
    store = runtime.register(FailingDeleteStore())
    run = await finished_run(runtime)

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert {(item.sink, item.error) for item in report.failed} == {
        ("store", "OSError"),
        ("plugin", "TypeError"),
    }
    assert all(item.deleted is None for item in report.failed)
    query = StoreFilter(application_id="app", tenant_id="tenant", run_id=run.run_id)
    assert len([item async for item in store.query(query)]) == 3


async def test_unfinished_runs_are_not_deleted() -> None:
    plugin = DeletingPlugin()
    runtime = make_runtime(plugin)
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        await runtime.record_evidence(EvidenceInput(evidence_type="rule"))

    with pytest.raises(ValueError, match="finish the run"):
        await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert plugin.requests == []
    assert len(run.artifacts) == 1
    assert len(await stored(runtime, run_id=run.run_id)) == 2


async def test_runs_no_longer_held_are_still_deleted_from_every_sink() -> None:
    plugin = DeletingPlugin()
    runtime = make_runtime(plugin)
    ctx = (await finished_run(runtime)).execution.context

    report = await runtime.delete_run(DeleteRunRequest(context=ctx))
    again = await runtime.delete_run(DeleteRunRequest(context=ctx))

    assert report.complete
    assert again.complete
    assert outcome(again, "plugin", "DeletingPlugin").deleted == 0
    assert await stored(runtime, run_id=ctx.run_id) == []


async def test_runtimes_without_a_store_or_observer_report_only_what_exists() -> None:
    runtime = make_runtime()
    ctx = (await finished_run(runtime)).execution.context
    runtime.registry.remove(ProvenanceStore)
    runtime.registry.remove(ObservabilityProvider)

    report = await runtime.delete_run(DeleteRunRequest(context=ctx))

    assert [item.sink for item in report.results] == ["runtime"]
    assert report.complete


async def test_closed_runtimes_reject_deletion_and_shutdown_mid_request_is_reported() -> None:
    runtime = make_runtime()
    ctx = (await finished_run(runtime)).execution.context

    class ClosingPlugin(DeletingPlugin):
        async def delete_run(self, context: ExecutionContext) -> int:
            loop = asyncio.get_running_loop()
            self.closing = loop.create_task(runtime.close(), context=contextvars.Context())
            await asyncio.sleep(0)
            return await super().delete_run(context)

    plugin = ClosingPlugin()
    runtime.plugins.add(plugin)

    report = await runtime.delete_run(DeleteRunRequest(context=ctx))
    await plugin.closing

    assert outcome(report, "plugin", "ClosingPlugin").status is DeletionStatus.COMPLETED
    assert outcome(report, "observability", "NoOpObservability").error == "RuntimeError"
    assert not report.complete
    with pytest.raises(RuntimeError, match="closed"):
        await runtime.delete_run(DeleteRunRequest(context=ctx))


async def test_base_contracts_refuse_to_delete_until_implemented() -> None:
    class Plain(ObservabilityProvider):
        async def emit(self, event: CanonicalEvent) -> None:
            del event

    class Keeper(RecordingPlugin):
        async def record(self, artifact: SemanticArtifact) -> None:
            del artifact

    for provider in (Plain(), Keeper()):
        assert provider.supports_run_deletion is False
        with pytest.raises(NotImplementedError):
            await provider.delete_run(context())


def plugin_outcomes(report: RunDeletionReport) -> list[tuple[str, str | None, DeletionStatus]]:
    return [
        (item.name, item.registration, item.status)
        for item in report.results
        if item.sink == "plugin"
    ]


def plugin_runtime(*plugins: tuple[str, DeletingPlugin]) -> XAIRuntime:
    runtime = make_runtime()
    for name, plugin in plugins:
        runtime.plugins.add(PluginRegistration(plugin=plugin, name=name))
    return runtime


async def test_two_instances_of_one_plugin_class_are_reported_apart() -> None:
    primary, analytics = DeletingPlugin("primary"), DeletingPlugin("analytics")
    runtime = plugin_runtime(("primary", primary), ("analytics", analytics))
    run = await finished_run(runtime)
    # The analytics copy holds one more record of the run than the primary copy.
    analytics.artifacts.append(analytics.artifacts[0])

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert report.complete
    assert [
        (item.registration, item.deleted) for item in report.results if item.sink == "plugin"
    ] == [("primary", 2), ("analytics", 3)]
    assert all(item.name == "DeletingPlugin" for item in report.results if item.sink == "plugin")
    # The other sinks have one registration each and carry no registration name.
    assert [item.registration for item in report.results if item.sink != "plugin"] == [None] * 3


@pytest.mark.parametrize(
    ("fail_primary", "fail_analytics"), [(0, 0), (1, 0), (0, 1), (1, 1)], ids=str
)
async def test_each_instance_outcome_is_attributable_and_retries_reach_only_its_run(
    fail_primary: int, fail_analytics: int, caplog: pytest.LogCaptureFixture
) -> None:
    primary = DeletingPlugin("primary", fail_deletes=fail_primary)
    analytics = DeletingPlugin("analytics", fail_deletes=fail_analytics)
    runtime = plugin_runtime(("primary", primary), ("analytics", analytics))
    run = await finished_run(runtime)
    other_tenant = await finished_run(runtime, context(tenant="tenant-b", run_id=run.run_id))
    same_tenant = await finished_run(runtime)
    survivors = [_key(other_tenant.execution.context), _key(same_tenant.execution.context)]

    with caplog.at_level(logging.WARNING, logger="agxai.runtime.runtime"):
        first = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    expected = {
        "primary": DeletionStatus.FAILED if fail_primary else DeletionStatus.COMPLETED,
        "analytics": DeletionStatus.FAILED if fail_analytics else DeletionStatus.COMPLETED,
    }
    assert plugin_outcomes(first) == [
        ("DeletingPlugin", name, status) for name, status in expected.items()
    ]
    assert first.complete is not (fail_primary or fail_analytics)
    assert {item.registration for item in first.failed} == {
        name for name, status in expected.items() if status is DeletionStatus.FAILED
    }
    for name in ("primary", "analytics"):
        logged = f"plugin {name}: ConnectionError" in caplog.text
        assert logged is (expected[name] is DeletionStatus.FAILED)
    assert "PLUGIN-DELETE-SECRET" not in caplog.text

    retry = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert retry.complete
    # Registration names are stable across requests to the same runtime.
    assert plugin_outcomes(retry) == [
        ("DeletingPlugin", "primary", DeletionStatus.COMPLETED),
        ("DeletingPlugin", "analytics", DeletionStatus.COMPLETED),
    ]
    assert [item.deleted for item in retry.results if item.sink == "plugin"] == [
        2 if fail_primary else 0,
        2 if fail_analytics else 0,
    ]
    for plugin in (primary, analytics):
        assert {_key(ctx) for ctx in plugin.requests} == {_key(run.execution.context)}
        assert sorted({_key(item.context) for item in plugin.artifacts}, key=str) == sorted(
            survivors, key=str
        )


async def test_unnamed_instances_are_named_after_their_class_in_registration_order() -> None:
    first, second, other = DeletingPlugin(), DeletingPlugin(), RecordingPlugin()
    runtime = make_runtime(first, second, other)
    run = await finished_run(runtime)

    report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))
    again = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))

    assert plugin_outcomes(report) == [
        ("DeletingPlugin", "DeletingPlugin", DeletionStatus.COMPLETED),
        ("DeletingPlugin", "DeletingPlugin-2", DeletionStatus.COMPLETED),
        ("RecordingPlugin", "RecordingPlugin", DeletionStatus.UNSUPPORTED),
    ]
    assert [item.registration for item in again.results] == [
        item.registration for item in report.results
    ]
    # Reports serialize deterministically and round-trip with their registration names.
    assert report.model_dump_json() == report.model_copy().model_dump_json()
    assert RunDeletionReport.model_validate_json(report.model_dump_json()) == report
