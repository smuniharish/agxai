"""Live test that exports real spans to an OpenTelemetry Collector.

Set ``XAI_TEST_OTEL_ENDPOINT`` to an OTLP/HTTP endpoint, for example a local
``otel/opentelemetry-collector`` container listening on ``http://localhost:4318``.
The test builds a real ``TracerProvider`` with an OTLP exporter, sends events
through the adapter, and asserts the exporter delivered them.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from agxai.core import ExecutionStartedEvent
from agxai.observability import OpenTelemetryObservability, OpenTelemetryObservabilityConfig
from tests.helpers import context

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opentelemetry.sdk.trace import ReadableSpan

pytestmark = pytest.mark.live


async def test_otel_adapter_exports_spans_to_a_collector() -> None:
    endpoint = os.getenv("XAI_TEST_OTEL_ENDPOINT")
    if not endpoint:
        pytest.skip("XAI_TEST_OTEL_ENDPOINT is not configured")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult

    deliveries: list[tuple[int, SpanExportResult]] = []

    class ConfirmedExporter(OTLPSpanExporter):
        def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
            result = super().export(spans)
            deliveries.append((len(spans), result))
            return result

    provider = TracerProvider(resource=Resource.create({"service.name": "agxai-live-test"}))
    provider.add_span_processor(
        BatchSpanProcessor(ConfirmedExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    adapter = OpenTelemetryObservability(
        OpenTelemetryObservabilityConfig(tracer_provider=provider, owns_provider=True)
    )
    try:
        for sequence in range(3):
            await adapter.emit(ExecutionStartedEvent(context=context(), sequence=sequence))
        assert provider.force_flush(timeout_millis=10_000) is True
        await adapter.flush()
        assert sum(count for count, result in deliveries if result is SpanExportResult.SUCCESS) == 3
        assert all(result is SpanExportResult.SUCCESS for _, result in deliveries)
    finally:
        await adapter.close()
