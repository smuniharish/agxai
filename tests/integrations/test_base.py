from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Callable
from typing import Any

import pytest

from agxai import (
    Execution,
    ExecutionStatus,
    FailureMode,
    FinishRunRequest,
    FrameworkInstrumentor,
    RecordLookup,
    Run,
    StartRunRequest,
    XAIConfig,
    XAIInstrumentationError,
    XAIRuntime,
)
from agxai.core import ExecutionCompletedEvent, ExecutionFailedEvent
from agxai.core.inputs import DecisionInput
from agxai.storage import InMemoryProvenanceStore


class Instrumentor(FrameworkInstrumentor[Callable[[], str], Callable[[], str]]):
    def instrument(self, target: Callable[[], str]) -> Callable[[], str]:
        def call() -> str:
            with self.capture_sync(StartRunRequest()):
                return target()

        return call


def test_instrumentor_is_abstract() -> None:
    assert FrameworkInstrumentor.__abstractmethods__ == {"instrument"}


async def test_async_capture_activates_and_collects_run() -> None:
    runtime = XAIRuntime()
    instrumentor = Instrumentor(runtime)
    with runtime.collect_runs() as runs:
        request = StartRunRequest(
            context=runtime.context_from_config({"metadata": {"xai_graph_id": "custom"}})
        )
        async with instrumentor.capture(request) as run:
            assert runtime.current_run is run
            assert run.execution.context.graph_id == "custom"
            async with instrumentor.capture(StartRunRequest()) as nested:
                assert nested is run
                await runtime.record_decision(DecisionInput(selected_action="accept"))
            assert runtime.current_run is run
    assert runs == [run]
    assert run.execution.status is ExecutionStatus.COMPLETED
    assert run.decisions[0].selected_action == "accept"
    assert runtime.current_run is None
    await runtime.close()


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize(
    ("error_type", "status"),
    [
        (ValueError, ExecutionStatus.FAILED),
        (asyncio.CancelledError, ExecutionStatus.CANCELLED),
        (KeyboardInterrupt, ExecutionStatus.CANCELLED),
        (GeneratorExit, ExecutionStatus.CANCELLED),
    ],
)
async def test_capture_preserves_errors(
    synchronous: bool, error_type: type[BaseException], status: ExecutionStatus
) -> None:
    runtime = XAIRuntime()
    instrumentor = Instrumentor(runtime)
    error = error_type("stopped")

    async def call() -> None:
        if synchronous:
            with instrumentor.capture_sync(StartRunRequest()):
                raise error
        else:
            async with instrumentor.capture(StartRunRequest()):
                raise error

    with runtime.collect_runs() as runs, pytest.raises(error_type) as caught:
        await call()
    assert caught.value is error
    assert runs[0].execution.status is status
    assert runtime.current_run is None
    await runtime.close()


@pytest.mark.parametrize("inside_loop", [False, True])
def test_sync_capture_and_nested_calls(inside_loop: bool) -> None:
    runtime = XAIRuntime()
    instrumentor = Instrumentor(runtime)

    def target() -> str:
        assert runtime.current_run is not None
        runtime.run_sync(runtime.record_decision(DecisionInput(selected_action="accept")))
        with instrumentor.capture_sync(StartRunRequest()) as nested:
            assert nested is runtime.current_run
        return "unchanged"

    def check() -> None:
        with runtime.collect_runs() as runs:
            assert instrumentor.instrument(target)() == "unchanged"
        assert len(runs) == 1
        assert runs[0].execution.status is ExecutionStatus.COMPLETED
        assert len(runs[0].decisions) == 1
        assert runtime.current_run is None

    async def check_in_loop() -> None:
        check()
        await runtime.close()

    if inside_loop:
        asyncio.run(check_in_loop())
    else:
        check()
        runtime.run_sync(runtime.close())


async def test_activation_restores_previous_run() -> None:
    runtime = XAIRuntime()
    first, second = (
        await runtime.start_run(StartRunRequest()),
        await runtime.start_run(StartRunRequest()),
    )
    with runtime.activate_run(first):
        with runtime.activate_run(second):
            assert runtime.current_run is second
        assert runtime.current_run is first
    assert runtime.current_run is None
    await runtime.finish_run(FinishRunRequest(run=first))
    await runtime.finish_run(FinishRunRequest(run=second))
    await runtime.close()
    with pytest.raises(RuntimeError, match="closed"), runtime.activate_run(first):
        pass


