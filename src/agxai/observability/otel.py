"""OpenTelemetry observability adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .base import (
    ObservabilityAdapter,
    ObservabilityAdapterConfig,
    correlation_fields,
    optional_import,
)

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import Tracer

    from ..core.models import CanonicalEvent

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _nanoseconds(moment: datetime) -> int:
    return (moment - _EPOCH) // _MICROSECOND * 1_000


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenTelemetryObservabilityConfig(ObservabilityAdapterConfig):
    """Configuration of an `OpenTelemetryObservability`, and its only constructor argument.

    Choose at most one tracer source: a ``tracer``, or a ``tracer_provider``
    (optionally with a ``tracer_name``). With neither, the global tracer
    provider is used and never flushed or shut down by the adapter.

    Raises:
        ValueError: If ``tracer`` is combined with ``tracer_provider`` or
            ``tracer_name``, ``owns_provider`` is set without a
            ``tracer_provider``, ``tracer_name`` is empty, or the inherited
            ``deduplication_window`` is invalid.
        TypeError: If ``owns_provider`` is not a ``bool``.
    """

    tracer: Tracer | None = None
    """A ready tracer; the adapter neither flushes nor shuts anything down."""
    tracer_provider: TracerProvider | None = None
    """An SDK provider: the adapter obtains its tracer and flushes it on `flush`."""
    tracer_name: str | None = None
    """The instrumentation scope name of the obtained tracer; ``"agxai"`` when unset."""
    owns_provider: bool = False
    """Whether `OpenTelemetryObservability.close` shuts ``tracer_provider`` down."""

    def __post_init__(self) -> None:
        super(OpenTelemetryObservabilityConfig, self).__post_init__()
        if not isinstance(self.owns_provider, bool):
            raise TypeError("owns_provider must be a bool")
        if self.tracer is not None and self.tracer_provider is not None:
            raise ValueError("pass either tracer or tracer_provider, not both")
        if self.tracer is not None and self.tracer_name is not None:
            raise ValueError("tracer_name applies only to an obtained tracer, not to tracer")
        if self.tracer_name is not None and (
            not isinstance(self.tracer_name, str) or not self.tracer_name
        ):
            raise ValueError("tracer_name must be a non-empty string")
        if self.owns_provider and self.tracer_provider is None:
            raise ValueError("owns_provider requires a tracer_provider")


class OpenTelemetryObservability(ObservabilityAdapter):
    """Emit each canonical event as an OpenTelemetry span.

    Each event becomes a zero-duration span named after its event type and
    stamped with the event's timestamp, created with ``tracer.start_span`` so
    the current span context is never changed. Span attributes are the
    `correlation_fields` plus ``xai.payload``, the event's canonical JSON. The
    span's parent is whatever span is current when the event is recorded.

    Configure it with an `OpenTelemetryObservabilityConfig`: a
    ``tracer_provider`` (an SDK ``TracerProvider``) lets the adapter obtain its
    tracer and flush the provider on `flush`; ``owns_provider=True`` also shuts
    the provider down on `close`. Without a tracer source, the global tracer
    provider is used and never flushed or shut down by the adapter.
    """

    def __init__(self, config: OpenTelemetryObservabilityConfig | None = None) -> None:
        config = config or OpenTelemetryObservabilityConfig()
        super().__init__(config)
        name = config.tracer_name or "agxai"
        tracer = config.tracer
        if tracer is None:
            tracer = (
                config.tracer_provider.get_tracer(name)
                if config.tracer_provider is not None
                else optional_import("opentelemetry.trace", "otel").get_tracer(name)
            )
        self.tracer: Tracer = tracer
        self.tracer_provider = config.tracer_provider
        self.owns_provider = config.owns_provider

    async def _emit(self, event: CanonicalEvent) -> None:
        attributes: dict[str, str] = correlation_fields(event)
        attributes["xai.payload"] = event.model_dump_json()
        timestamp = _nanoseconds(event.timestamp)
        span = self.tracer.start_span(event.event_type, attributes=attributes, start_time=timestamp)
        span.end(end_time=timestamp)

    async def _flush(self) -> None:
        if (
            self.tracer_provider is not None
            and await asyncio.to_thread(self.tracer_provider.force_flush) is False
        ):
            raise TimeoutError("OpenTelemetry provider did not flush")

    async def _close(self) -> None:
        if self.owns_provider and self.tracer_provider is not None:
            await asyncio.to_thread(self.tracer_provider.shutdown)
