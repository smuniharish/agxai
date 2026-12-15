# Runtime

`XAIRuntime` turns observations into canonical records and delivers them to
providers. This page describes how a run flows through it, how runs follow your
code across tasks and threads, and how concurrency, timeouts, and failures are
handled.

![The lifecycle of an instrumented call](../assets/diagrams/runtime-flow.png)

## Runs

A `Run` is the in-memory handle on one execution. Only the runtime changes its
`Execution` and semantic records, and records are immutable: every `record_*`
method returns the record it recorded, `run.artifacts`, `run.evidence`, and
`run.decisions` return the recorded records in order, and `run.execution`
returns the current `Execution`. Reading a run is cheap and does not copy its
records, however large the run grows.

Every input-bearing public operation accepts one typed request or configuration
object. Lifecycle operations and property accessors do not require request
objects. Framework-mandated callback and protocol signatures retain their
required external contracts. The [inputs reference](../api/inputs.md#one-request-object-per-operation)
lists the operations whose single input is not a request model.

- **`start_run(StartRunRequest(context=..., continuation_of=...))`** records a
  `running` `Execution` and emits `execution.started`. Build the context from a
  config mapping (`metadata` / `configurable`, compatible with LangChain) with
  `context_from_config`, or omit it for a new run with the configured
  identifiers. `continuation_of` names the run this one continues.
- **`record_*` methods** each take one [request model](../api/inputs.md), such
  as `DecisionInput`, and create one canonical record from it. Every method
  follows the same pipeline: the request is validated when it is constructed;
  because requests are deeply immutable, it cannot change afterwards; the
  runtime resolves the run from `current_run` (see `activate_run`) and takes the
  `ExecutionContext` from it; it generates the record's `id` and `timestamp`;
  it builds a sanitized record that shares no object with the request; and it
  records the result through the shared path described below. Execution records
  (nodes, state changes, tools, retrievals, checkpoints, human interactions)
  are added to the `Execution` and emitted as events, unless the
  [capture policy](../guide/concepts/policies.md#capture-policy) drops them. Semantic
  records (evidence, decisions, memory references) are kept on the run and
  delivered to plugins.
- **`record_artifact(artifact)`** is the one recording method that
  takes a canonical model instead of a request model. It accepts only an
  `AttributionResult`, `Explanation`, or `PolicyDecision`: complete records
  already produced by `attribute`, `explain`, or an engine or policy, which
  have no caller-only subset to separate out. The artifact's context must
  belong to a live run of the runtime; the runtime keeps a validated, sanitized copy on the run and delivers it
  to plugins. Evidence, decisions, and memory references are rejected, because
  their `record_*` methods own their IDs, timestamps, and context.
- **`finish_run(FinishRunRequest(run=..., error=..., cancelled=..., interrupts=..., pending_nodes=...))`**
  finishes the run. The outcome is `cancelled` when `cancelled` is set,
  otherwise `failed` when `error` is set, otherwise `interrupted` when
  `interrupts` or `pending_nodes` is non-empty, and `completed` otherwise.
  A failed startup is not added to `collect_runs`; if its initial `Execution`
  was persisted but startup then fails, the runtime best-effort writes it as
  `failed`.

## Finishing a run

Finishing is idempotent and safe to retry. The first `finish_run` call fixes
the outcome and every record and event it produces, including their IDs.
Later calls with the same outcome resume the remaining steps; a call with a
different outcome raises `ValueError`. Concurrent calls wait for the call in
progress.

```mermaid
stateDiagram-v2
    [*] --> Running: start_run
    Running --> Interactions: finish_run (interrupted)
    Running --> Persisted: finish_run (completed, failed, cancelled)
    Interactions --> Persisted: store final Execution
    Persisted --> Finished: deliver terminal event
    Interactions --> Interactions: retry after a failed delivery
    Persisted --> Persisted: retry after a failed delivery
    Finished --> [*]
```

1. An interrupted run delivers one `INTERRUPT` human interaction and
   `interrupt` event per interrupt (or one for a static breakpoint's
   `pending_nodes`).
2. The final `Execution` is stored. Until that write succeeds, the run stays
   `running`; in `FAIL_OPEN` the failure is recorded in `runtime.errors`, and
   in `FAIL_CLOSED` and `STRICT` it is raised.
3. The run is marked finished, so later reads see the terminal status.
4. A completed run delivers `execution.completed`; a failed or cancelled run
   delivers `execution.failed`.

A step that succeeded is never repeated, so a retry after a failed event
delivery does not create a second interaction or terminal event. A delivery
that failed is sent again with the same event, so stores (which upsert by ID)
and observability adapters (which deduplicate by event ID) keep one copy.
Retries are in-process only: agxai has no durable outbox, so a run whose
finalization was cut short by a process exit stays `running` in the store.

A record added after a run has finished, such as an approval made outside the
graph, rewrites the stored `Execution`, so the store never falls behind the
in-memory run.

## Custom framework calls

`FrameworkInstrumentor.capture(request)` and `capture_sync(request)` start a run, activate
it for recording calls, and finish it with the correct outcome. `activate_run`
can also scope a manually managed run without changing its lifecycle.
See [Custom frameworks](../integrations/custom-frameworks.md).

## LangGraph instrumented calls

`InstrumentedGraph` records a run for each supported top-level call and, when
checkpoint capture is enabled, links continued runs to their checkpoints.
Interrupts and resumes are recorded across the supported entry points and
stream modes. See the [LangGraph integration](../integrations/langgraph.md)
for supported calls, checkpoint requirements, and limitations.

## Context propagation

The active run follows the execution context of the call. That is why
`runtime.current_run` works inside nodes, tools, and middleware without
passing anything around:

- LangGraph and LangChain copy the context into the tasks and threads that run
  nodes, so the run follows the call into subgraphs, agents, and tools.
- For streaming calls, the run is bound only while the wrapped graph produces
  the next chunk. Your code between chunks runs outside it.
- A call made while an instrumented call of the same runtime is active joins
  that call's run instead of starting its own.
- `collect_runs()` follows the context the same way. It collects the runs
  started in its block and in tasks spawned from it, but not runs started
  concurrently elsewhere.
- A thread you start yourself does not inherit the run. Record inside
  `with runtime.activate_run(run):` in that thread.

Different runtimes never see each other's runs: `current_run` returns a run
only to the runtime that started it.

## Synchronous code

The runtime is asynchronous. `runtime.run_sync(coroutine)` runs a coroutine from
synchronous code. It is used by the instrumentation of `invoke`, `stream`, and
`batch`, and by synchronous nodes that record evidence.

The caller's context, including the current run and any active OpenTelemetry
span, carries over. It also works when the calling thread already runs an
event loop, such as in a notebook. Clients bound to one event loop must still
be used on that loop; see the [PostgreSQL example](../examples/postgres-store.md).

## Concurrency and timeouts

Every provider call (store write, event emit, capture-policy check, exposure
policy, attribution, explanation, plugin delivery) is one *operation*.

- At most `max_concurrency` operations run at once across the runtime's threads
  and event loops. Operations over the limit wait until capacity is free.
- Each operation has one budget of `operation_timeout_seconds`. Waiting for
  capacity and running both count against it. The timeout can cancel an async
  wait, but it cannot interrupt synchronous work that blocks the event loop.
  Keep blocking work off the event loop in custom providers and callbacks.
- Cancel operations before stopping their event loops.
- Events recorded in one run have a total order, even when they are recorded
  concurrently.

## Failure handling

An operation that raises or times out is handled once, centrally:

1. The error is appended to `runtime.errors`, which keeps the last 100 errors.
2. In `FAIL_OPEN`, the operation is skipped and the graph continues.
3. In `FAIL_CLOSED` and `STRICT`, `XAIInstrumentationError` is raised, with the
   original error as `__cause__`. Callback handlers are registered so that
   LangChain re-raises it from the graph call instead of logging it.

Two rules take precedence over the failure mode:

- **The application's own exception wins.** If the graph or a call wrapped by
  `FrameworkInstrumentor.capture` fails and recording that failure also fails,
  the original exception is raised with its traceback, and the recording error
  is added to `runtime.errors` and logged by type only. The run stays
  `running` until a retried `finish_run` succeeds.
- **Explanations fail closed.** `explain` and `explain_decision` raise in every
  mode when the policy, attribution, or engine fails.

Cancellation (`asyncio.CancelledError`, `KeyboardInterrupt`) is never
swallowed. The run is recorded as cancelled, and the cancellation propagates.

## Closing

`await runtime.close()` flushes the observability provider and plugins, then closes
the store, the observability provider, and the plugins. Once shutdown starts,
new runtime operations, direct plugin dispatch and flush, and plugin
registrations are rejected; provider calls already admitted finish first.
Concurrent `close()` callers, on any event loop, share one cleanup and its
result. A higher-level recording call that has not yet started its next
provider call may fail once shutdown starts; coordinate graph completion before
closing when complete records are required. Every cleanup step is attempted
after ordinary failures; multiple failures are chained together in
`FAIL_CLOSED`/`STRICT`. Cancellation propagates after cleanup. Closing is
idempotent. A blocking SDK call already in progress cannot be interrupted by a
timeout.
