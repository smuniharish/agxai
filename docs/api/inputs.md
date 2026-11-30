# Request models

Each `XAIRuntime` recording and explanation method takes exactly one request
model, plus an optional keyword-only `run=` that selects the in-memory run to
record into (it defaults to `runtime.current_run`):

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
exist on a request model, so a caller cannot spoof them. `run=` is a separate
argument because it is a live runtime handle, not data, and it is never
validated, serialized, or stored.

Request models are frozen, reject unknown fields, and reject `NaN` and infinite
numbers. Names such as `selected_action` and `tool_name` must be non-empty, and
scores such as `confidence` must be between 0 and 1. Validation uses Pydantic's
default lax mode, so an enum may be passed as its string value. `metadata`
accepts any values; the runtime sanitizes it to JSON before it is stored,
emitted, or given to plugins. All classes on this page are importable from
`agxai` and `agxai.core`.

## Immutability

A request cannot be changed into one that fails its own validation:

- Every field rejects reassignment.
- Collection fields such as `candidate_actions`, `evidence_ids`, `factors`,
  and `documents` are tuples. Any sequence is accepted and copied into a new
  tuple, so later changes to the caller's list do not reach the request. JSON
  output and the JSON schema still use arrays.

Immutability is shallow by design, not deep:

- Nested canonical models (`DecisionFactor`, `RetrievedDocument`,
  `SourceReference`, and the `Decision` in an `ExplanationRequest`) are the
  instances the caller passed. They validate attribute assignment but are not
  frozen.
- `metadata` is a new dict, but its values are the caller's objects.
- `StateDeltaInput.before` and `.after` are framework state, held by reference.
- Requests are not hashable, because `metadata` is a dict.

The runtime does not depend on any of these staying unchanged. When an
operation is called, it builds the record from a re-validated, sanitized deep
copy of the request. A recorded value never shares a mutable object with the
request or with anything the caller holds, and an in-place change that broke a
nested model's validation is rejected at that point.

## Canonical models as input

`record_artifact` takes an `AttributionResult`, `Explanation`, or
`PolicyDecision` itself rather than a request model. These are complete
records produced by `attribute`, `explain`, or an engine or policy; a request
model would duplicate every field without separating anything the runtime
generates. The runtime checks that the artifact belongs to the run, then keeps
and dispatches a validated, sanitized copy. Evidence, decisions, and memory
references are rejected there, because their `record_*` methods own their
IDs, timestamps, and context.

## Semantic records

::: agxai.core.inputs.EvidenceInput

::: agxai.core.inputs.DecisionInput

::: agxai.core.inputs.MemoryInput

::: agxai.core.inputs.ProvenanceInput

## Execution records

::: agxai.core.inputs.NodeExecutionInput

::: agxai.core.inputs.StateDeltaInput

::: agxai.core.inputs.ToolExecutionInput

::: agxai.core.inputs.RetrievalInput

::: agxai.core.inputs.CheckpointInput

::: agxai.core.inputs.HumanInteractionInput

## Explanations

::: agxai.core.inputs.ExplanationRequest
