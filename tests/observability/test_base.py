import asyncio
import gc
import threading
from concurrent.futures import Future
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agxai.core import ExecutionStartedEvent
from agxai.core._operations import wait_for_shared_future
from agxai.observability import (
    AdapterClosedError,
    NoOpObservability,
    ObservabilityAdapter,
    ObservabilityAdapterConfig,
    ObservabilityAdapterError,
    OptionalDependencyError,
    correlation_fields,
    event_payload,
)
from agxai.observability.base import optional_import
from tests.helpers import context


def event(**overrides) -> ExecutionStartedEvent:
    return ExecutionStartedEvent(context=context(**overrides), sequence=0)


class Collecting(ObservabilityAdapter):
    def __init__(
        self,
        config: ObservabilityAdapterConfig | None = None,
        *,
        fail_times: int = 0,
        error: Exception | None = None,
    ) -> None:
        super().__init__(config)
        self.sent: list[object] = []
        self.fail_times = fail_times
        self.error = error or ConnectionError("down")

    async def _emit(self, event) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise self.error
        self.sent.append(event.id)


async def test_duplicates_within_the_window_are_dropped() -> None:
    adapter = Collecting(ObservabilityAdapterConfig(deduplication_window=2))
    first, second, third = event(), event(), event()

    for item in (first, first, second, third, first):
        await adapter.emit(item)

    assert adapter.sent == [first.id, second.id, third.id, first.id]
    assert len(adapter._seen) == 2


async def test_deduplication_does_not_cross_tenant_or_run_boundaries() -> None:
    adapter = Collecting()
    first = event()
    other_tenant = first.model_copy(
        update={"context": first.context.model_copy(update={"tenant_id": "other"})}
    )
    other_run = first.model_copy(
        update={"context": first.context.model_copy(update={"run_id": uuid4()})}
    )

    await adapter.emit(first)
    await adapter.emit(other_tenant)
    await adapter.emit(other_run)

    assert adapter.sent == [first.id, first.id, first.id]


async def test_inflight_event_remains_claimed_when_dedupe_window_evicts_other_events() -> None:
    first = event()

    class Blocking(Collecting):
        def __init__(self) -> None:
            super().__init__(ObservabilityAdapterConfig(deduplication_window=1))
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.count = 0

        async def _emit(self, event) -> None:
            if event.id == first.id:
                self.count += 1
                if self.count == 1:
                    self.started.set()
                    await self.release.wait()
            await super()._emit(event)

    adapter = Blocking()
    original = asyncio.create_task(adapter.emit(first))
    await adapter.started.wait()
    await adapter.emit(event())
    duplicate = asyncio.create_task(adapter.emit(first))
    await asyncio.sleep(0)
    adapter.release.set()
    await asyncio.gather(original, duplicate)

    assert adapter.count == 1


async def test_concurrent_duplicate_observes_failed_first_emission_and_can_retry() -> None:
    class BlockingFailure(Collecting):
        def __init__(self) -> None:
            super().__init__(fail_times=1)
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            await super()._emit(event)

    adapter = BlockingFailure()
    item = event()
    first = asyncio.create_task(adapter.emit(item))
    await adapter.started.wait()
    duplicate = asyncio.create_task(adapter.emit(item))
    await asyncio.sleep(0)
    adapter.release.set()

    results = await asyncio.gather(first, duplicate, return_exceptions=True)

    assert all(isinstance(result, ObservabilityAdapterError) for result in results)
    await adapter.emit(item)
    assert adapter.sent == [item.id]


async def test_cancelled_duplicate_does_not_cancel_delivery_or_lose_its_failure(
    monkeypatch,
) -> None:
    class BlockingFailure(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            raise RuntimeError("delivery failed")

    adapter = BlockingFailure()
    item = event()
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled = []
    wrapped = []
    wrap_future = asyncio.wrap_future

    def track_future(*args, **kwargs):
        future = wrap_future(*args, **kwargs)
        wrapped.append(future)
        return future

    monkeypatch.setattr(asyncio, "wrap_future", track_future)
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    async def exercise() -> None:
        first = asyncio.create_task(adapter.emit(item))
        await adapter.started.wait()
        duplicate = asyncio.create_task(adapter.emit(item))
        await asyncio.sleep(0)
        duplicate.cancel()
        with pytest.raises(asyncio.CancelledError):
            await duplicate
        adapter.release.set()
        with pytest.raises(ObservabilityAdapterError):
            await first

    try:
        await exercise()
        for _ in range(10):
            if wrapped[0].done():
                break
            await asyncio.sleep(0)
        assert wrapped[0].done()
        await asyncio.sleep(0)
        wrapped.clear()
        gc.collect()
        await asyncio.sleep(0)
        assert not unhandled
    finally:
        loop.set_exception_handler(previous_handler)


async def test_concurrent_duplicate_waits_across_event_loops(monkeypatch) -> None:
    class BlockingFailure(Collecting):
        def __init__(self) -> None:
            super().__init__(fail_times=1)
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            await super()._emit(event)

    adapter = BlockingFailure()
    item = event()
    subscribed = threading.Event()
    wrap_future = asyncio.wrap_future

    def track_future(*args, **kwargs):
        future = wrap_future(*args, **kwargs)
        subscribed.set()
        return future

    monkeypatch.setattr(asyncio, "wrap_future", track_future)
    first = asyncio.create_task(adapter.emit(item))
    await adapter.started.wait()
    duplicate = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(adapter.emit(item))))
    assert await asyncio.to_thread(subscribed.wait, 2)
    assert not duplicate.done()
    adapter.release.set()
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    assert all(isinstance(result, ObservabilityAdapterError) for result in results)
    await adapter.emit(item)
    assert adapter.sent == [item.id]


