import re
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agxai import FinishRunRequest, StartRunRequest, XAIRuntime
from agxai.core import ExecutionStartedEvent
from agxai.observability import (
    LangfuseObservability,
    LangfuseObservabilityConfig,
    ObservabilityAdapterError,
    OpenTelemetryObservability,
    OpenTelemetryObservabilityConfig,
    langfuse_trace_context,
)
from agxai.observability import langfuse as langfuse_module
from tests.helpers import context

# SDK clients are autospecced against the installed SDK's real signatures.


def calls(method: Any) -> list[dict[str, Any]]:
    return [call.kwargs for call in method.call_args_list]


# --- Langfuse ---------------------------------------------------------------------------


@pytest.fixture
def langfuse_sdk() -> Any:
    return pytest.importorskip("langfuse")


@pytest.fixture
def langfuse_client(langfuse_sdk) -> Any:
    return create_autospec(langfuse_sdk.Langfuse, instance=True)


def test_langfuse_trace_context_joins_valid_traces_and_falls_back_to_the_run() -> None:
    trace = uuid.uuid4().hex
    invalid = context(trace_id="trace-8841")
    plain = context()

    assert langfuse_trace_context(context(trace_id=trace)) == {"trace_id": trace}
    assert langfuse_trace_context(invalid) == {"trace_id": invalid.run_id.hex}
    assert langfuse_trace_context(plain) == {"trace_id": plain.run_id.hex}


async def test_langfuse_adapter_sends_events_and_manages_only_owned_clients(
    monkeypatch, langfuse_sdk, langfuse_client
) -> None:
    adapter = LangfuseObservability(LangfuseObservabilityConfig(client=langfuse_client))
    item = ExecutionStartedEvent(context=context(trace_id="trace-8841"), sequence=0)

    await adapter.emit(item)
    await adapter.flush()
    await adapter.close()

    (sent,) = calls(langfuse_client.create_event)
    assert sent["name"] == "execution.started"
    assert sent["trace_context"] == {"trace_id": item.context.run_id.hex}
    assert sent["input"]["id"] == str(item.id)
    assert sent["metadata"]["xai.event_id"] == str(item.id)
    assert sent["metadata"]["xai.trace_id"] == "trace-8841"
    assert langfuse_client.flush.call_count == 1
    langfuse_client.shutdown.assert_not_called()

    owned_client = create_autospec(langfuse_sdk.Langfuse, instance=True)

    class FakeModule:
        @staticmethod
        def get_client() -> Any:
            return owned_client

    monkeypatch.setattr(langfuse_module, "optional_import", lambda *_: FakeModule)
    shared = LangfuseObservability()
    await shared.flush()
    await shared.close()
    assert (owned_client.flush.call_count, owned_client.shutdown.call_count) == (1, 0)

    owned = LangfuseObservability(
        LangfuseObservabilityConfig(client=owned_client, owns_client=True)
    )
    await owned.close()
    assert (owned_client.flush.call_count, owned_client.shutdown.call_count) == (1, 1)


async def test_langfuse_adapter_with_the_real_sdk_exports_one_trace_per_run() -> None:
    langfuse = pytest.importorskip("langfuse")
    exporter_module = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    exporter = exporter_module.InMemorySpanExporter()
    client = langfuse.Langfuse(
        public_key=f"pk-lf-{uuid.uuid4().hex}",
        secret_key="sk-lf-test",
        host="http://127.0.0.1:9",
        span_exporter=exporter,
    )
    runtime = XAIRuntime()
    runtime.register(LangfuseObservability(LangfuseObservabilityConfig(client=client)))
    run = await runtime.start_run(
        StartRunRequest(context=runtime.context_from_config({"metadata": {"trace_id": "not-hex"}}))
    )
    await runtime.finish_run(FinishRunRequest(run=run))
    await runtime.flush()

    spans = exporter.get_finished_spans()
    assert runtime.errors == ()
    assert [span.name for span in spans] == ["execution.started", "execution.completed"]
    assert {format(span.context.trace_id, "032x") for span in spans} == {run.run_id.hex}
    client.shutdown()


# --- OpenTelemetry ------------------------------------------------------------------------


@pytest.fixture
def otel():
    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    exporter_module = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    export = pytest.importorskip("opentelemetry.sdk.trace.export")
    exporter = exporter_module.InMemorySpanExporter()
    provider = sdk.TracerProvider()
    provider.add_span_processor(export.SimpleSpanProcessor(exporter))
    return provider, exporter


