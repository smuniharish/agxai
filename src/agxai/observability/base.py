"""Shared implementation for canonical-event observability adapters."""

from __future__ import annotations

import asyncio
import logging
import threading
from abc import abstractmethod
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ..core._operations import (
    operation_is_active,
    operation_scope,
    wait_for_shared_future,
    wait_protected,
)
from ..core.contracts import ObservabilityProvider
from ..policy import sanitize_model
from .errors import AdapterClosedError, ObservabilityAdapterError, OptionalDependencyError

if TYPE_CHECKING:
    from uuid import UUID

    from ..core.models import CanonicalEvent

DEFAULT_DEDUPLICATION_WINDOW = 4096
logger = logging.getLogger(__name__)
type _EventKey = tuple[str, str, str, UUID, UUID]


def event_payload(event: CanonicalEvent) -> dict[str, Any]:
    """Serialize a canonical event to JSON-compatible data."""
    return event.model_dump(mode="json")


def correlation_fields(event: CanonicalEvent) -> dict[str, str]:
    """Return the ``xai.*`` identifiers that correlate an event across systems.

    Always includes ``xai.event_id`` (the event's ``id``), ``xai.event_type``,
    ``xai.application_id``, ``xai.tenant_id``, ``xai.graph_id``, and
    ``xai.run_id``; adds ``xai.thread_id``, ``xai.trace_id``, and
    ``xai.checkpoint_id`` when the event's context carries them.
    """
    context = event.context
    fields = {
        "xai.event_id": str(event.id),
        "xai.event_type": event.event_type,
        "xai.application_id": context.application_id,
        "xai.tenant_id": context.tenant_id,
        "xai.graph_id": context.graph_id,
        "xai.run_id": str(context.run_id),
    }
    for name, value in (
        ("thread_id", context.thread_id),
        ("trace_id", context.trace_id),
        ("checkpoint_id", context.checkpoint_id),
    ):
        if value is not None:
            fields[f"xai.{name}"] = value
    return fields


@dataclass(frozen=True, slots=True, kw_only=True)
class ObservabilityAdapterConfig:
    """Settings shared by every `ObservabilityAdapter`, and the base of each adapter's config.

    Built-in adapters extend it (`LangfuseObservabilityConfig`,
    `OpenTelemetryObservabilityConfig`); a custom adapter passes it, or its own
    subclass of it, to ``super().__init__``.

    Raises:
        ValueError: If ``deduplication_window`` is not a non-negative integer.
    """

    deduplication_window: int = DEFAULT_DEDUPLICATION_WINDOW
    """How many recent successful events are remembered to drop duplicates; ``0`` disables it."""

    def __post_init__(self) -> None:
        window = self.deduplication_window
        if isinstance(window, bool) or not isinstance(window, int) or window < 0:
            raise ValueError("deduplication_window must be a non-negative integer")


