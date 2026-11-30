"""Context-scoped operation leases and shared lifecycle coordination."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from concurrent.futures import Future

_active: contextvars.ContextVar[tuple[tuple[int, threading.Event], ...]] = contextvars.ContextVar(
    "agxai_active_operations", default=()
)


@contextmanager
def operation_scope(owner: object) -> Generator[None, None, None]:
    """Track an operation without extending its lifetime in inherited contexts."""
    lease = threading.Event()
    lease.set()
    token = _active.set((*_active.get(), (id(owner), lease)))
    try:
        yield
    finally:
        lease.clear()
        _active.reset(token)


def operation_is_active(owner: object) -> bool:
    """Check whether this context still belongs to an active owner operation."""
    return any(identity == id(owner) and lease.is_set() for identity, lease in _active.get())


async def wait_for_shared_future(result: Future[None]) -> None:
    """Wait without allowing a cancelled caller to cancel shared work."""
    waiter = asyncio.wrap_future(result)
    try:
        await asyncio.shield(waiter)
    except asyncio.CancelledError:
        waiter.add_done_callback(_consume_cancelled_waiter)
        raise


def _consume_cancelled_waiter(future: asyncio.Future[None]) -> None:
    if not future.cancelled():
        future.exception()
