# Runtime

`XAIRuntime` turns observations into canonical records and delivers them to
providers. This page describes how a run flows through it, how runs follow your
code across tasks and threads, and how concurrency, timeouts, and failures are
handled.

![The lifecycle of an instrumented call](../assets/diagrams/runtime-flow.png)

## Runs

A `Run` is the in-memory handle on one execution. Only the runtime changes its
`Execution` and semantic records. Records are immutable, so the run shares
them instead of copying them: every `record_*` method returns the record it
recorded, `run.artifacts`, `run.evidence`, and `run.decisions` return tuples
of the recorded records (the same tuple on every read until a record of that
kind arrives), and `run.execution` returns the current `Execution`.
A later record produces a new `Execution`, built when the run is next read,
so reads and records stay cheap however large the run grows.

- **`start_run(config, continuation_of=...)`** builds the `ExecutionContext`
  from a config mapping (`metadata` / `configurable`, compatible with LangChain),
  records a `running` `Execution`, and emits
  `execution.started`. `continuation_of` names the run this one continues.
- **`record_*` methods** each take one [request model](../api/inputs.md), such
  as `DecisionInput`, and create one canonical record from it. Every method
  follows the same pipeline: the request is validated when it is constructed;
  because requests are deeply immutable, it cannot change afterwards; the
  runtime resolves the run (`run=` or `current_run`) and takes the
  `ExecutionContext` from it; it generates the record's `id` and `timestamp`;
  it builds the record from the request's JSON form and sanitizes it, so the
  record shares no object with the request; and it records the result
  through the shared path described below. Execution records
  (nodes, state changes, tools, retrievals, checkpoints, human interactions)
  are added to the `Execution` and emitted as events, unless the
  [capture policy](../guide/concepts/policies.md#capture-policy) drops them. Semantic
  records (evidence, decisions, memory references) are kept on the run and
  delivered to plugins.
- **`record_artifact(artifact, run=...)`** is the one recording method that
  takes a canonical model instead of a request model. It accepts only an
  `AttributionResult`, `Explanation`, or `PolicyDecision`: complete records
  already produced by `attribute`, `explain`, or an engine or policy, which
  have no caller-only subset to separate out. The artifact must belong to the
  run; the runtime keeps a validated, sanitized copy on the run and delivers it
  to plugins. Evidence, decisions, and memory references are rejected, because
  their `record_*` methods own their IDs, timestamps, and context.
- **`finish_run(run, error, cancelled=..., interrupts=..., pending_nodes=...)`**
  persists the final `Execution` before committing its terminal status to the
  run or emitting the terminal event. If that write fails in fail-open mode,
  the run remains `running`; strict and fail-closed modes raise. A failed
  startup is not added to `collect_runs`; if its initial `Execution` was
  persisted but startup then fails, the runtime best-effort writes it as
  `failed`.

A record added after a run has finished, such as an approval made outside the
graph, rewrites the stored `Execution`, so the store never falls behind the
in-memory run.

## Custom framework calls

`FrameworkInstrumentor.capture()` and `capture_sync()` start a run, activate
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

The active run is stored in a context variable. That is why `runtime.current_run`
works inside nodes, tools, and middleware without passing anything around:

- LangGraph and LangChain copy the context into the tasks and threads that run
  nodes, so the run follows the call into subgraphs, agents, and tools.
- For streaming calls, the run is bound only while the wrapped graph produces
  the next chunk. Your code between chunks runs outside it.
- A call made while an instrumented call of the same runtime is active joins
  that call's run instead of starting its own.
- `collect_runs()` uses a context variable too. It collects the runs started in
  its block and in tasks spawned from it, but not runs started concurrently
  elsewhere.

Different runtimes never see each other's runs: `current_run` returns a run
only to the runtime that started it.

## Synchronous code

The runtime is asynchronous. `runtime.run_sync(coroutine)` runs a coroutine from
synchronous code. It is used by the instrumentation of `invoke`, `stream`, and
`batch`, and by synchronous nodes that record evidence.

The caller's context, including the current run and any active OpenTelemetry
span, carries over. It also works when the calling thread already runs an
event loop, such as in a notebook. Event-loop-bound clients must still be used
on their owning loop; see the [PostgreSQL example](../examples/postgres-store.md).

## Concurrency and timeouts

Every provider call (store write, event emit, capture-policy check, exposure
policy, attribution, explanation, plugin delivery) is one *operation*.

- At most `max_concurrency` operations run at once across the runtime's threads
  and event loops. Waiting operations are served first come, first served.
- Each operation has one budget of `operation_timeout_seconds`. Waiting for a
  slot and running the operation both count against it, so a saturated or slow
  backend surfaces as a `TimeoutError` instead of a stalled graph.
- Cancel operations before stopping their event loops. Active waiters
  periodically reclaim grants that were scheduled but not acquired on a
  stopped loop; a later acquisition also performs this recovery.
- Event sequence numbers give concurrently recorded events a total order
  within a run.

## Failure handling

An operation that raises or times out is handled once, centrally:

1. The error is appended to `runtime.errors`, which keeps the last 100 errors.
2. In `FAIL_OPEN`, the operation is skipped and the graph continues.
3. In `FAIL_CLOSED` and `STRICT`, `XAIInstrumentationError` is raised, with the
   original error as `__cause__`. Callback handlers are registered so that
   LangChain re-raises it from the graph call instead of logging it.

Two rules take precedence over the failure mode:

- **The graph's own exception wins.** If the graph fails and recording that
  failure also fails, the graph's exception is raised and the recording error
  is logged.
- **Explanations fail closed.** `explain` and `explain_decision` raise in every
  mode when the policy, attribution, or engine fails.

Cancellation (`asyncio.CancelledError`, `KeyboardInterrupt`) is never
swallowed. The run is recorded as cancelled, and the cancellation propagates.

## Closing

`await runtime.close()` flushes the observability provider and plugins, then closes
the store, the observability provider, and the plugins. Shutdown rejects new
runtime operations, direct plugin dispatch and flush, and plugin registrations,
waits for admitted provider calls to finish, and shares one cleanup among
concurrent callers, including callers on different event loops. A higher-level
recording call that has not yet started its next provider call may fail once
shutdown starts; coordinate graph
completion before closing when complete records are required. Every cleanup step
is attempted after ordinary failures; multiple failures are chained together in
`FAIL_CLOSED`/`STRICT`. Cancellation propagates after cleanup. Closing is
idempotent. Blocking SDK calls already running in worker threads cannot be
forcibly stopped by an asyncio timeout.