class ObservabilityAdapter(ObservabilityProvider):
    """Base class adding safe lifecycle handling to an `ObservabilityProvider`.

    Subclasses implement `_emit` (and optionally `_flush`/`_close`). The base
    class rejects use after `close`, wraps backend errors in
    `ObservabilityAdapterError`, and drops duplicate events: an event whose
    scoped identity was emitted within the last ``deduplication_window``
    successful events is skipped (``0`` disables deduplication). In-flight
    claims remain active until completion, and failed emits can be retried.
    Emits are not serialized, so concurrent events reach the backend concurrently.
    """

    def __init__(self, config: ObservabilityAdapterConfig | None = None) -> None:
        self._closed = False
        self._window = (config or ObservabilityAdapterConfig()).deduplication_window
        self._seen: OrderedDict[_EventKey, None] = OrderedDict()
        self._pending: dict[_EventKey, Future[None]] = {}
        self._lock = threading.Lock()
        self._active = 0
        self._drained: Future[None] | None = None
        self._close_result: Future[None] | None = None

    async def emit(self, event: CanonicalEvent) -> None:
        """Send ``event`` once, unless it was already emitted recently."""
        event = sanitize_model(event)
        context = event.context
        key: _EventKey = (
            context.application_id,
            context.tenant_id,
            context.graph_id,
            context.run_id,
            event.id,
        )
        with self._lock:
            self._ensure_open()
            if self._window and key in self._seen:
                return
            if self._window:
                pending = self._pending.get(key)
                owner = pending is None
                if owner:
                    pending = Future()
                    self._pending[key] = pending
            else:
                pending = None
                owner = True
            if owner:
                self._active += 1
        if not owner:
            if operation_is_active(self):
                raise ObservabilityAdapterError(
                    "cannot wait for an in-flight duplicate from an active adapter operation"
                )
            assert pending is not None
            await wait_for_shared_future(pending)
            return
        try:
            with operation_scope(self):
                await self._emit(event)
        except BaseException as exc:
            error: BaseException = exc
            if isinstance(exc, Exception) and not isinstance(exc, ObservabilityAdapterError):
                error = ObservabilityAdapterError(
                    f"{type(self).__name__} failed to emit {event.event_type}"
                )
                error.__cause__ = exc
            with self._lock:
                self._pending.pop(key, None)
            if pending is not None:
                pending.set_exception(error)
            if error is exc:
                raise
            raise error from exc
        else:
            if self._window:
                with self._lock:
                    self._pending.pop(key)
                    self._seen[key] = None
                    if len(self._seen) > self._window:
                        self._seen.popitem(last=False)
                assert pending is not None
                pending.set_result(None)
        finally:
            self._finish_operation()

    async def flush(self) -> None:
        """Deliver any events the backend has buffered."""
        with self._lock:
            self._ensure_open()
            self._active += 1
        try:
            with operation_scope(self):
                await self._flush()
        except ObservabilityAdapterError:
            raise
        except Exception as exc:
            raise ObservabilityAdapterError(f"{type(self).__name__} failed to flush") from exc
        finally:
            self._finish_operation()

    async def close(self) -> None:
        """Drain in-flight operations, then release backend resources once."""
        if operation_is_active(self):
            raise RuntimeError("cannot close an adapter from its active operation")
        with self._lock:
            result = self._close_result
            owner = result is None
            if owner:
                self._closed = True
                result = Future()
                drained = Future()
                self._close_result = result
                self._drained = drained
                if self._active == 0:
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
                logger.error("Adapter cleanup failed during cancellation: %s", type(error).__name__)
            raise

    async def _finish_close(self, result: Future[None], drained: Future[None]) -> None:
        try:
            await asyncio.wrap_future(drained)
            try:
                await self._close()
            except ObservabilityAdapterError:
                raise
            except Exception as exc:
                raise ObservabilityAdapterError(f"{type(self).__name__} failed to close") from exc
        except BaseException as error:
            result.set_exception(error)
            raise
        else:
            result.set_result(None)

    @abstractmethod
    async def _emit(self, event: CanonicalEvent) -> None:
        """Send one event to the concrete backend."""

    async def _flush(self) -> None:
        """Flush the backend; no-op by default."""

    async def _close(self) -> None:
        """Close the backend; no-op by default."""

    def _finish_operation(self) -> None:
        with self._lock:
            self._active -= 1
            if self._active == 0 and self._drained is not None:
                self._drained.set_result(None)

    def _ensure_open(self) -> None:
        if self._closed:
            raise AdapterClosedError(f"{type(self).__name__} is closed")


def optional_import(module: str, extra: str) -> Any:
    """Import an optional SDK, raising `OptionalDependencyError` naming the extra to install."""
    try:
        return import_module(module)
    except ImportError as exc:
        raise OptionalDependencyError(
            f"this adapter requires the {extra!r} extra: pip install 'agxai[{extra}]'"
        ) from exc