async def test_concurrent_captures_are_isolated() -> None:
    runtime = XAIRuntime()
    instrumentor = Instrumentor(runtime)

    async def call(action: str) -> Run:
        async with instrumentor.capture(StartRunRequest()) as run:
            await asyncio.sleep(0)
            assert runtime.current_run is run
            await runtime.record_decision(DecisionInput(selected_action=action))
            return run

    left, right = await asyncio.gather(call("left"), call("right"))
    assert left is not right
    assert [item.selected_action for item in left.decisions] == ["left"]
    assert [item.selected_action for item in right.decisions] == ["right"]
    await runtime.close()


class TerminalFailingStore(InMemoryProvenanceStore):
    """Accepts a run's start but fails to record how it ended, until repaired."""

    broken = True

    async def write(self, item: Any) -> None:
        ended = isinstance(item, Execution) and item.ended_at is not None
        terminal = ended or isinstance(item, ExecutionCompletedEvent | ExecutionFailedEvent)
        if terminal and self.broken:
            raise OSError("password=FINALIZE-SECRET-41")
        await super().write(item)


async def _captured(instrumentor: Instrumentor, synchronous: bool, error: BaseException) -> None:
    if synchronous:
        with instrumentor.capture_sync(StartRunRequest()):
            raise error
    else:
        async with instrumentor.capture(StartRunRequest()):
            raise error


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("mode", list(FailureMode))
@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ValueError("application failed"), ExecutionStatus.FAILED),
        (asyncio.CancelledError("cancelled by caller"), ExecutionStatus.CANCELLED),
        (KeyboardInterrupt("interrupted"), ExecutionStatus.CANCELLED),
    ],
    ids=["error", "cancelled", "interrupt"],
)
async def test_application_errors_survive_a_failed_finalization(
    synchronous: bool,
    mode: FailureMode,
    error: BaseException,
    status: ExecutionStatus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = XAIRuntime(config=XAIConfig(failure_mode=mode))
    store = TerminalFailingStore()
    runtime.register(store)
    instrumentor = Instrumentor(runtime)
    error.__traceback__ = None

    with (
        caplog.at_level(logging.WARNING),
        runtime.collect_runs() as runs,
        pytest.raises(type(error)) as caught,
    ):
        await _captured(instrumentor, synchronous, error)

    assert caught.value is error
    assert str(caught.value) == str(error)
    # The traceback still ends where the application raised, with nothing chained.
    assert traceback.extract_tb(error.__traceback__)[-1].name == "_captured"
    assert error.__context__ is None
    assert error.__cause__ is None
    assert runtime.current_run is None
    # The store failure is kept once, never as the wrapper that replaced the error.
    assert [type(item) for item in runtime.errors] == [OSError]
    assert "FINALIZE-SECRET-41" not in caplog.text
    # The outcome was not persisted, so the run stays open for a retry.
    (run,) = runs
    assert run.execution.status is ExecutionStatus.RUNNING
    store.broken = False
    cancelled = status is ExecutionStatus.CANCELLED
    await runtime.finish_run(FinishRunRequest(run=run, error=error, cancelled=cancelled))
    assert run.execution.status is status
    lookup = RecordLookup(entity_id=str(run.execution.id), context=run.execution.context)
    stored = await store.get(lookup)
    assert isinstance(stored, Execution)
    assert stored.status is status
    await runtime.close()


@pytest.mark.parametrize("synchronous", [False, True])
async def test_finalization_failures_outside_the_failure_mode_are_kept(
    synchronous: bool, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = XAIRuntime(config=XAIConfig(failure_mode=FailureMode.STRICT))
    instrumentor = Instrumentor(runtime)
    error = ValueError("application failed")

    async def call() -> None:
        if synchronous:
            with instrumentor.capture_sync(StartRunRequest()):
                await runtime.close()
                raise error
        else:
            async with instrumentor.capture(StartRunRequest()):
                await runtime.close()
                raise error

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(ValueError, match="application failed") as caught,
    ):
        await call()

    assert caught.value is error
    assert [type(item) for item in runtime.errors] == [RuntimeError]
    assert "Failed to record the outcome of a failed run: RuntimeError" in caplog.text


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("mode", list(FailureMode))
async def test_successful_calls_follow_the_failure_mode_when_finalization_fails(
    synchronous: bool, mode: FailureMode
) -> None:
    runtime = XAIRuntime(config=XAIConfig(failure_mode=mode))
    runtime.register(TerminalFailingStore())
    instrumentor = Instrumentor(runtime)

    async def call() -> None:
        if synchronous:
            with instrumentor.capture_sync(StartRunRequest()):
                pass
        else:
            async with instrumentor.capture(StartRunRequest()):
                pass

    if mode is FailureMode.FAIL_OPEN:
        await call()
    else:
        with pytest.raises(XAIInstrumentationError):
            await call()
    assert [type(item) for item in runtime.errors] == [OSError]
    await runtime.close()
