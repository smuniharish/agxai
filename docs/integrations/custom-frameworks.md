# Custom frameworks: Agno, CrewAI, and others

The core runtime has no agent-framework dependency:

```bash
pip install agxai
```

`agxai` ships an optional LangGraph/LangChain integration. Agno, CrewAI, and
other frameworks can be connected by developers through the
`FrameworkInstrumentor` abstract base class. These are extension possibilities,
not claims of bundled or certified adapters.

## Implement the call boundary

Subclass `FrameworkInstrumentor[Target, Instrumented]` and implement
`instrument(target)`. Preserve the framework's inputs, outputs, errors, and
sync/async contract. For an async callable:

```python
from collections.abc import Awaitable, Callable

from agxai import FrameworkInstrumentor, StartRunRequest

type Agent = Callable[[float], Awaitable[str]]


class AgentInstrumentor(FrameworkInstrumentor[Agent, Agent]):
    def instrument(self, target: Agent) -> Agent:
        async def call(amount: float) -> str:
            async with self.capture(StartRunRequest()):
                return await target(amount)

        return call
```

Construct your adapter with a runtime, then call
`AgentInstrumentor(runtime).instrument(agent)`. For a synchronous callable, use
`with self.capture_sync(StartRunRequest()):` instead. Pass a
`StartRunRequest` with a context from `runtime.context_from_config(...)` to
set the tenant, thread, or trace of the run. For streaming APIs, keep the capture
context open for the entire iteration, including early closure; do not close
the run when merely returning an iterator.

The helpers start and activate a run, so `runtime.current_run` and the `record_*`
methods work inside the wrapped call. They finish the run as completed,
failed, or cancelled and re-raise application exceptions. They restore the
previous context on exit. Nested calls using the same runtime reuse the
outer run rather than duplicating it; independent concurrent calls get separate
runs. `runtime.collect_runs()` captures these runs just as it does for LangGraph.

The application's exception always wins. When the wrapped call raises and
recording its outcome also fails, under any failure mode, the helpers
re-raise the original exception object with its traceback, chain nothing onto
it, and keep the recording failure in `runtime.errors`; only the failure's type
is logged. Cancellation, `KeyboardInterrupt`, and `GeneratorExit` propagate the
same way and are recorded as cancelled. A run whose outcome could not be
stored stays `RUNNING`, so a later `finish_run` can retry it. When the wrapped
call succeeds, a recording failure follows the runtime's configured failure
mode: logged under `FAIL_OPEN`, raised as `XAIInstrumentationError` under
`FAIL_CLOSED` and `STRICT`.

`XAIRuntime.instrument()` is specifically the lazy LangGraph convenience;
custom instrumentors are called explicitly and are not auto-discovered or
registered in the capability registry.

## Map framework events to canonical records

Wrap the top-level agent or crew invocation, then use the framework's public
hooks or callbacks to record only facts you actually observe:

| Observed activity | Runtime method |
| --- | --- |
| Agent step or task | `record_node` |
| State before and after a step | `record_state_delta` |
| Tool call | `record_tool` |
| Retrieved documents | `record_retrieval` |
| Evidence the application used | `record_evidence` |
| Decision the application made | `record_decision` |
| Artifact lineage | `record_provenance` |
| Approval or review | `record_human_interaction` |

For Agno, wrap the agent entry point your application invokes and translate
its public lifecycle hooks. For CrewAI, wrap the crew/task invocation and
translate public task/tool callbacks. Install those frameworks separately and
test against their supported versions. The framework-free example does not
rely on unverified SDK signatures.

If a framework executes callbacks in another thread or process, propagate
the run explicitly with `with runtime.activate_run(run):`; Python context variables do not automatically
cross every framework boundary. The `graph_id` field is retained as a stable
identifier for the workflow, crew, or agent being explained.

For explicit lifecycle management, use `start_run`, `activate_run`, and
`finish_run`. `FinishRunRequest(interrupts=...)` takes a sequence of
`agxai.RunInterrupt(id=..., value=...)`; convert your framework's interrupt objects to
it, so no LangGraph type is required. Adapters implementing resumable calls must
also map their framework's pause/resume and checkpoint semantics, not infer them
from output.

## Validate your integration

Test output and exception preservation, sync and async calls, nested and
concurrent calls, cancellation, and context cleanup. Verify that every supported
entry point produces exactly the expected runs and artifacts. Add framework
dependencies only to your integration's extra or application, never to the
agxai core.

Run the [complete dependency-free example](../examples/custom-framework.md),
then see the [API reference](../api/integrations.md). Storage and telemetry
remain independent extension points. Every capability contract, including
`ProvenanceStore`, `ObservabilityProvider`, and `XAIPlugin`, is an abstract
base class that your provider subclasses, as described in
[Extensibility](../architecture/plugins.md).
