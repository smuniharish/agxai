# Langfuse

`LangfuseObservability` records each `agxai` event as a
[Langfuse](https://langfuse.com) observation, grouped into one trace per run.
It requires the Langfuse Python SDK v5.

```bash
pip install "agxai[langfuse]"
```

```python
from agxai import LangfuseObservability, ObservabilityProvider

runtime.register(LangfuseObservability())
```

Without a `client`, the adapter uses `langfuse.get_client()`, which reads
`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` from the
environment. To reuse a configured client, pass it in the configuration:

```python
from agxai import LangfuseObservabilityConfig

runtime.register(LangfuseObservability(LangfuseObservabilityConfig(client=langfuse_client)))
```

## What appears in Langfuse

Each event becomes an event observation:

| Observation field | Value |
| --- | --- |
| Name | The event type, such as `node.execution` or `tool.execution` |
| Input | The canonical event JSON |
| Metadata | The `xai.*` correlation fields |
| Trace | One trace per run (see below) |

By default the trace ID is the run ID in Langfuse's 32-character hex form
(`run_id.hex`). To place the events in an existing Langfuse trace instead, pass
that trace's ID as the call's `trace_id`:

```python
await graph.ainvoke(payload, {"metadata": {"trace_id": langfuse_trace_id}})
```

A `trace_id` that is not a valid 32-character hex ID is kept as a correlation
attribute, and the run ID groups the events.

## Lifecycle

`await runtime.flush()` flushes the Langfuse client. The SDK's `get_client()`
can return shared process-wide resources, so the adapter borrows clients by
default and does not shut them down. Set `owns_client=True` (together with
`client`) only when your
application is responsible for shutting down the client and any resources it
shares; in that case `await runtime.close()` calls its `shutdown()`.

## Overhead

The Langfuse client batches exports, avoiding a network round trip for each
event. In the [benchmark run](../benchmarks.md#emit-latency) with Langfuse
5.3.0, an event held the loop for about 0.25 ms at the median and 0.47 ms at
p95. Measure your own environment
with `scripts/benchmark_overhead.py`; see
[Testing](../development/testing.md#measuring-overhead).
