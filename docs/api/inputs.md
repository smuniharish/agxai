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
