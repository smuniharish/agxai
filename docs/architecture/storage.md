# Storage

A provenance store keeps the records that describe what happened: executions,
events, and provenance links. `agxai` ships one store,
`InMemoryProvenanceStore`, which every runtime uses by default. Any other
backend is a subclass of the `ProvenanceStore` abstract base class.

```python
from agxai import ProvenanceStore
```

## The base class

`ProvenanceStore` declares six abstract methods and implements two:

| Method | Kind | Behavior |
| --- | --- | --- |
| `write(item)` | abstract | Insert or replace an `Execution`, `ProvenanceLink`, or event. The latest write wins. |
| `get(lookup)` | abstract | One record by the `RecordLookup`'s `entity_id` within its context's run, or `None`. Raises `LookupError` when records of different types share the ID in that run. |
| `query(query)` | abstract | Records matching a `StoreFilter`, or your own `StoreQuery` subclass, in a stable order |
| `parents(lookup)` | abstract | Links whose target is the entity, within one run |
| `children(lookup)` | abstract | Links whose source is the entity, within one run |
| `delete_run(context)` | abstract | Delete every record of one run and return how many were deleted; `0` when nothing matches |
| `lineage(query)` | inherited | Every upstream link of a `LineageQuery` (default `max_depth=100`), breadth-first and nearest first, visiting each entity once. Override it only for a faster native query. |
| `close()` | inherited | Does nothing. Override it to release connections. |

Every store must keep three promises:

- **Idempotent writes.** An `Execution` is written when its run starts, when it
  finishes, and again when a record is added after it finished. The store must
  upsert by application, tenant, run, record type, and ID, so the same ID in
  another tenant or run is a different record and never replaces this one.
- **Isolation.** `query` returns records of one application and tenant only,
  and `get`, `parents`, `children`, and `delete_run` act on one run only.
- **Stable order.** Results come back in the same order every time, by
  timestamp, then event sequence, then ID.

