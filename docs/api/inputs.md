# Request models

Every input-bearing public operation accepts one typed request or configuration
object. Lifecycle operations and property accessors do not require request
objects. Framework-mandated callback and protocol signatures retain their
required external contracts. Recording methods record into
`runtime.current_run`; outside an instrumented call, make a run current with
`with runtime.activate_run(run):`.

```python
from agxai import DecisionInput, DecisionType

decision = await runtime.record_decision(
    DecisionInput(
        selected_action="HUMAN_REVIEW",
        decision_type=DecisionType.ROUTING,
        candidate_actions=["AUTO_APPROVE", "HUMAN_REVIEW"],
        evidence_ids=[score.id],
        confidence=0.93,
    )
)
```

A request model holds only what the caller knows. The runtime builds the stored
[canonical model](models.md) from it and generates everything else: the `id`,
`timestamp`, `schema_version`, the `ExecutionContext` (application, tenant,
graph, run, thread, trace), and the event sequence number. None of those fields
exist on a request model, so a caller cannot spoof them. The run is selected
by context rather than passed as data, because it is a live runtime handle that
is never validated, serialized, or stored.

Request models are frozen, reject unknown fields, and reject `NaN` and infinite
numbers. Names such as `selected_action` and `tool_name` must be non-empty, and
scores such as `confidence` must be between 0 and 1. Validation uses Pydantic's
default lax mode, so an enum may be passed as its string value. All classes on
this page are importable from `agxai` and `agxai.core`.

## Immutability

A request is deeply immutable: neither it nor any value it holds can change
after construction, and it shares no mutable object with the caller.

- Every field, including those of nested request models, rejects reassignment.
- Collection fields such as `candidate_actions`, `evidence_ids`, `factors`,
  and `documents` are tuples. Any sequence is accepted and copied into a new
  tuple.
- Nested values are frozen request models: `DecisionFactorInput`,
  `RetrievedDocumentInput`, and `SourceReferenceInput`. The runtime records
  each as the matching canonical model (`DecisionFactor`, `RetrievedDocument`,
  `SourceReference`).
- Free-form data is held as `FrozenJson`, in which JSON objects are read-only
  mappings and arrays are tuples. `metadata` and the `StateDeltaInput` states
  accept any values and are converted, when the request is built, to JSON with
  `sanitize_value`: credential-named keys are redacted and unsupported objects
  become a type-only marker. A factor's `value` must already be JSON.
- `ExplanationRequest` names the decision by `decision_id`, so it holds no
  record that could change.

Reading a field therefore returns tuples and read-only mappings; changing one
raises `TypeError` or `AttributeError`. Serialization returns plain JSON
(dicts and lists), the JSON schema uses objects and arrays, and requests
compare equal, hash, copy, and pickle by value. The guarantee and its limits
are described in [Canonical model](../architecture/canonical-model.md).

## Runs and recorded records

Recorded records are deeply immutable too. `record_*` methods return the record
they recorded, `Run.artifacts`, `Run.evidence`, and `Run.decisions` return
those same records in order, and `Run.execution` returns the run's current
`Execution`. Nothing a
caller or plugin receives can change the run, its stored `Execution`, or a
later explanation: only the runtime changes a run, and a later record produces
a new `Execution` rather than changing one already returned. `explain_decision` explains the decision as it
was recorded in its run, and raises `ValueError` if no live run of the runtime
recorded a decision with that ID.

## One request object per operation

Most operations take a request model from this page. The others still take
exactly one typed object: a configuration model, or an agxai provider,
extension, or capability class whose interface is its schema.

