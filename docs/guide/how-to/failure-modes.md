# Configure failure modes

Explainability infrastructure can fail: a database is down, an exporter times
out, a custom policy has a bug. `XAIConfig.failure_mode` decides whether such a
failure may affect your graph.

```python
runtime = XAIRuntime(XAIConfig(failure_mode=FailureMode.FAIL_CLOSED))
```

## The three modes, side by side

The [failure modes example](https://github.com/smuniharish/agxai/blob/master/examples/failure_modes.py)
runs the same one-node graph against a store whose backend is down:

```python
class UnavailableStore(InMemoryProvenanceStore):
    async def write(self, item: object) -> None:
        raise ConnectionError("storage backend unavailable")
```

Real output:

```text
--- failure_mode=fail_open ---
graph call returned {'value': 2}
runtime.errors holds 6 error(s); first: ConnectionError('storage backend unavailable')

--- failure_mode=fail_closed ---
graph call raised XAIInstrumentationError: instrumentation operation failed: ConnectionError: storage backend unavailable
runtime.errors holds 1 error(s); first: ConnectionError('storage backend unavailable')

--- failure_mode=strict ---
graph call raised XAIInstrumentationError: instrumentation operation failed: ConnectionError: storage backend unavailable
runtime.errors holds 1 error(s); first: ConnectionError('storage backend unavailable')
```

- **`fail_open`**: the graph returned its normal result. Each of the six failed
  writes was kept in `runtime.errors`: the execution at start and at finish, and
  four events.
- **`fail_closed`**: the first failed write, the execution record at the start
  of the run, raised `XAIInstrumentationError` from the graph call. The cause
  is chained as `__cause__`.
- **`strict`**: the same as `fail_closed`. Strict mode also rejects records that
  would be dropped silently: evidence and decisions require at least one
  [plugin](../../architecture/plugins.md), and execution and provenance records
  require a store.

These are component-availability checks, not durability guarantees. A return
from `write`, `record`, or `emit` means the component call completed; it does
not prove export, transaction commit, replication, or durable acknowledgment.
The default in-memory store is ephemeral. Choose and independently verify a
durable store and plugin if your application requires durable audit records.

When the final `Execution` write fails, `finish_run` does not mark the in-memory
run terminal or emit a terminal event. In fail-open mode it returns normally
and leaves the run `running`; check `runtime.errors` and retry finalization after
the store recovers. In strict and fail-closed modes the write failure is raised.
A run whose startup fails is not returned or added to `collect_runs`; when its
initial `Execution` was stored before a later startup failure, agxai attempts to
mark that record failed.

## What counts as an instrumentation failure

Store writes, observability emits, capture-policy evaluation, and plugin
delivery use `operation_timeout_seconds`, including the wait for one of
`max_concurrency` slots. An async wait that times out raises `TimeoutError`.
The synchronous custom state-capture callable follows the failure mode if it
raises, but it is not timed. See
[Concurrency and timeouts](../../architecture/runtime.md#concurrency-and-timeouts).

Your graph's own exceptions are never affected. A node that raises fails the
call exactly as it would without instrumentation, in every mode.

## Explanations always fail closed

`explain` and `explain_decision` raise `XAIInstrumentationError` in every mode
when the exposure policy, attribution, or explanation engine fails. Returning a
partial explanation, or one no policy has checked, would defeat the purpose of
the policy.

## Choosing a mode

| Situation | Mode |
| --- | --- |
| Explainability supports the product but must never take it down | `fail_open`, and alert on `runtime.errors` |
| An action may not happen without its audit record, as in regulated approvals | `fail_closed` |
| Records must never be dropped silently, as in a test suite or audit pipeline | `strict` |

Different graphs can use different modes. Create one runtime per graph or per
boundary, because configuration is per runtime.

## Monitoring fail-open

In `fail_open` mode every swallowed failure is also logged as a `WARNING`,
with a sanitized message and no traceback, on the `agxai.runtime.runtime` logger.
`runtime.errors` and chained exceptions retain original errors and may contain
sensitive data; restrict their access and sanitize them before logging.
`agxai` installs
only a `NullHandler`, so the records reach your handlers through standard
`logging` configuration:

```python
import logging

logging.getLogger("agxai").setLevel(logging.WARNING)
```

`fail_closed` and `strict` raise instead of logging, so a failure is reported
once, by the exception.

`runtime.errors` holds the 100 most recent failures, oldest first, in every mode.
Export its length as a metric, or inspect new entries after each call:

```python
errors_before = len(runtime.errors)
result = await graph.ainvoke(payload)
failures = runtime.errors[errors_before:]
```

Once 100 failures are held, the oldest are dropped. For exact counting, count
the log records or monitor the store and exporter themselves.