`ProvenanceStore.delete_run` erases one run from this store only. To erase a
run everywhere `agxai` can reach, use the runtime; see
[Deleting a run](#deleting-a-run). Deleting is idempotent, so a retention job
can safely retry.

Because the lineage walk lives in the base class, every store returns lineage
with the same semantics.

## The default in-memory store

`InMemoryProvenanceStore` needs no setup:

- **Thread-safe.** Synchronous and asynchronous calls can share it.
- **Immutable results.** Records are immutable, so a record a query returns
  cannot be changed by the caller or affect the stored one.
- **Deterministic.** Query results have a stable order: by timestamp, then
  event order within a run, then ID.

It keeps records until `delete_run` removes them or the process exits, which
suits development, tests, and explaining runs within the same process. It is
not durable storage.

## Deleting a run

A run's records reach more than one place. The store keeps executions,
events, and provenance links. Plugins receive evidence, decisions, memory,
attribution, and explanations, and may persist them anywhere. The
observability provider forwards events to a tracing backend. The `Run` handle
holds the records in memory.

`XAIRuntime.delete_run` asks each of these places to delete one run and
reports what each one did:

```python
from agxai import DeleteRunRequest

report = await runtime.delete_run(DeleteRunRequest(context=run.execution.context))
if not report.complete:
    for item in report.failed + report.unsupported:
        print(item.sink, item.registration or item.name, item.status, item.error)
```

The request is scoped by application, tenant, and run ID; it never touches
another tenant, application, or run. The report has one `SinkDeletion` per
place, in a fixed order (runtime, store, plugins in registration order,
observability provider). `name` is the place's class. For a plugin,
`registration` is its [registration name](plugins.md#plugins), so two
instances of one class are told apart; it is `None` for the other places, which
have one registration each. Each place has one of three outcomes:

| Status | Meaning | `deleted` |
| --- | --- | --- |
| `COMPLETED` | The place deleted the run's records | How many it deleted (`0` when nothing was left) |
| `UNSUPPORTED` | The place cannot delete; its records remain | `None` |
| `FAILED` | Deletion was attempted and raised, timed out, or returned an invalid count; records may remain | `None`; `error` holds the exception type |

`report.complete` is true only when every place completed. A failure in one
place never stops the others and never raises, whatever the failure mode, so
a partial deletion is always visible in the report and in `runtime.errors`.
Retry the same request until it completes; each place deletes only that run.

| Place | Deletes? |
| --- | --- |
| Runtime (`Run` handles) | Always. Every handle of the run keeps only a tombstone: its `Execution` with the application, tenant, graph, and run IDs, status, and start and end times. Records, context metadata, thread and trace IDs, exceptions, interrupt payloads, and cached explanations are dropped, and the handle accepts no new records. |
| Provenance store | Always; `delete_run` is part of the store contract. |
| Plugin | Only when the plugin sets `supports_run_deletion = True` and implements `delete_run(context)`. Otherwise `UNSUPPORTED`. |
| Observability provider | Only when the provider sets `supports_run_deletion = True` and implements `delete_run(context)`. The bundled OpenTelemetry and Langfuse adapters report `UNSUPPORTED`: exported spans and traces live in the backend and must be erased there. `NoOpObservability` keeps nothing and reports `0`. |

#### Operations in flight

Deletion is coordinated with the run's own recording. When `delete_run` begins,
the run stops admitting new operations: a later `record_*`, `finish_run`, or
explanation call for it raises `ValueError`. Operations that had already begun,
including their store writes, plugin deliveries, and observability events, are
allowed to finish, and the deletion waits for them before it erases the
runtime's copy and asks the places to delete. A record written by such an
operation is therefore deleted with the rest, and once a `complete` report is
returned, nothing this runtime does writes a record of the run again. Other
runs are not waited for.

Two `delete_run` calls for the same run run one after the other; the second
finds the runtime's copy already erased and reports `0` for the runtime. A
plugin or provider that calls `delete_run` for the run it is delivering raises
`RuntimeError`, because the deletion would wait for its own delivery.

If the caller is cancelled while the deletion waits for operations in flight,
nothing has been erased and the run accepts records again; call `delete_run`
again. Once the runtime's copy is erased, it stays erased whatever the places
report, and the run ID cannot be started again by this runtime.

#### Partial deletion

| After | Runtime's copy | Places |
| --- | --- | --- |
| A `complete` report | Erased | Every place deleted |
| A report with `FAILED` or `UNSUPPORTED` places | Erased | Places that failed or cannot delete still hold their records; retry for `FAILED` ones |
| A cancelled or raising call before erasure | Unchanged | Unchanged |

Some limits always apply:

- **Finish the run first.** Deleting a run that has not finished, or whose
  final `Execution` could not be stored, raises `ValueError`, so that finishing
  cannot write its records again. Retry `finish_run`, then delete.
- **Copies you already hold are yours.** Records the application read from a
  `Run`, a query, or an explanation are ordinary Python objects; `agxai`
  cannot invalidate them.
- **Backends keep their own copies.** Backups, replicas, exports, tracing
  retention, and data a plugin sent elsewhere are outside the report. Configure
  retention and erasure in each backend.
- **No transaction across places.** Each place deletes independently, and
  there is no durable outbox; a crash mid-request leaves the places that were
  not reached unchanged, and a retry finishes them.

### Authorizing a deletion

`delete_run` deletes whatever run its context names. It does not know who is
asking: the application, tenant, and run scope selects and isolates records,
but it is not authentication or authorization, and an `ExecutionContext` is
plain data that anyone can construct. Your application must decide whether
the caller may delete the run before calling it:

1. Authenticate the caller.
2. Authorize them for the application and for the tenant. Take both from your
   configuration and the authenticated identity, never from the request body.
3. Check that they may delete this particular run, for example that your own
   record of the run belongs to their tenant.
4. Build the context from those trusted values, call `delete_run`, and act on
   the report.

```python
from uuid import UUID

from agxai import DeleteRunRequest, ExecutionContext, RunDeletionReport


async def erase_run(principal, run_id: UUID) -> RunDeletionReport:
    # `principal` comes from your authentication; `authorize`, `runs`,
    # `retry_later`, and `open_erasure_ticket` are your application's code.
    authorize(principal, "runs:delete", application=APPLICATION_ID, tenant=principal.tenant_id)
    record = await runs.get(run_id=run_id, tenant_id=principal.tenant_id)
    if record is None:
        raise PermissionError("no such run for this tenant")
    authorize(principal, "runs:delete", run=record)

    context = ExecutionContext(
        application_id=APPLICATION_ID,
        tenant_id=principal.tenant_id,
        graph_id=record.graph_id,
        run_id=run_id,
    )
    report = await runtime.delete_run(DeleteRunRequest(context=context))
    if report.failed:
        await retry_later(run_id)  # repeat the same request; it is safe to repeat
    if report.unsupported:
        await open_erasure_ticket(run_id, report.unsupported)  # erase in those backends
    return report
```

Record who requested each deletion and the report in your own audit log;
`agxai` keeps no record of deletions.

## Using a database

Subclass `ProvenanceStore`, implement the six abstract methods, and register
an instance:

```python
runtime.register(MyDatabaseStore(...))
```

The [PostgreSQL store example](../examples/postgres-store.md) is an illustrative,
not officially supported production adapter. It provides tenant and run
isolation and idempotent upserts, and inherits `lineage`; deployments must
validate transactions, retention, retries, operations, and durability.
Records other than executions, events, and provenance links, such as evidence
and decisions, are delivered to [plugins](plugins.md), so a database-backed
deployment usually adds a plugin that writes them to the same database.

## Testing a store

`agxai.testing.ProvenanceStoreContract` checks any store against the promises
above: latest-wins upserts, IDs that repeat across tenants and runs, scoped
`get`, copy safety, tenant and run isolation, type filters that include
subclasses, ordering and pagination, lineage through cycles, `delete_run`
isolation and idempotency, and concurrent writes. Subclass it in a test module
and return a fresh, empty store from `make_store`:

```python
from agxai.testing import ProvenanceStoreContract


class TestMyDatabaseStore(ProvenanceStoreContract):
    async def make_store(self):
        return await MyDatabaseStore.open(TEST_DSN)
```

pytest collects the inherited `test_*` methods directly; for `unittest`, also
inherit `unittest.TestCase`. The kit needs neither pytest nor an async plugin.
Each check runs its scenario with `asyncio.run`; override
`run_scenario` when your driver needs a particular event loop, and
`make_query`, which receives one `StoreFilter`, when your store expects its own
`StoreQuery` subclass.
