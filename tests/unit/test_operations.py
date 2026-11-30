import asyncio
import gc
import threading
from concurrent.futures import Future

import pytest

from agxai.core._operations import wait_for_shared_future, wait_protected


def record_loop_errors() -> list[dict[str, object]]:
    errors: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
    return errors


async def test_wait_protected_returns_after_success() -> None:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(future.set_result, None)

    await wait_protected(future)

    assert future.done()


async def test_wait_protected_raises_the_original_failure() -> None:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(future.set_exception, ValueError("boom"))

    with pytest.raises(ValueError, match="boom"):
        await wait_protected(future)


async def test_cancelled_waiters_do_not_cancel_shared_work() -> None:
    errors = record_loop_errors()
    shared: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    waiters = [asyncio.create_task(wait_protected(shared)) for _ in range(3)]
    await asyncio.sleep(0)

    waiters[0].cancel()
    waiters[1].cancel()
    await asyncio.sleep(0)
    waiters[1].cancel()  # Repeated cancellation of an already-cancelled waiter.
    shared.set_exception(RuntimeError("shared failure"))

    results = await asyncio.gather(*waiters, return_exceptions=True)

    assert not shared.cancelled()
    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], asyncio.CancelledError)
    assert isinstance(results[2], RuntimeError)
    gc.collect()
    await asyncio.sleep(0)
    assert errors == []


async def test_shared_future_from_another_thread_reports_success_and_failure() -> None:
    succeeded: Future[None] = Future()
    failed: Future[None] = Future()

    def complete() -> None:
        succeeded.set_result(None)
        failed.set_exception(OSError("sink unavailable"))

    thread = threading.Thread(target=complete)
    thread.start()
    await wait_for_shared_future(succeeded)
    with pytest.raises(OSError, match="sink unavailable"):
        await wait_for_shared_future(failed)
    thread.join()


async def test_cancelled_shared_future_waiter_leaves_work_running_and_consumes_failure() -> None:
    errors = record_loop_errors()
    shared: Future[None] = Future()
    waiter = asyncio.create_task(wait_for_shared_future(shared))
    other = asyncio.create_task(wait_for_shared_future(shared))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not shared.cancelled()

    threading.Thread(target=shared.set_exception, args=(RuntimeError("late failure"),)).start()
    with pytest.raises(RuntimeError, match="late failure"):
        await other
    await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)

    assert errors == []


def test_shared_future_can_be_awaited_from_several_event_loops() -> None:
    shared: Future[None] = Future()
    outcomes: list[BaseException | None] = []
    started = threading.Barrier(3)

    def wait_in_own_loop() -> None:
        async def wait() -> None:
            started.wait()
            await wait_for_shared_future(shared)

        try:
            asyncio.run(wait())
        except BaseException as exc:
            outcomes.append(exc)
        else:
            outcomes.append(None)

    threads = [threading.Thread(target=wait_in_own_loop) for _ in range(2)]
    for thread in threads:
        thread.start()
    started.wait()
    shared.set_exception(ValueError("from owner loop"))
    for thread in threads:
        thread.join(timeout=5)

    assert len(outcomes) == 2
    assert all(isinstance(outcome, ValueError) for outcome in outcomes)
