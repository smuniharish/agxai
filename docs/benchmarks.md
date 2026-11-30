# Benchmarks

agxai runs inside your agent's process, so its cost is the latency it adds to
each run and the memory its records take. This page shows both, measured on one
machine, and how to measure them on yours.

## Results

A five-node LangGraph graph, run 50 times per scenario after five untimed warmup
runs. `baseline` is the graph without agxai. Every other scenario instruments
it with the default in-memory store plus one observability provider. The
providers export to an in-memory span exporter, so no network time is included.

| Scenario | p50 ms | p95 ms | p99 ms | Peak memory |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 6.73 | 8.10 | 9.48 | 0.24 MiB |
| instrumented, no provider | 66.73 | 72.36 | 76.43 | 2.65 MiB |
| instrumented, OpenTelemetry | 88.97 | 100.14 | 102.20 | 5.13 MiB |
| instrumented, Langfuse | 85.95 | 99.82 | 112.04 | 5.86 MiB |

- **Instrumentation has substantial overhead in this traced workload.**
  The no-provider scenario is about 60 ms slower at p50 than the baseline.
  Revalidation and defensive copying add work, but this whole-run benchmark
  does not isolate their individual costs.
- **Provider costs vary by workload.** Compare adapters on your own deployment
  before choosing latency budgets; these small samples are not a service-level
  guarantee.
- **Peak memory is cumulative.** The in-memory store keeps every record from all
  55 runs. Use a database
  [`ProvenanceStore`](architecture/storage.md) in production, or call the
  store's `delete_run` when a run's records are no longer needed.

### Emit latency

How long each provider's `emit` holds the event loop per event, over 500
events:

| Provider | p50 ms | p95 ms | p99 ms |
| --- | ---: | ---: | ---: |
| No provider | 0.055 | 0.079 | 0.148 |
| OpenTelemetry | 0.091 | 0.200 | 0.340 |
| Langfuse | 0.190 | 0.343 | 0.507 |

## Environment

| | |
| --- | --- |
| CPU | Intel Core Ultra 7 265HX |
| OS | Windows 11 |
| Python | 3.15.2 |
| Packages | agxai pre-2.0.0 development worktree, langgraph 1.2.24, opentelemetry-sdk 1.45.2, langfuse 5.2.0 |

Timings are taken with `tracemalloc` running, which slows every scenario,
including `baseline`, by a similar amount. Compare scenarios with each other,
not with numbers from another machine.

## Reproduce

```bash
uv sync --all-extras --all-groups
uv run python scripts/benchmark_overhead.py --runs 50 --events 500 --warmup 5
```

The script is
[`scripts/benchmark_overhead.py`](https://github.com/smuniharish/agxai/blob/master/scripts/benchmark_overhead.py).
`--warmup` sets the untimed runs (default 20).