async def test_otel_spans_carry_correlation_payload_and_event_time(otel) -> None:
    provider, exporter = otel
    adapter = OpenTelemetryObservability(OpenTelemetryObservabilityConfig(tracer_provider=provider))
    item = ExecutionStartedEvent(
        context=context(trace_id="trace"),
        sequence=0,
        timestamp=datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC),
    )

    await adapter.emit(item)

    (span,) = exporter.get_finished_spans()
    assert span.name == "execution.started"
    assert span.start_time == span.end_time == 1767323045678901000
    assert span.attributes["xai.event_id"] == str(item.id)
    assert span.attributes["xai.trace_id"] == "trace"
    assert '"event_type":"execution.started"' in span.attributes["xai.payload"]


async def test_otel_flushes_any_provider_and_shuts_down_only_owned_ones(otel) -> None:
    provider, _ = otel
    calls: list[str] = []
    provider.force_flush = lambda *a, **k: calls.append("flush") or True
    provider.shutdown = lambda *a, **k: calls.append("shutdown")

    borrowed = OpenTelemetryObservability(
        OpenTelemetryObservabilityConfig(tracer_provider=provider)
    )
    await borrowed.flush()
    await borrowed.close()
    owned = OpenTelemetryObservability(
        OpenTelemetryObservabilityConfig(tracer_provider=provider, owns_provider=True)
    )
    await owned.close()

    assert calls == ["flush", "shutdown"]


async def test_otel_reports_a_failed_force_flush(otel) -> None:
    provider, _ = otel
    provider.force_flush = lambda *a, **k: False
    adapter = OpenTelemetryObservability(OpenTelemetryObservabilityConfig(tracer_provider=provider))

    with pytest.raises(ObservabilityAdapterError, match="failed to flush") as raised:
        await adapter.flush()

    assert isinstance(raised.value.__cause__, TimeoutError)


async def test_otel_defaults_and_validation(otel) -> None:
    provider, _ = otel
    global_tracer = OpenTelemetryObservability()
    await global_tracer.emit(ExecutionStartedEvent(context=context(), sequence=0))
    await global_tracer.flush()
    await global_tracer.close()

    explicit = OpenTelemetryObservability(
        OpenTelemetryObservabilityConfig(tracer=provider.get_tracer("custom"))
    )
    assert explicit.tracer_provider is None
    with pytest.raises(ValueError, match="owns_provider requires a tracer_provider"):
        OpenTelemetryObservability(OpenTelemetryObservabilityConfig(owns_provider=True))


async def test_otel_config_rejects_conflicting_and_invalid_combinations(otel) -> None:
    provider, _ = otel
    tracer = provider.get_tracer("custom")
    cases: list[tuple[dict[str, Any], type[Exception], str]] = [
        ({"tracer": tracer, "tracer_provider": provider}, ValueError, "not both"),
        ({"tracer": tracer, "tracer_name": "x"}, ValueError, "tracer_name applies"),
        ({"tracer_name": ""}, ValueError, "non-empty"),
        ({"owns_provider": 1, "tracer_provider": provider}, TypeError, "owns_provider"),
        ({"deduplication_window": -1}, ValueError, "deduplication_window"),
        ({"deduplication_window": True}, ValueError, "deduplication_window"),
    ]
    for kwargs, error, message in cases:
        with pytest.raises(error, match=message):
            OpenTelemetryObservabilityConfig(**kwargs)
    config = OpenTelemetryObservabilityConfig(tracer_provider=provider, deduplication_window=0)
    with pytest.raises(AttributeError):
        config.owns_provider = True  # type: ignore[misc]
    named = OpenTelemetryObservability(
        OpenTelemetryObservabilityConfig(tracer_provider=provider, tracer_name="custom")
    )
    assert named.tracer_provider is provider


async def test_langfuse_config_never_owns_the_shared_client(langfuse_client) -> None:
    with pytest.raises(ValueError, match="owns_client requires an injected client"):
        LangfuseObservabilityConfig(owns_client=True)
    with pytest.raises(TypeError, match="owns_client"):
        LangfuseObservabilityConfig(
            client=langfuse_client,
            owns_client="yes",  # pyrefly: ignore[bad-argument-type]
        )
    with pytest.raises(ValueError, match="deduplication_window"):
        LangfuseObservabilityConfig(deduplication_window=-1)


@given(trace_id=st.none() | st.text(max_size=40) | st.uuids().map(lambda value: value.hex))
def test_langfuse_trace_ids_are_always_valid_and_reuse_valid_ones(trace_id: str | None) -> None:
    ctx = context(trace_id=trace_id)

    trace = langfuse_trace_context(ctx)["trace_id"]

    assert re.fullmatch(r"[0-9a-f]{32}", trace)
    joins = trace_id is not None and re.fullmatch(r"[0-9a-f]{32}", trace_id) is not None
    assert trace == (trace_id if joins else ctx.run_id.hex)
