# Failure modes and manual runs

Read this file when choosing how instrumentation failures behave, or when recording work that does not run through an instrumented call.

## Choose a failure mode

```python
from agxai import FailureMode, XAIConfig, XAIRuntime

runtime = XAIRuntime(XAIConfig(failure_mode=FailureMode.FAIL_CLOSED))
```

| Mode | When an instrumentation operation fails |
| --- | --- |
| `FAIL_OPEN` (default) | The error goes to `runtime.errors` and the graph continues. |
| `FAIL_CLOSED` | `XAIInstrumentationError` is raised, also from inside the graph call. |
| `STRICT` | Like `FAIL_CLOSED`; semantic artifacts need a plugin and execution/provenance records need a store. Provider success does not guarantee durable persistence. |

Explanations fail closed in every mode. `operation_timeout_seconds` can cancel
an async backend wait, but it cannot interrupt synchronous work that blocks
the event loop.

## Record work outside a graph

For code that does not run through an instrumented graph, manage the run
yourself and pass it to every call:

```python
run = await runtime.start_run(
    StartRunRequest(context=runtime.context_from_config({"metadata": {"trace_id": "job-42"}}))
)
try:
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary="Limit exceeded.")
        )
        decision = await runtime.record_decision(
            DecisionInput(selected_action="REJECT", evidence_ids=[evidence.id])
        )
except BaseException as error:
    await runtime.finish_run(FinishRunRequest(run=run, error=error))
    raise
await runtime.finish_run(FinishRunRequest(run=run))
explanation = await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
```

Never combine a manual run with an instrumented call for the same work.