async def test_cancelled_original_cancels_waiters_and_allows_retry() -> None:
    class Blocking(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            await super()._emit(event)

    adapter = Blocking()
    item = event()
    first = asyncio.create_task(adapter.emit(item))
    await adapter.started.wait()
    duplicate = asyncio.create_task(adapter.emit(item))
    await asyncio.sleep(0)
    first.cancel()
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    adapter.release.set()
    await adapter.emit(item)
    assert adapter.sent == [item.id]


async def test_reentrant_duplicate_fails_without_deadlocking() -> None:
    class Recursive(Collecting):
        async def _emit(self, event) -> None:
            await self.emit(event)

    with pytest.raises(ObservabilityAdapterError, match="in-flight duplicate"):
        await asyncio.wait_for(Recursive().emit(event()), timeout=1)


async def test_cancelled_close_waiter_does_not_leave_unhandled_failure(monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled = []
    wrapped = []
    wrap_future = asyncio.wrap_future

    def track_future(*args, **kwargs):
        future = wrap_future(*args, **kwargs)
        wrapped.append(future)
        return future

    monkeypatch.setattr(asyncio, "wrap_future", track_future)
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    async def exercise() -> None:
        class BlockingClose(Collecting):
            def __init__(self) -> None:
                super().__init__()
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def _close(self) -> None:
                self.started.set()
                await self.release.wait()
                raise RuntimeError("close failed")

        adapter = BlockingClose()
        owner = asyncio.create_task(adapter.close())
        await adapter.started.wait()
        waiter = asyncio.create_task(adapter.close())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        adapter.release.set()
        with pytest.raises(ObservabilityAdapterError):
            await owner

    try:
        await exercise()
        for _ in range(10):
            if all(future.done() for future in wrapped):
                break
            await asyncio.sleep(0)
        assert all(future.done() for future in wrapped)
        await asyncio.sleep(0)
        wrapped.clear()
        gc.collect()
        await asyncio.sleep(0)
        assert not unhandled
    finally:
        loop.set_exception_handler(previous_handler)


async def test_window_zero_disables_deduplication() -> None:
    adapter = Collecting(ObservabilityAdapterConfig(deduplication_window=0))
    item = event()

    await adapter.emit(item)
    await adapter.emit(item)

    assert adapter.sent == [item.id, item.id]
    with pytest.raises(ValueError, match="deduplication_window"):
        Collecting(ObservabilityAdapterConfig(deduplication_window=-1))


async def test_failed_emits_are_wrapped_and_can_be_retried() -> None:
    adapter = Collecting(fail_times=1)
    item = event()

    with pytest.raises(
        ObservabilityAdapterError, match=r"failed to emit execution\.started"
    ) as raised:
        await adapter.emit(item)
    await adapter.emit(item)

    assert isinstance(raised.value.__cause__, ConnectionError)
    assert adapter.sent == [item.id]


async def test_direct_adapter_emission_sanitizes_without_mutating_the_event() -> None:
    class Capturing(Collecting):
        async def _emit(self, event) -> None:
            self.sent.append(event.model_dump_json())

    adapter = Capturing()
    item = event()
    item = item.model_copy(
        update={
            "context": item.context.model_copy(
                update={"metadata": {"headers": {"authorization": "Bearer OBSERVABILITY_SECRET"}}}
            )
        }
    )

    await adapter.emit(item)

    assert isinstance(adapter.sent[0], str)
    assert "OBSERVABILITY_SECRET" not in adapter.sent[0]
    assert item.context.metadata["headers"] == {"authorization": "Bearer OBSERVABILITY_SECRET"}


async def test_direct_adapter_emission_withholds_cloud_credential_keys() -> None:
    class Capturing(Collecting):
        async def _emit(self, event) -> None:
            self.sent.append(event.model_dump_json())

    adapter = Capturing()
    metadata = {
        "AWS_SECRET_ACCESS_KEY": "OBS-AWS-0401",
        "items": [{"GITHUB_PAT": "OBS-PAT-0402"}],
        "note": "GITHUB_PAT=OBS-PAT-0403",
    }
    item = event()
    item = item.model_copy(
        update={"context": item.context.model_copy(update={"metadata": metadata})}
    )

    await adapter.emit(item)

    dumped = str(adapter.sent[0])
    for secret in ("OBS-AWS-0401", "OBS-PAT-0402", "OBS-PAT-0403"):
        assert secret not in dumped
    assert metadata["AWS_SECRET_ACCESS_KEY"] == "OBS-AWS-0401"


async def test_adapter_errors_and_cancellation_propagate_unwrapped() -> None:
    adapter = Collecting(fail_times=2, error=ObservabilityAdapterError("specific"))
    with pytest.raises(ObservabilityAdapterError, match="specific"):
        await adapter.emit(event())

    class Cancelling(ObservabilityAdapter):
        async def _emit(self, event) -> None:
            raise asyncio.CancelledError

    cancelling = Cancelling()
    item = event()
    with pytest.raises(asyncio.CancelledError):
        await cancelling.emit(item)
    assert not cancelling._seen


async def test_lifecycle_errors_and_closed_state() -> None:
    class Broken(ObservabilityAdapter):
        async def _emit(self, event) -> None: ...

        async def _flush(self) -> None:
            raise OSError("flush")

        async def _close(self) -> None:
            raise OSError("close")

    broken = Broken()
    with pytest.raises(ObservabilityAdapterError, match="failed to flush"):
        await broken.flush()
    with pytest.raises(ObservabilityAdapterError, match="failed to close"):
        await broken.close()
    await broken.close()
    with pytest.raises(AdapterClosedError):
        await broken.emit(event())
    with pytest.raises(AdapterClosedError):
        await broken.flush()

    class Specific(ObservabilityAdapter):
        async def _emit(self, event) -> None: ...

        async def _flush(self) -> None:
            raise ObservabilityAdapterError("flush specific")

        async def _close(self) -> None:
            raise ObservabilityAdapterError("close specific")

    specific = Specific()
    with pytest.raises(ObservabilityAdapterError, match="flush specific"):
        await specific.flush()
    with pytest.raises(ObservabilityAdapterError, match="close specific"):
        await specific.close()


async def test_close_rejects_new_emits_and_drains_inflight_once() -> None:
    class Blocking(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.closed_count = 0

        async def _emit(self, event) -> None:
            self.started.set()
            await self.release.wait()
            assert self.closed_count == 0
            await super()._emit(event)

        async def _close(self) -> None:
            self.closed_count += 1

    adapter = Blocking()
    emission = asyncio.create_task(adapter.emit(event()))
    await adapter.started.wait()
    closers = [asyncio.create_task(adapter.close()) for _ in range(3)]
    await asyncio.sleep(0)
    try:
        assert adapter.closed_count == 0
        with pytest.raises(AdapterClosedError):
            await adapter.emit(event())
    finally:
        adapter.release.set()
    await asyncio.gather(emission, *closers)
    assert adapter.closed_count == 1


async def test_spawned_task_can_close_adapter_after_emission_has_finished() -> None:
    class SpawningAdapter(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.go = asyncio.Event()
            self.closing: asyncio.Task[None] | None = None

        async def _emit(self, event) -> None:
            async def later() -> None:
                await self.go.wait()
                await self.close()

            self.closing = asyncio.create_task(later())
            await super()._emit(event)

    adapter = SpawningAdapter()
    await adapter.emit(event())
    assert adapter.closing is not None
    adapter.go.set()

    await adapter.closing

    with pytest.raises(AdapterClosedError):
        await adapter.emit(event())


async def test_adapter_cannot_close_itself_during_emission() -> None:
    class ReentrantAdapter(Collecting):
        async def _emit(self, event) -> None:
            await self.close()

    adapter = ReentrantAdapter()
    with pytest.raises(ObservabilityAdapterError) as error:
        await asyncio.wait_for(adapter.emit(event()), timeout=1)
    assert isinstance(error.value.__cause__, RuntimeError)
    await adapter.close()


async def test_cancelled_adapter_close_preserves_cleanup_failure_for_other_callers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BlockingFailure(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _close(self) -> None:
            self.started.set()
            await self.release.wait()
            raise OSError("close failed")

    adapter = BlockingFailure()
    owner = asyncio.create_task(adapter.close())
    await adapter.started.wait()
    waiter = asyncio.create_task(adapter.close())
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    adapter.release.set()

    with pytest.raises(asyncio.CancelledError):
        await owner
    with pytest.raises(ObservabilityAdapterError, match="failed to close"):
        await waiter
    assert "Adapter cleanup failed during cancellation" in caplog.text


async def test_noop_provider_has_the_full_lifecycle() -> None:
    provider = NoOpObservability()

    await provider.emit(event())
    await provider.flush()
    await provider.close()
    await provider.close()

    with pytest.raises(AdapterClosedError):
        await provider.emit(event())


def test_correlation_fields_include_only_present_identifiers() -> None:
    minimal = event()
    full = event(thread_id="thread", trace_id="trace", checkpoint_id="cp")
    base = {
        "xai.event_type": "execution.started",
        "xai.application_id": "app",
        "xai.tenant_id": "tenant",
        "xai.graph_id": "graph",
    }

    assert correlation_fields(minimal) == {
        **base,
        "xai.event_id": str(minimal.id),
        "xai.run_id": str(minimal.context.run_id),
    }
    assert correlation_fields(full) == {
        **base,
        "xai.event_id": str(full.id),
        "xai.run_id": str(full.context.run_id),
        "xai.thread_id": "thread",
        "xai.trace_id": "trace",
        "xai.checkpoint_id": "cp",
    }
    assert event_payload(minimal)["event_type"] == "execution.started"


def test_optional_import_names_the_missing_extra() -> None:
    assert optional_import("json", "json").dumps({}) == "{}"
    with pytest.raises(OptionalDependencyError, match=r"pip install 'agxai\[otel\]'"):
        optional_import(f"not_a_module_{uuid4().hex}", "otel")


optional_identifiers = st.none() | st.text(min_size=1, max_size=12)


@given(thread=optional_identifiers, trace=optional_identifiers, checkpoint=optional_identifiers)
def test_correlation_fields_are_strings_naming_only_present_identifiers(
    thread: str | None, trace: str | None, checkpoint: str | None
) -> None:
    item = event(thread_id=thread, trace_id=trace, checkpoint_id=checkpoint)

    fields = correlation_fields(item)

    optional = {"thread_id": thread, "trace_id": trace, "checkpoint_id": checkpoint}
    assert set(fields) == {
        "xai.event_id",
        "xai.event_type",
        "xai.application_id",
        "xai.tenant_id",
        "xai.graph_id",
        "xai.run_id",
    } | {f"xai.{name}" for name, value in optional.items() if value is not None}
    assert all(isinstance(value, str) for value in fields.values())
    assert (fields["xai.event_id"], fields["xai.run_id"]) == (
        str(item.id),
        str(item.context.run_id),
    )


async def test_failed_emit_without_deduplication_is_wrapped_and_retryable() -> None:
    adapter = Collecting(ObservabilityAdapterConfig(deduplication_window=0), fail_times=1)
    item = event()

    with pytest.raises(ObservabilityAdapterError) as raised:
        await adapter.emit(item)
    await adapter.emit(item)

    assert isinstance(raised.value.__cause__, ConnectionError)
    assert adapter.sent == [item.id]


async def test_backend_cancellation_during_close_propagates() -> None:
    class CancellingClose(Collecting):
        async def _close(self) -> None:
            raise asyncio.CancelledError

    adapter = CancellingClose()

    with pytest.raises(asyncio.CancelledError):
        await adapter.close()
    with pytest.raises(AdapterClosedError):
        await adapter.emit(event())


async def test_repeated_cancellation_of_close_still_waits_for_backend_cleanup() -> None:
    class BlockingClose(Collecting):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.closed = False

        async def _close(self) -> None:
            self.started.set()
            await self.release.wait()
            self.closed = True

    adapter = BlockingClose()
    closer = asyncio.create_task(adapter.close())
    await adapter.started.wait()
    for _ in range(2):
        closer.cancel()
        await asyncio.sleep(0)
    assert not closer.done()

    adapter.release.set()

    with pytest.raises(asyncio.CancelledError):
        await closer
    assert adapter.closed


async def test_cancelled_waiter_tolerates_shared_work_being_cancelled() -> None:
    loop = asyncio.get_running_loop()
    errors: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _, details: errors.append(details))
    shared: Future[None] = Future()
    try:
        waiter = asyncio.create_task(wait_for_shared_future(shared))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        shared.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(None)

    assert errors == []
