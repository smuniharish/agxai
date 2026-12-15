"""State deltas that tell absent keys from ``None``, and memory records that stay consistent."""

import asyncio
from typing import Any

import pytest

from agxai import (
    CaptureMode,
    DeleteRunRequest,
    FailureMode,
    FinishRunRequest,
    MemoryInput,
    MemoryOperation,
    StartRunRequest,
    StateCaptureRequest,
    StateDeltaInput,
    StateTransition,
    XAIInstrumentationError,
    XAIRuntime,
)
from agxai.core import MemoryReference, StateChangeKind
from agxai.policy import REDACTED
from tests.helpers import FailingStore, RecordingPlugin, stored
from tests.runtime.test_deletion import make_runtime
from tests.runtime.test_lifecycle import Gate, GatedPlugin

ADDED, REMOVED = StateChangeKind.ADDED, StateChangeKind.REMOVED
UPDATED, UNCHANGED = StateChangeKind.UPDATED, StateChangeKind.UNCHANGED

TRANSITIONS = [
    pytest.param({}, {"approval": None}, (None, None, ADDED), id="added-none"),
    pytest.param({"approval": None}, {}, (None, None, REMOVED), id="removed-none"),
    pytest.param({}, {"approval": "yes"}, (None, "yes", ADDED), id="added-value"),
    pytest.param({"approval": "yes"}, {}, ("yes", None, REMOVED), id="removed-value"),
    pytest.param({"approval": "yes"}, {"approval": None}, ("yes", None, UPDATED), id="to-none"),
    pytest.param({"approval": None}, {"approval": "yes"}, (None, "yes", UPDATED), id="from-none"),
]


def capture(request: StateCaptureRequest) -> dict[str, Any]:
    return {key: request.after[key] for key in ("approval",) if key in request.after}


async def transition(runtime: XAIRuntime, before: dict, after: dict) -> StateTransition | None:
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        return await runtime.record_state_delta(
            StateDeltaInput(node_id="review", before=before, after=after)
        )


def changes(recorded: StateTransition | None) -> list[tuple[str, Any, Any, Any]]:
    assert recorded is not None
    return [(c.path, c.before, c.after, c.kind) for c in recorded.changes]


@pytest.mark.parametrize(
    "config",
    [
        pytest.param({"capture_state": CaptureMode.FULL}, id="full"),
        pytest.param({}, id="delta"),
        pytest.param(
            {
                "capture_state": CaptureMode.SELECTIVE,
                "capture_fields": frozenset({"approval"}),
            },
            id="selective",
        ),
    ],
)
@pytest.mark.parametrize(("before", "after", "expected"), TRANSITIONS)
async def test_absent_keys_and_none_values_are_different_states(
    config: dict, before: dict, after: dict, expected: tuple
) -> None:
    recorded = await transition(make_runtime(**config), before, after)

    assert changes(recorded) == [("approval", *expected)]
    # The kind survives serialization, so a reader can tell the cases apart.
    assert recorded is not None
    assert StateTransition.model_validate_json(recorded.model_dump_json()) == recorded
    assert f'"kind":"{expected[2].value}"' in recorded.model_dump_json()


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [TRANSITIONS[0], TRANSITIONS[2], TRANSITIONS[4], TRANSITIONS[5]],
)
async def test_custom_capture_tells_absent_keys_from_none(
    before: dict, after: dict, expected: tuple
) -> None:
    runtime = make_runtime(capture_state=CaptureMode.CUSTOM, custom_state_capture=capture)

    assert changes(await transition(runtime, before, after)) == [("approval", *expected)]


async def test_an_unchanged_none_is_recorded_only_by_full_capture() -> None:
    state = {"approval": None}

    assert await transition(make_runtime(), state, state) is None
    full = await transition(make_runtime(capture_state=CaptureMode.FULL), state, state)
    assert changes(full) == [("approval", None, None, UNCHANGED)]


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [
        ({}, {"password": None}, ADDED),
        ({"password": None}, {}, REMOVED),
        ({"password": None}, {"password": "hunter2"}, None),
    ],
)
async def test_credential_keys_reveal_only_whether_they_appeared_or_went(
    before: dict, after: dict, kind: StateChangeKind | None
) -> None:
    full = await transition(make_runtime(capture_state=CaptureMode.FULL), before, after)

    assert changes(full) == [("password", REDACTED, REDACTED, kind)]
    assert full is not None
    assert "hunter2" not in full.model_dump_json()
    for config in ({}, {"capture_state": CaptureMode.SELECTIVE, "capture_fields": {"password"}}):
        assert await transition(make_runtime(**config), before, after) is None


