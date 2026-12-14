# Request models

Each `XAIRuntime` operation takes exactly one request model. Recording methods
record into `runtime.current_run`; outside an instrumented call, make a run
current with `with runtime.activate_run(run):`.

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

Recorded records are deeply immutable too, so the run shares them rather
than copying them. `record_*` methods return the record they recorded, and
`Run.artifacts`, `Run.evidence`, and `Run.decisions` return tuples of those
same records, cached until a record of that kind arrives; `Run.execution` returns the run's current `Execution`. Nothing a
caller or plugin receives can change the run, its stored `Execution`, or a
later explanation: only the runtime changes a run, and a later record produces
a new `Execution` rather than changing one already returned. `explain_decision` explains the decision as it
was recorded in its run, and raises `ValueError` if no live run of the runtime
recorded a decision with that ID.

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
