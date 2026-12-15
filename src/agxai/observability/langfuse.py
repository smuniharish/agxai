"""Langfuse (SDK v5) observability adapter."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .base import (
    ObservabilityAdapter,
    ObservabilityAdapterConfig,
    correlation_fields,
    event_payload,
    optional_import,
)

if TYPE_CHECKING:
    from langfuse import Langfuse
    from langfuse.types import TraceContext

    from ..core.models import CanonicalEvent, ExecutionContext

_TRACE_ID = re.compile(r"[0-9a-f]{32}")


def langfuse_trace_context(context: ExecutionContext) -> TraceContext:
    """Return the Langfuse ``trace_context`` for an execution context.

    A ``trace_id`` that is already a valid Langfuse trace ID (32 lowercase hex
    characters) is used as-is, so the events join that existing trace.
    Otherwise every event of a run is grouped under ``run_id.hex``.
    """
    trace_id = context.trace_id
    if trace_id is not None and _TRACE_ID.fullmatch(trace_id):
        return {"trace_id": trace_id}
    return {"trace_id": context.run_id.hex}


@dataclass(frozen=True, slots=True, kw_only=True)
class LangfuseObservabilityConfig(ObservabilityAdapterConfig):
    """Configuration of a `LangfuseObservability`, and its only constructor argument.

    Raises:
        ValueError: If ``owns_client`` is set without an injected ``client``,
            or the inherited ``deduplication_window`` is invalid.
        TypeError: If ``owns_client`` is not a ``bool``.
    """

    client: Langfuse | None = None
    """The Langfuse client; defaults to the SDK's shared ``langfuse.get_client()``."""
    owns_client: bool = False
    """Whether `LangfuseObservability.close` shuts ``client`` down."""

    def __post_init__(self) -> None:
        super(LangfuseObservabilityConfig, self).__post_init__()
        if not isinstance(self.owns_client, bool):
            raise TypeError("owns_client must be a bool")
        if self.owns_client and self.client is None:
            # The shared SDK client belongs to the process, never to one adapter.
            raise ValueError("owns_client requires an injected client")


class LangfuseObservability(ObservabilityAdapter):
    """Emit each canonical event as a Langfuse event observation.

    The event type is the observation name, the canonical JSON payload is its
    ``input``, and the `correlation_fields` are its ``metadata``. All events of
    one run share one Langfuse trace (see `langfuse_trace_context`). The client
    batches and exports observations in the background. Without an injected
    client the adapter uses the SDK's shared ``langfuse.get_client()``. Clients
    are borrowed by default; set ``owns_client=True`` on an injected client
    only when the adapter should shut that client down on `close`. The shared
    SDK client is never shut down by the adapter.
    """

    def __init__(self, config: LangfuseObservabilityConfig | None = None) -> None:
        config = config or LangfuseObservabilityConfig()
        super().__init__(config)
        self._owns_client = config.owns_client
        self.client: Langfuse = (
            config.client
            if config.client is not None
            else optional_import("langfuse", "langfuse").get_client()
        )

    async def _emit(self, event: CanonicalEvent) -> None:
        self.client.create_event(
            name=event.event_type,
            trace_context=langfuse_trace_context(event.context),
            input=event_payload(event),
            metadata=correlation_fields(event),
        )

    async def _flush(self) -> None:
        await asyncio.to_thread(self.client.flush)

    async def _close(self) -> None:
        if self._owns_client:
            await asyncio.to_thread(self.client.shutdown)