# Memory ----------------------------------------------------------------------


def memory_input() -> MemoryInput:
    return MemoryInput(memory_id="profile", operation=MemoryOperation.READ, namespace="users")


def assert_consistent(run: Any, count: int) -> None:
    kept = [item.id for item in run.artifacts if isinstance(item, MemoryReference)]
    assert kept == [item.id for item in run.execution.memory]
    assert len(kept) == len(set(kept)) == count


async def test_memory_is_kept_on_the_run_delivered_and_stored() -> None:
    plugin = RecordingPlugin()
    runtime = make_runtime(plugin)
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        reference = await runtime.record_memory(memory_input())
    await runtime.finish_run(FinishRunRequest(run=run))

    assert_consistent(run, 1)
    assert plugin.artifacts == [reference]
    (execution,) = [item for item in await stored(runtime) if hasattr(item, "memory")]
    assert [item.id for item in execution.memory] == [reference.id]
    assert runtime.errors == ()


@pytest.mark.parametrize("mode", list(FailureMode))
async def test_a_failed_plugin_never_splits_memory_from_the_execution(mode: FailureMode) -> None:
    runtime = make_runtime(RecordingPlugin(fail=True), failure_mode=mode)
    run = await runtime.start_run(StartRunRequest())

    with runtime.activate_run(run):
        if mode is FailureMode.FAIL_OPEN:
            await runtime.record_memory(memory_input())
        else:
            with pytest.raises(XAIInstrumentationError):
                await runtime.record_memory(memory_input())
        assert_consistent(run, 1)
        assert isinstance(runtime.errors[-1], ValueError)

        # A retry records a second, distinct read; neither list duplicates a reference.
        if mode is FailureMode.FAIL_OPEN:
            await runtime.record_memory(memory_input())
        else:
            with pytest.raises(XAIInstrumentationError):
                await runtime.record_memory(memory_input())
    assert_consistent(run, 2)
    assert len(runtime.errors) == 2


@pytest.mark.parametrize("mode", [FailureMode.FAIL_OPEN, FailureMode.FAIL_CLOSED])
async def test_a_failed_store_after_finishing_keeps_memory_consistent(mode: FailureMode) -> None:
    runtime = make_runtime(RecordingPlugin(), failure_mode=mode)
    run = await runtime.start_run(StartRunRequest())
    await runtime.finish_run(FinishRunRequest(run=run))
    runtime.register(FailingStore())

    with runtime.activate_run(run):
        if mode is FailureMode.FAIL_OPEN:
            await runtime.record_memory(memory_input())
        else:
            with pytest.raises(XAIInstrumentationError):
                await runtime.record_memory(memory_input())

    assert_consistent(run, 1)
    assert isinstance(runtime.errors[-1], OSError)


async def test_cancelled_memory_delivery_keeps_the_run_consistent_and_deletable() -> None:
    gate = Gate()
    plugin = GatedPlugin(gate)
    runtime = make_runtime(plugin)
    run = await runtime.start_run(StartRunRequest())
    gate.armed = True
    with runtime.activate_run(run):
        recording = asyncio.create_task(runtime.record_memory(memory_input()))
    await gate.held.wait()

    recording.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recording

    assert_consistent(run, 1)
    assert plugin.artifacts == []
    assert run._operations == 0
    await runtime.finish_run(FinishRunRequest(run=run))
    stored_memory = [item for item in await stored(runtime) if hasattr(item, "memory")]
    assert [item.id for item in stored_memory[-1].memory] == [run.execution.memory[0].id]
    assert (await runtime.delete_run(DeleteRunRequest(context=run.execution.context))).complete
