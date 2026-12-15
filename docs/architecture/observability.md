# Observability

The bundled adapter base validates and credential-minimizes a copy of every
event, including events emitted directly rather than through a runtime. A
runtime additionally applies its configured email, phone, and custom-pattern
redaction before delivery. These deterministic rules are not comprehensive
PII detection; custom `ObservabilityProvider` implementations are trusted to
preserve the same boundary.

A duplicate of an event whose delivery is still in progress reports that
delivery's outcome rather than an early success. If the delivery fails, the
event can be emitted again.

An `ObservabilityProvider` receives every canonical event that the capture
policy allows and forwards it to a tracing backend. One provider is active per
runtime. The default, `NoOpObservability`, discards events.

![How canonical events reach each backend](../assets/diagrams/observability-boundary.png)

## Adapter guarantees

The bundled adapters share the `ObservabilityAdapter` base class, which
provides the same guarantees for every backend:

| Guarantee | Mechanism |
| --- | --- |
| At most once per event | Events are deduplicated by their `id` over a bounded window of recent events, sized by `ObservabilityAdapterConfig.deduplication_window`. A failed emit is forgotten, so the same event can be retried. |
| Non-blocking | SDK calls that may block on network I/O, such as flush and shutdown, do not block the event loop. Event submission uses each SDK's background batching. |
| Consistent errors | Backend failures are raised as `ObservabilityAdapterError` with the cause chained, and handled by the runtime's failure mode. |
| Clear lifecycle | `close()` is idempotent. Emitting or flushing after it raises `AdapterClosedError`. A client or provider the adapter created is closed with it; one you passed in is left open. |
| Optional dependencies | A missing SDK raises `OptionalDependencyError`, naming the extra to install. |

Events are delivered concurrently, bounded by the runtime's `max_concurrency`;
an adapter does not impose an order across events.

## Correlation fields

Every adapter attaches the same identifiers, as span attributes or metadata,
so events can be joined across systems:

| Field | Always present |
| --- | --- |
| `xai.event_id` (the event's `id`), `xai.event_type` | Yes |
| `xai.application_id`, `xai.tenant_id`, `xai.graph_id`, `xai.run_id` | Yes |
| `xai.thread_id`, `xai.trace_id`, `xai.checkpoint_id` | When the run's context has them |

`correlation_fields(event)` and `event_payload(event)` (the event's JSON) are
public helpers for custom adapters.

## Mapping per backend

| Backend | One run becomes | One event becomes |
| --- | --- | --- |
| [Langfuse](../integrations/langfuse.md) | A trace: your 32-character hex `trace_id`, or the run ID | An event observation with the event JSON as input |
| [OpenTelemetry](../integrations/opentelemetry.md) | Spans under whatever span is current when events are recorded | A zero-duration span with correlation attributes and the event JSON in `xai.payload` |

## Writing an adapter

Subclass `ObservabilityAdapter` and implement `_emit(event)`, and optionally
`_flush()` and `_close()`. Its constructor takes one `ObservabilityAdapterConfig`;
an adapter with settings of its own subclasses that config, as
`OpenTelemetryObservabilityConfig` and `LangfuseObservabilityConfig` do.
Deduplication, lifecycle checks, and error wrapping
come from the base class. To use a backend without those features, subclass
`ObservabilityProvider` directly and implement `emit`; `flush` and `close` are
optional overrides.