| Operation | Single input | Why |
| --- | --- | --- |
| `XAIRuntime(config)` | `XAIConfig` | The runtime's configuration. |
| Provider and engine constructors | One `...Config` object, optional | For example `HybridAttribution(HybridAttributionConfig(...))`. |
| `FrameworkInstrumentor(runtime)` | `XAIRuntime` | An instrumentor records into one runtime. |
| `record_artifact(artifact)` | `AttributionResult`, `Explanation`, or `PolicyDecision` | The canonical model is already complete; see below. |
| `register(provider)`, `Registry.register(provider)` | A provider of a capability base class | Registered for every capability it subclasses. |
| `Registry.get/require/remove(capability)` | A capability base class | The class is the key. |
| `PluginManager.add(plugin)` | `XAIPlugin` or `PluginRegistration` | The plugin, or the request that names it. |

### Callbacks

User-supplied callbacks follow the same rule: each receives one frozen request
object.

| Callback | Request | Fields |
| --- | --- | --- |
| `StateSelector` (`XAIConfig.custom_state_capture`) | `StateCaptureRequest` | `before`, `after`: sanitized, read-only state mappings. |
| `AttributionRule` (`RuleBasedAttributionConfig.rules`) | `AttributionRuleRequest` | `factor`, `context`; the rule returns a finite real number. |

### Externally mandated signatures

These keep the signature of the external contract they implement:

| Operation | External contract | Why |
| --- | --- | --- |
| `InstrumentedGraph` Runnable methods | `langchain_core.runnables.Runnable` | A transparent proxy keeps each Runnable method signature. |
| `instrument(graph)`, `LangGraphInstrumentor.instrument`, `FrameworkInstrumentor.instrument` | `langchain_core.runnables.Runnable` | The framework's own graph object is the input. |
| `context_from_config(config)` | `langchain_core.runnables.RunnableConfig` | The config that a graph node receives. |
| `run_sync(coroutine)`, `ProvenanceStoreContract.run_scenario(scenario)` | `asyncio.run` | Run one coroutine to completion. |
| `sanitize_value(value)`, `sanitize_mapping(mapping)` | `pydantic.BeforeValidator` | Used as Pydantic before-validators of free-form fields. |

`InstrumentedGraph` has no public constructor: create it with
`XAIRuntime.instrument(graph)` or `LangGraphInstrumentor(runtime).instrument(graph)`,
which bind it to its runtime. `flush()`, `close()`, and properties such as
`current_run` take no input.

`tests/unit/test_public_api.py` enforces the rule over every exported
constructor, operation, extension contract, and callback contract. Each
exception names the external contract that mandates it and runs a check
against that contract.

## Canonical models as input

`record_artifact` takes an `AttributionResult`, `Explanation`, or
`PolicyDecision` itself rather than a request model. These are complete
records produced by `attribute`, `explain`, or an engine or policy; a request
model would duplicate every field without separating anything the runtime
generates. The runtime checks that the artifact belongs to a live run, then keeps
and dispatches a validated, sanitized copy. Evidence, decisions, and memory
references are rejected there, because their `record_*` methods own their
IDs, timestamps, and context.

## Semantic records

::: agxai.core.inputs.EvidenceInput

::: agxai.core.inputs.SourceReferenceInput

::: agxai.core.inputs.DecisionInput

::: agxai.core.inputs.DecisionFactorInput

::: agxai.core.inputs.MemoryInput

::: agxai.core.inputs.ProvenanceInput

## Execution records

::: agxai.core.inputs.NodeExecutionInput

::: agxai.core.inputs.StateDeltaInput

::: agxai.core.inputs.ToolExecutionInput

::: agxai.core.inputs.RetrievalInput

::: agxai.core.inputs.RetrievedDocumentInput

::: agxai.core.inputs.CheckpointInput

::: agxai.core.inputs.HumanInteractionInput

## Explanations

::: agxai.core.inputs.ExplanationRequest

## Runs and stores

::: agxai.core.inputs.StartRunRequest

::: agxai.runtime.FinishRunRequest

::: agxai.core.inputs.RunInterrupt

::: agxai.core.inputs.RecordLookup

::: agxai.core.inputs.LineageQuery

## Free-form values

::: agxai.core.FrozenJson
