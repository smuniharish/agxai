# agxai API at a glance

Read this file for exact signatures, settings, record fields, and enumerations.

Everything below is importable from `agxai` unless a module is named.
Names that start with an underscore are private. Full reference:
<https://agxai.readthedocs.io/en/latest/api/>.

## Contents

- [Runtime](#runtime)
- [Custom frameworks](#custom-frameworks)
- [Recording](#recording)
- [Configuration](#configuration)
- [Callbacks](#callbacks)
- [Instrumented graphs](#instrumented-graphs)
- [Runs](#runs)
- [Records](#records)
- [Enumerations](#enumerations)
- [Capabilities and providers](#capabilities-and-providers)
- [Built-in providers](#built-in-providers)
- [Errors](#errors)

## Runtime

```python
class XAIRuntime:
    def __init__(self, config: XAIConfig | None = None) -> None: ...
```

Every input-bearing public operation accepts one typed request or configuration
object. Lifecycle operations and property accessors do not require request
objects. Framework-mandated callback and protocol signatures retain their
required external contracts. The runtime's application, tenant, and graph IDs and the custom state selector are
`XAIConfig` fields; plugins are added with `runtime.plugins.add(plugin)`.

Instrumentation and runs:

| Member | Purpose |
| --- | --- |
| `instrument(graph) -> InstrumentedGraph` | Wrap a compiled graph or any `Runnable`. Instrumenting twice with the same runtime returns the same wrapper. |
| `collect_runs()` | Context manager yielding a list that receives every `Run` started in the block, including in tasks it spawns. |
| `current_run` | The `Run` of the instrumented call executing the current node, tool, or middleware; `None` outside one. |
| `start_run(StartRunRequest(context=None, continuation_of=None)) -> Run` | Start a run for work that does not go through an instrumented graph. Build `context` with `context_from_config`; `None` starts a new run with the configured IDs. |
| `finish_run(FinishRunRequest(run=run, error=None, cancelled=False, interrupts=(), pending_nodes=()))` | Finish a manually started run; `interrupts` is a sequence of `RunInterrupt(id=..., value=...)`. Idempotent: the first call fixes the outcome, a retry after a failure resumes without duplicating records or events, and a different outcome raises `ValueError`. |
| `run_sync(coroutine)` | Run a coroutine from synchronous code, such as a `record_*` call in a sync node. |
| `context_from_config(config) -> ExecutionContext` | Build context from a mapping with `metadata` / `configurable` sections (LangChain-compatible, no framework required). |
| `activate_run(run)` | Context manager setting `current_run` for recording, restoring the previous context on exit. |

## Custom frameworks

`FrameworkInstrumentor` is covered by the `agxai-extend` skill. `agxai.integrations.langgraph` exports `LangGraphInstrumentor` and `InstrumentedGraph` and requires `agxai[langgraph]`; `XAIRuntime.instrument()` delegates to it.

## Recording

Every method is a coroutine that takes one request model (`record_artifact`
takes the canonical artifact itself), records into
`current_run` (set it with `activate_run(run)` outside an instrumented call),
and returns the immutable record it created. That same object is what the
run's collections (`run.evidence`, `run.decisions`, `run.artifacts`) hold, so no
defensive copy is made or needed. Records cannot be mutated; use
`record.model_copy(update={...})` to get a validated changed copy, which does
not change the run. Only the runtime changes a run. Request models are
deeply immutable Pydantic models that reject unknown fields and non-finite
numbers. Collection fields accept any sequence and store a tuple; nested values
are frozen `DecisionFactorInput`, `RetrievedDocumentInput`, and
`SourceReferenceInput` models; `metadata` and `StateDeltaInput` states accept
any values and are stored as sanitized, read-only JSON (objects are read-only
mappings, arrays are tuples). The runtime generates the record's `id`,
`timestamp`, and `context`, so callers cannot supply them. All request models
are importable from `agxai`.

| Method | Request model fields | Records |
| --- | --- | --- |
| `record_evidence(EvidenceInput)` | `evidence_type`, `summary`, `content_reference`, `source`, `confidence`, `quality`, `metadata` | `Evidence` the application relied on. `source` is a `SourceReferenceInput(source_id, source_type, uri=None)`; `confidence` and `quality` are 0 to 1. |
| `record_decision(DecisionInput)` | `selected_action`, `decision_type`, `candidate_actions`, `evidence_ids`, `provenance_ids`, `factors`, `policy_references`, `confidence`, `uncertainty`, `metadata` | A `Decision`. `factors` is a sequence of `DecisionFactorInput(name, value=None, weight=None, evidence_ids=())`. Non-empty `candidate_actions` must include `selected_action`. |
| `record_provenance(ProvenanceInput)` | `source_id`, `target_id`, `relation`, `metadata` | A `ProvenanceLink`: the target was derived from, supported by, or produced by the source. |
| `record_human_interaction(HumanInteractionInput)` | `interaction_type`, `actor_reference`, `request_reference`, `response_reference`, `metadata` | An approval, rejection, edit, interrupt, or resume. Works after the run finished. |
| `record_memory(MemoryInput)` | `memory_id`, `operation`, `namespace`, `content_reference`, `private=True`, `metadata` | A long-term memory read or write, by reference. |
| `record_tool(ToolExecutionInput)` | `tool_name`, `tool_id`, `status`, `tool_call_id`, `input_reference`, `output_reference`, `latency_ms`, `metadata` | A tool call made outside the graph. Graph tools are captured automatically. |
| `record_retrieval(RetrievalInput)` | `retriever_id`, `documents`, `query_reference`, `reranker`, `metadata` | A retrieval made outside the graph; `documents` are `RetrievedDocumentInput`s. LangChain retrievers are captured automatically. |
| `record_node(NodeExecutionInput)` | `node_id`, `status`, `started_at`, `ended_at`, `attempt`, `parent_node_id`, `metadata` | A node execution, for manual runs. |
| `record_state_delta(StateDeltaInput)` | `node_id`, `before`, `after`, `metadata` | A state change, filtered by the capture mode, for manual runs. |
| `record_checkpoint(CheckpointInput)` | `checkpoint_id`, `parent_checkpoint_id`, `restored`, `metadata` | A checkpoint link, for manual runs or with `capture_checkpoints=False`. |
| `record_artifact(artifact)` | an `AttributionResult`, `Explanation`, or `PolicyDecision` from this run | Keep the sanitized record on the run and deliver it to plugins; the sanitized record is returned. The only method that takes a canonical model: these records are already complete. Raises `TypeError` for evidence, decisions, or memory, which have their own methods. |

Explaining:

| Method | Purpose |
| --- | --- |
| `explain_decision(ExplanationRequest(decision_id=decision.id, audience=Audience.DEVELOPER)) -> Explanation` | Explain the decision as recorded in its run: gather its evidence, attribute, apply the exposure policy, and render. Raises `ValueError` if no live run of this runtime recorded a decision with that ID. |
| `explain(context: ExplanationContext) -> Explanation` | The same for a context you build, for example from stored records. |
| `attribute(context) -> AttributionResult` | Attribution only. |

Providers and lifecycle:

| Member | Purpose |
| --- | --- |
| `config` | The runtime's `XAIConfig`. |
| `plugins` | The `PluginManager`; add a plugin with `runtime.plugins.add(plugin)`. |
| `register(provider)` | Replace the provider of every capability the provider subclasses, for example `runtime.register(MyPolicy())`. |
| `registry` | The `Registry`; `registry.require(ProvenanceStore)` returns the active store. |
| `errors` | The last 100 instrumentation errors, newest last. |
| `delete_run(DeleteRunRequest(context=...)) -> RunDeletionReport` | Delete one finished run from the runtime's handles, the store, and every plugin or observability provider that supports deletion. Reports each place as `COMPLETED`, `UNSUPPORTED`, or `FAILED`; never raises for a sink failure. `report.complete` is true only when every place deleted. Plugin entries carry their registration name in `registration`. New records for the run are refused once deletion begins, and operations already in flight finish and are deleted with it; a plugin calling it for the run it is delivering raises `RuntimeError`. Handles keep only a tombstone `Execution` (IDs, status, times). Tracing backends, backups, and exports are not erased. It does not authenticate or authorize the caller: authorize them for the application, tenant, and run, and build the context from trusted values, before calling it. |
| `flush()` | Flush the observability provider and plugins. |
| `close()` | Flush, then close the store, the observability provider, and plugins. Call it at shutdown. |

## Configuration

`XAIConfig` is immutable. Build a new config and runtime to change it.

| Field | Default | Meaning |
| --- | --- | --- |
| `application_id` | `'application'` | The application every run is recorded under. |
| `tenant_id` | `'default'` | The tenant every run is recorded under. |
| `graph_id` | `'graph'` | The graph ID of runs whose call does not set `xai_graph_id`. |
| `identity_metadata` | `IdentityMetadataMode.REJECT` | What `xai_application_id`/`xai_tenant_id` in call metadata may do: `REJECT` raises `ValueError` for another application or tenant, `IGNORE` uses the configured IDs, `TRUSTED` lets metadata your server builds choose. |
| `capture_state` | `CaptureMode.DELTA` | How much of each node's state change is recorded. |
| `custom_state_capture` | `None` | The `StateSelector` that `CUSTOM` mode requires; see [Callbacks](#callbacks). |
| `capture_fields` | `frozenset()` | State keys recorded in `SELECTIVE` mode. |
| `capture_checkpoints` | `True` | Read checkpointed threads' state to record checkpoints, static breakpoints, and `continuation_of`. |
| `failure_mode` | `FailureMode.FAIL_OPEN` | What an instrumentation failure does. |
| `llm_explanation_enabled` | `False` | Allow a registered `LLMExplanationEngine` to run. |
| `max_concurrency` | `32` | Instrumentation operations in flight at once. |
| `operation_timeout_seconds` | `10.0` | Budget for one operation, including the wait for a slot. |
| `redact_emails` | `False` | Also apply a best-effort e-mail address pattern to captured strings. |
| `redact_phone_numbers` | `False` | Also apply a best-effort phone-number pattern to captured strings. |
| `redaction_patterns` | `()` | Further trusted regular expressions whose matches are redacted. |

Per-call identity comes from the LangChain config. Application and tenant are a
namespace, not authentication: take them from authenticated server-side context
in `XAIConfig`, never from a caller's config.

| Config entry | Becomes |
| --- | --- |
| `metadata["xai_application_id"]`, `["xai_tenant_id"]` | Handled by `identity_metadata`; by default another value than the configured one raises `ValueError` |
| `metadata["xai_graph_id"]` | The run's graph ID |
| `metadata["xai_run_id"]` | The run ID (a UUID string). It must name a new run within the application and tenant: `start_run` raises `ValueError` for an ID in use in this runtime, deleted by it, or found in the store. Never share one between processes. |
| `metadata["trace_id"]` | `ExecutionContext.trace_id` |
| `configurable["thread_id"]`, `["checkpoint_id"]` | `thread_id`, `checkpoint_id` |
| Other metadata | `ExecutionContext.metadata`, redacted |

The graph receives the run ID in its config metadata under
`RUN_ID_METADATA_KEY` (`"agxai_run_id"`).

## Callbacks

A function you give AGXAI receives one immutable request object:

| Callback | Signature | Request |
| --- | --- | --- |
| `StateSelector` | `StateSelector(request: StateCaptureRequest) -> Mapping[str, Any]` | `StateCaptureRequest(*, before, after)`: the node's state before and after it ran, as read-only sanitized JSON. Return the mapping of fields to record. |
| `AttributionRule` | `AttributionRule(request: AttributionRuleRequest) -> float` | `AttributionRuleRequest(*, factor, context)`: the `DecisionFactor` and its `ExplanationContext`. Return a finite real number; anything else raises `TypeError` or `ValueError` naming the factor. |

Pass a `StateSelector` as `XAIConfig(capture_state=CaptureMode.CUSTOM,
custom_state_capture=selector)`, and an `AttributionRule` as a value of
`RuleBasedAttributionConfig(rules={"factor_name": rule})`.

## Instrumented graphs

Create an `InstrumentedGraph` with `runtime.instrument(graph)` or
`LangGraphInstrumentor(runtime).instrument(graph)`; `InstrumentedGraph()` raises
`TypeError`, and its `runtime` is read-only. It returns exactly what the
wrapped graph returns. One run is recorded per top-level call, and per input
for batches:

| Recorded | Not recorded |
| --- | --- |
| `invoke`, `ainvoke`, `stream`, `astream`, `batch`, `abatch`, `batch_as_completed`, `abatch_as_completed`, `astream_events` (v1, v2), `transform`, `atransform` | `stream_events` and `astream_events(version="v3")` (LangGraph's experimental v3 streaming), `astream_log` (deprecated by LangChain) |

Unrecorded calls reach the graph unchanged and count as failed operations:
kept in `runtime.errors` under `FAIL_OPEN`, raised under `FAIL_CLOSED` and
`STRICT`. Calls made inside another instrumented call of the same runtime join
the outer run. Other attributes, such as `get_state` or `update_state`, pass
through; `with_config(...)` returns an instrumented wrapper.

## Runs

`Run` is the handle of one execution. Only the runtime changes it. Records
are immutable, so each property returns the run's own records without copying
them:

| Member | Contents |
| --- | --- |
| `run_id` | The run's UUID |
| `execution` | The run's `Execution` |
| `evidence`, `decisions` | Tuples of the evidence and decisions recorded in the run |
| `artifacts` | Tuple of every semantic record delivered to plugins |

## Records

Every record is a strict, deeply immutable Pydantic model with
`schema_version` `"2.0.0"`: collections are tuples, metadata is a read-only
mapping, and `record.model_copy(update={...})` returns a validated changed copy.
Top-level records have an `id`, a `timestamp`, and a `context`
(`ExecutionContext`: `application_id`, `tenant_id`, `graph_id`, `run_id`,
`thread_id`, `trace_id`, `checkpoint_id`, `metadata`).

| Record | Key fields |
| --- | --- |
| `Execution` | `status`, `started_at`, `ended_at`, `continuation_of`, `nodes`, `state_transitions`, `tools`, `retrievals`, `memory`, `checkpoints`, `human_interactions`, `exceptions` |
| `Evidence` | `evidence_type`, `summary`, `content_reference`, `source`, `confidence`, `quality` |
| `Decision` | `decision_type`, `selected_action`, `candidate_actions`, `factors`, `evidence_ids`, `provenance_ids`, `policy_references`, `confidence`, `uncertainty` |
| `Explanation` | `audience`, `summary`, `reasons`, `supporting_evidence`, `contributing_factors`, `disclosure` |
| `AttributionResult` | `subject_id`, `method`, `contributions`, `normalized`, `confidence` |
| `PolicyDecision` | `policy_id`, `action`, `allowed`, `audience`, `reason`, `allowed_fields`, `denied_fields`, `withhold_related` |
| `ProvenanceLink` | `source_id`, `target_id`, `relation` |

## Enumerations

| Enum | Values |
| --- | --- |
| `Audience` | `DEVELOPER`, `AUDITOR`, `BUSINESS`, `END_USER`; any string is accepted |
| `DecisionType` | `ROUTING`, `CLASSIFICATION`, `TOOL_SELECTION`, `APPROVAL`, `REJECTION`, `ESCALATION`, `HITL`, `FINAL_RESPONSE`, `CUSTOM`; any string is accepted |
| `EvidenceType` | `STATE`, `TOOL_RESULT`, `RETRIEVAL_DOCUMENT`, `MEMORY`, `RULE`, `POLICY`, `MODEL_OUTPUT`, `CUSTOM`; any string is accepted |
| `CaptureMode` | `FULL`, `DELTA`, `SELECTIVE`, `CUSTOM`, `NONE` |
| `FailureMode` | `FAIL_OPEN`, `FAIL_CLOSED`, `STRICT` |
| `IdentityMetadataMode` | `REJECT`, `IGNORE`, `TRUSTED` |
| `ExecutionStatus` | `RUNNING`, `COMPLETED`, `FAILED`, `CANCELLED`, `INTERRUPTED` |
| `HumanInteractionType` | `INTERRUPT`, `APPROVAL`, `REJECTION`, `EDIT`, `RESUME` |
| `PolicyAction` | `CAPTURE`, `EXPOSE` |

## Capabilities and providers

Register a provider with `runtime.register(provider)`. Every capability is an
abstract base class; the provider replaces the provider of every capability it
subclasses, and `register` raises `TypeError` when it subclasses none.

| Capability | Default | Contract |
| --- | --- | --- |
| `ProvenanceStore` | `InMemoryProvenanceStore` | Implement `async write(item)`, `async get(lookup: RecordLookup)`, `query(query: StoreQuery)` (an async iterator), `async parents(lookup: RecordLookup)`, `async children(lookup: RecordLookup)`, `async delete_run(context: ExecutionContext) -> int`; `async lineage(query: LineageQuery)` and `close()` are inherited. Verify with `agxai.testing.ProvenanceStoreContract`. |
| `ObservabilityProvider` | `NoOpObservability` | Implement `async emit(event)`; `flush` and `close` are optional; set `supports_run_deletion = True` and implement `async delete_run(context) -> int` to take part in `XAIRuntime.delete_run`. Built in: `LangfuseObservability`, `OpenTelemetryObservability`; a custom adapter can subclass `ObservabilityAdapter` for de-duplication and lifecycle handling |
| `PolicyProvider` | `DefaultPolicyProvider` | Implement `async evaluate(context: ExplanationContext) -> PolicyDecision`, returning the `EXPOSE` decision for `context.audience` |
| `CapturePolicy` | `DefaultCapturePolicy` | Implement `async evaluate(event: CanonicalEvent) -> PolicyDecision`; `allowed=False` drops the event. |
| `AttributionEngine` | `HybridAttribution` | Implement `async attribute(context) -> AttributionResult`. Also built in: `RuleBasedAttribution`, `EvidenceAttribution` |
| `ExplanationEngine` | `StructuredExplanationEngine` | Implement `async explain(context) -> Explanation`; set `requires_llm = True` if it calls a model. Also built in: `LLMExplanationEngine`, which also needs `XAIConfig.llm_explanation_enabled` set to true |

`XAIPlugin` subclasses, added with `runtime.plugins.add(plugin)`, receive every
evidence, decision, and memory record through `async record(artifact)`;
`flush()` and `close()` are optional hooks. A plugin that persists records sets
`supports_run_deletion = True` and implements `async delete_run(context) -> int`
so that `XAIRuntime.delete_run` can erase them. Each registration has a name
unique within the runtime: the class name, then `-2`, `-3`, ... for further
instances, or one chosen with
`runtime.plugins.add(PluginRegistration(plugin=plugin, name="primary"))`
(duplicate names raise `ValueError`). Deletion reports carry it as
`SinkDeletion.registration`, so two instances of one class are told apart.

An exposure `PolicyDecision` withholds the complete explanation by default
when it restricts a field beyond built-in raw-content/private-memory
restrictions (`withhold_related=True`). The LLM and custom engines are skipped.
Set `withhold_related=False` only to deliberately retain individually
authorized sections. An exposure `PolicyDecision` withholds a section (`reasons`,
`contributing_factors`, or `supporting_evidence`) when `allowed` is false, when
the section is in `denied_fields`, or when `allowed_fields` is non-empty and
does not name it. Each withheld section is announced in `disclosure`.

A `StoreFilter` (see [Built-in providers](#built-in-providers)) queries a
store: `[item async for item in store.query(StoreFilter(...))]`.

## Built-in providers

Each built-in provider takes at most one argument: its configuration object.
Configuration objects are immutable and validate their values when created.

| Name | Signature | Notes |
| --- | --- | --- |
| `InMemoryProvenanceStore` | `InMemoryProvenanceStore()` | Default store; records live for the life of the process |
| `StoreFilter` | `StoreFilter(application_id, tenant_id, run_id=None, item_type=None, limit=100, offset=0)` | Query for `ProvenanceStore.query` |
| `NoOpObservability` | `NoOpObservability()` | Default observability provider |
| `ObservabilityAdapter` | `ObservabilityAdapter(config=None)` | Base class for custom adapters |
| `ObservabilityAdapterConfig` | `ObservabilityAdapterConfig(*, deduplication_window=4096)` | `0` disables duplicate suppression |
| `LangfuseObservability` | `LangfuseObservability(config=None)` | Optional extra `agxai[langfuse]` |
| `LangfuseObservabilityConfig` | `LangfuseObservabilityConfig(*, deduplication_window=4096, client=None, owns_client=False)` | Without `client`, the shared SDK client is used and never closed; `owns_client=True` requires `client` |
| `OpenTelemetryObservability` | `OpenTelemetryObservability(config=None)` | Optional extra `agxai[otel]` |
| `OpenTelemetryObservabilityConfig` | `OpenTelemetryObservabilityConfig(*, deduplication_window=4096, tracer=None, tracer_provider=None, tracer_name=None, owns_provider=False)` | `tracer` excludes `tracer_provider` and `tracer_name`; `owns_provider=True` requires `tracer_provider` |
| `DefaultPolicyProvider` | `DefaultPolicyProvider()` | Default exposure policy |
| `DefaultCapturePolicy` | `DefaultCapturePolicy()` | Default capture policy |
| `HybridAttribution` | `HybridAttribution(config=None)` | Default attribution engine |
| `HybridAttributionConfig` | `HybridAttributionConfig(*, rule_based=None, evidence=None, rule_weight=0.5, evidence_weight=0.5, normalize=True)` | Weights are finite, non-negative, and not both zero |
| `RuleBasedAttribution` | `RuleBasedAttribution(config=None)` | |
| `RuleBasedAttributionConfig` | `RuleBasedAttributionConfig(*, rules={}, normalize=True)` | A rule is a finite constant or an `AttributionRule`; see [Callbacks](#callbacks) |
| `EvidenceAttribution` | `EvidenceAttribution(config=None)` | |
| `EvidenceAttributionConfig` | `EvidenceAttributionConfig(*, normalize=True)` | |
| `StructuredExplanationEngine` | `StructuredExplanationEngine()` | Default explanation engine |
| `LLMExplanationEngine` | `LLMExplanationEngine(config=None)` | |
| `LLMExplanationEngineConfig` | `LLMExplanationEngineConfig(*, model=None, enabled=False, timeout=30.0)` | `enabled=True` requires `model`; `timeout` is a finite number of seconds above zero |

## Errors

| Error | Raised when |
| --- | --- |
| `XAIInstrumentationError` | An operation failed under `FAIL_CLOSED` or `STRICT`, or an explanation could not be produced safely (any mode). |
| `RuntimeError("no active run: ...")` | A `record_*` call ran with no current run. |
| `agxai.observability.OptionalDependencyError` | An adapter's SDK is not installed; the message names the extra. |
