# Configuration

Every setting belongs to one `XAIRuntime`. Nothing is process-global, and the
core never reads environment variables, so two runtimes in one process (one per
tenant, or one per test) cannot affect each other.

```python
from agxai import CaptureMode, FailureMode, XAIConfig, XAIRuntime

runtime = XAIRuntime(
    XAIConfig(
        capture_state=CaptureMode.DELTA,
        failure_mode=FailureMode.FAIL_OPEN,
        max_concurrency=32,
        operation_timeout_seconds=10.0,
        application_id="payments",
        tenant_id="acme-bank",
        graph_id="fraud-review",
    )
)
```

`XAIConfig` is immutable. To change a setting, build a new config and a new
runtime.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `capture_state` | `DELTA` | How much of each node's state change is recorded; see [State capture](#state-capture). |
| `capture_fields` | empty | State keys recorded in `SELECTIVE` mode. |
| `capture_checkpoints` | `True` | For a graph with a checkpointer and a `thread_id`, read the thread's state to record checkpoints, static breakpoints, and `continuation_of`. See [how runs are linked](../guide/how-to/interrupts.md#how-runs-are-linked). |
| `failure_mode` | `FAIL_OPEN` | What an instrumentation failure does; see [Failure modes](#failure-modes). |
| `identity_metadata` | `REJECT` | Whether a call's metadata may set the run's application and tenant; see [Identity of a run](#identity-of-a-run). |
| `llm_explanation_enabled` | `False` | Allows an LLM-backed explanation engine to run. See [LLM-phrased explanations](../guide/how-to/llm-explanations.md). |
| `max_concurrency` | `32` | Instrumentation operations (writes, emits, policy checks, plugin calls) in flight at once, across all threads and event loops. |
| `operation_timeout_seconds` | `10.0` | Async timeout for one operation, including the wait for a concurrency slot. It cannot interrupt work that blocks the event loop; see [Concurrency and timeouts](../architecture/runtime.md#concurrency-and-timeouts). |
| `redact_emails` | `False` | Apply best-effort redaction to email addresses in captured text. |
| `redact_phone_numbers` | `False` | Apply best-effort redaction to phone numbers in captured text. |
| `redaction_patterns` | `()` | Additional trusted regular expressions whose matches are redacted; see [Redaction](../guide/concepts/policies.md#redaction). |

## Identity of a run

Each run is stamped with an `ExecutionContext`. The runtime's `application_id`
and `tenant_id` name the namespace its records are stored, queried, and deleted
in. Take them from authenticated server-side context, never from the caller; a
tenant ID is not proof of identity (see
[Tenant identity is not authentication](../security.md#tenant-identity-is-not-authentication)).
A LangChain config adds per-call graph, run, thread, and trace identifiers:

```python
def runtime_for(tenant_id: str) -> XAIRuntime:
    # tenant_id comes from your verified session or token.
    return XAIRuntime(XAIConfig(application_id="payments", tenant_id=tenant_id))


runtime = runtime_for(session.tenant_id)
graph = runtime.instrument(app)
await graph.ainvoke(
    payload,
    {
        "metadata": {"trace_id": "req-8841"},
        "configurable": {"thread_id": "review-42"},
    },
)
```

| Source | Becomes |
| --- | --- |
| `metadata["xai_application_id"]`, `["xai_tenant_id"]` | Checked against the runtime's IDs; see `identity_metadata` below |
| `metadata["xai_graph_id"]` | The run's graph ID |
| `metadata["xai_run_id"]` (a UUID) | The run ID, to reuse an ID from your own system. Otherwise a random UUID. It must name a new run; see [Run IDs are unique](#run-ids-are-unique). |
| `metadata["trace_id"]` | `trace_id`, for correlation with tracing tools |
| `configurable["thread_id"]`, `["checkpoint_id"]` | `thread_id` and `checkpoint_id` |
| Other metadata keys | `ExecutionContext.metadata`, after [redaction](../guide/concepts/policies.md#redaction) |

`identity_metadata` decides what `xai_application_id` and `xai_tenant_id` do:

| Mode | Metadata naming another application or tenant |
| --- | --- |
| `REJECT` (default) | `ValueError` before the run starts or the graph runs. Metadata naming the configured IDs is accepted. |
| `IGNORE` | Ignored; the run uses the configured IDs. |
| `TRUSTED` | Sets the run's application and tenant. |

`TRUSTED` is for one internal service that records runs for several tenants and
builds the metadata itself from authenticated context. Never use it where a
caller's config reaches the graph:

```python
# Trusted internal use only: the metadata is built by this service,
# not received from a client.
runtime = XAIRuntime(
    XAIConfig(application_id="payments", identity_metadata=IdentityMetadataMode.TRUSTED)
)
graph = runtime.instrument(app)
await graph.ainvoke(payload, {"metadata": {"xai_tenant_id": job.verified_tenant_id}})
```

Instrumented calls add the run ID to the metadata the graph receives, under
`RUN_ID_METADATA_KEY` (`"agxai_run_id"`), so nodes can read it and
LangGraph stores it with each checkpoint. It is not copied into
`ExecutionContext.metadata`.

### Run IDs are unique

A run ID names one run within its application and tenant. The graph ID does not
make it distinct: records are stored, queried, and deleted by application,
tenant, and run ID. `start_run` raises `ValueError` when the ID is already in
use:

- by a run this runtime started that your code or an instrumented graph still
  references, finished or not;
- by a run this runtime deleted; or
- by records already in the registered store, when the store can be queried for
  the run.

Two concurrent starts with the same ID in one runtime are serialized: one
succeeds and the other raises. A resumed, retried, or replayed graph call is a
new run with its own ID that names the earlier one in `continuation_of`, so do
not pass the earlier run's `xai_run_id` again.

The store check is a query, not a reservation. Two runtimes, or two processes,
that start the same ID at the same moment can both succeed, and a store that
cannot be queried is not checked. Generate run IDs as random UUIDs, or make
your own system's IDs unique per application and tenant, when several runtimes
share a store.

## State capture

Instrumented graphs record each node's state change as a `StateTransition`. The
capture mode decides which keys are recorded. Below, one transition is recorded
in every mode: `risk_score` changes, `api_key` changes, and `amount` and
`segment` do not.

```python
before = {
    "amount": 9200.0,
    "risk_score": None,
    "api_key": "sk-live-1",
    "segment": "retail",
}
after = {
    "amount": 9200.0,
    "risk_score": 0.91,
    "api_key": "sk-live-2",
    "segment": "retail",
}
```

| Mode | Configuration | Recorded `(path, before, after)` |
| --- | --- | --- |
| `DELTA` | default | `('risk_score', None, 0.91)` |
| `FULL` | | `('amount', 9200.0, 9200.0)`, `('risk_score', None, 0.91)`, `('api_key', '[not captured]', '[not captured]')`, `('segment', 'retail', 'retail')` |
| `SELECTIVE` | `capture_fields={"segment", "risk_score"}` | `('risk_score', None, 0.91)` |
| `CUSTOM` | `custom_state_capture=risk_band` | `('risk_band', None, 'high')` |
| `NONE` | | nothing |

- `DELTA` records only changed keys.
- `FULL` records every key, changed or not.
- `SELECTIVE` records the changed keys among `capture_fields`.
- `CUSTOM` records the mapping returned by the `StateSelector` you pass to
  `XAIConfig(capture_state=CaptureMode.CUSTOM, custom_state_capture=...)`;
  `XAIConfig` rejects `CUSTOM` without a selector. The selector is called with one
  `StateCaptureRequest` whose `before` and `after` hold the state before and after
  the node as read-only JSON mappings (arrays are tuples), already sanitized.
  Here `risk_band` returned `{"risk_band": "high"}`.
- `NONE` turns state capture off.

Credential-named keys such as `api_key`, `password`, `authorization`, or
`session_token` never have their values recorded. `FULL` lists them as
`[not captured]`, and the other modes leave them out. Values are converted to
JSON-safe form before storage; see [Redaction](../guide/concepts/policies.md#redaction).

Each change has a `kind`: `added`, `removed`, `updated`, or `unchanged`
(`FULL` only). A key that is absent differs from a key whose value is `None`:
`{}` to `{"approval": None}` is `added`, and `{"approval": None}` to `{}` is
`removed`. The absent side of an added or removed key is shown as `None`, so
read `kind` to tell the two apart.

Captured keys are stored as they are, apart from credential redaction. An
agent's `messages` key holds tool arguments and results, so `DELTA` and `FULL`
record them. Use `SELECTIVE`, `CUSTOM`, or `NONE` to keep such keys out; see
[What can enter the record](../security.md#what-can-enter-the-record).

## Providers

Every capability is an abstract base class with a working default. Replace any
of them with `runtime.register(provider)`, where `provider` is an instance of
your subclass; it replaces the provider of every capability it subclasses:

| Capability | Default | Alternatives |
| --- | --- | --- |
| `ProvenanceStore` | `InMemoryProvenanceStore` | Your subclass of `ProvenanceStore`, such as the [PostgreSQL store example](../examples/postgres-store.md) |
| `ObservabilityProvider` | `NoOpObservability` | [OpenTelemetry](../integrations/opentelemetry.md), [Langfuse](../integrations/langfuse.md) |
| `CapturePolicy` | `DefaultCapturePolicy` (allows every event) | Your own, to drop events |
| `PolicyProvider` | `DefaultPolicyProvider` | Your own, to [scope disclosure](../guide/how-to/disclosure-policies.md) |
| `AttributionEngine` | `HybridAttribution` | `EvidenceAttribution`, `RuleBasedAttribution`, your own |
| `ExplanationEngine` | `StructuredExplanationEngine` | [`LLMExplanationEngine`](../guide/how-to/llm-explanations.md), your own |

`XAIPlugin` subclasses, added with `runtime.plugins.add(plugin)`, receive every
evidence, decision, and memory record as it is created. See
[Extensibility](../architecture/plugins.md).

## Failure modes

An instrumentation operation can fail: a store write raises, an exporter times
out, a policy provider errors. `failure_mode` decides what that means for your
graph:

| Mode | Behavior |
| --- | --- |
| `FAIL_OPEN` | The error is kept in `runtime.errors` (the last 100) and the graph continues. |
| `FAIL_CLOSED` | The error is raised as `XAIInstrumentationError`, including from inside a graph call. |
| `STRICT` | Like `FAIL_CLOSED`; semantic artifacts need a plugin, and execution and provenance records need a store. Provider success does not imply durable persistence. |

A call that cannot be recorded, such as one using LangGraph's experimental v3
streaming protocol, counts as a failed operation too; see
[Supported calls](../integrations/langgraph.md#supported-calls).

Explanations are the exception. `explain` and `explain_decision` raise
`XAIInstrumentationError` in every mode when the policy, attribution, or engine
fails, because a partial or unfiltered explanation is never returned. See
[Configure failure modes](../guide/how-to/failure-modes.md) for real output.

## Credentials

Provider SDKs read their own environment variables:
`LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`/`LANGFUSE_BASE_URL`, the
`OTEL_EXPORTER_OTLP_*` variables of an OTLP exporter you configure, or the
database URL your application passes to its store. `agxai` itself reads no
environment variables and never copies these values into records. Their
presence does not enable anything by itself: a provider is active only after
you register it. `.env.example` lists every variable the examples and live test
suites read, grouped by consumer.
