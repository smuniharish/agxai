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
| `baseline` | 11.60 | 12.65 | 13.55 | 0.25 MiB |
| instrumented, no provider | 103.26 | 113.11 | 123.68 | 5.84 MiB |
| instrumented, OpenTelemetry | 127.41 | 140.17 | 154.08 | 8.34 MiB |
| instrumented, Langfuse | 136.10 | 160.57 | 167.86 | 9.03 MiB |

- **Instrumentation has substantial overhead in this traced workload.**
  The no-provider scenario is about 90 ms slower at p50 than the baseline.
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
| No provider | 0.068 | 0.100 | 0.206 |
| OpenTelemetry | 0.118 | 0.247 | 0.319 |
| Langfuse | 0.247 | 0.471 | 0.649 |

## Environment

| | |
| --- | --- |
| CPU | Intel Core Ultra 7 265HX |
| OS | Windows 11 |
| Python | 3.15.2 |
| Packages | agxai 2.0.1 development worktree (unreleased changes), langgraph 1.3.3, opentelemetry-sdk 1.46.1, langfuse 5.3.0 |
| Measured | 2026-12-14 |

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
