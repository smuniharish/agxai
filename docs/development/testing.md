# Testing

The default test run needs no services, no network, and no API keys. Live
suites run against real backends when you point them at one.

## Everyday commands

```bash
uv sync --all-extras --all-groups
uv run pytest                                              # the full offline suite
uv run pytest --cov=agxai --cov-branch             # with coverage (kept at 100%)
uv run ruff check . && uv run ruff format --check .        # lint and formatting
uv run pyrefly check                                       # type checking
```

Warnings are errors: pytest runs with `filterwarnings = ["error"]`, so a new
deprecation warning from the package or a dependency fails the suite until it
is fixed. Ignores are narrow and name the third-party warning they silence.

## Layout

| Directory | Covers |
| --- | --- |
| `tests/unit` | Models, configuration, registry, redaction, plugins |
| `tests/runtime` | The run lifecycle, recording, failure modes, concurrency, the sync bridge |
| `tests/integrations` | Framework ABC lifecycle, sync/async capture, nesting, concurrency, error propagation, and core imports with frameworks blocked |
| `tests/integrations/langgraph` | Instrumentation of real LangGraph graphs: every entry point, output version, and stream mode; nodes, state, tools, retrievers; interrupts, static breakpoints, checkpoints, and resumed runs; subgraphs, `Send`, the functional API, node caching, `create_agent` |
| `tests/attribution`, `tests/explanation` | Attribution math, explanation content, disclosure, the LLM engine with stub models |
| `tests/storage` | The in-memory store, including a stateful property test and the store conformance kit |
| `tests/observability` | Adapters against the Langfuse and OpenTelemetry SDKs |
| `tests/examples` | Every example script, the PostgreSQL store example, and the README and documentation quickstarts |
| `tests/skill` | Both Agent Skills: the reference validator, links, evals, the setup check, the store check, and the templates |
| `tests/benchmarks` | Performance regression bounds, and a smoke run of the overhead benchmark |
| `tests/live` | The LLM explanation engine against a real model |

The in-memory store and the live PostgreSQL store both run
`agxai.testing.ProvenanceStoreContract`, the same conformance kit a custom
store should run; see [Storage](../architecture/storage.md#testing-a-store).

## Measuring overhead

`scripts/benchmark_overhead.py` reports p50, p95, and p99 latency and peak
traced memory for a five-node graph, uninstrumented and instrumented with
each observability provider, plus how long each adapter's `emit` holds the
event loop per event. OpenTelemetry and Langfuse export through their real
batch processors into an in-memory exporter, so nothing leaves the machine.

```bash
uv run python scripts/benchmark_overhead.py --runs 500 --events 5000
```

Compare scenarios against `baseline` on the same machine; absolute numbers
vary between machines. `tests/benchmarks` runs the script with small counts
and generous bounds, so it catches order-of-magnitude regressions only.

## Property-based tests

[Hypothesis](https://hypothesis.readthedocs.io) checks invariants over
generated inputs. For example:

- redaction always returns JSON-safe data, is idempotent, and never keeps a
  credential-named value at any depth;
- every canonical event, and an execution holding every kind of record,
  survives a JSON round trip;
- normalized attribution always sums to 1, and attribution weights are the
  shares of each source;
- every withheld section is announced, and invalid LLM replies are rejected
  with `ValueError`, never another error;
- events of one run stay strictly ordered under concurrent recording;
- the in-memory store behaves like a simple model under random sequences of
  writes and queries, and pagination partitions query results.

Three profiles are registered:

| Profile | Use |
| --- | --- |
| `default` | Local runs: 100 examples per test, no deadline |
| `ci` | Continuous integration: 300 examples, derandomized, failing examples printed for reproduction |
| `thorough` | Before a release: 2,000 examples per test |

```bash
HYPOTHESIS_PROFILE=ci uv run pytest
HYPOTHESIS_PROFILE=thorough uv run pytest tests/unit tests/storage
```

## Markers

| Marker | Selects |
| --- | --- |
| `examples` | Tests that run the scripts under `examples/` |
| `live` | Tests that need an external service |
| `postgres` | Tests that need `XAI_TEST_POSTGRES_DSN` |
| `benchmark` | Performance regression tests |

`uv run pytest -m "not live and not postgres"` runs everything that never
touches the network.

## Live suites

Each live suite is skipped unless its environment variables are set. Each one
checks the actual service response, not just that a call did not raise. The
OpenTelemetry test checks successful OTLP export acknowledgments, not durable
storage; Langfuse reads observations back through its API.

| Suite | Environment variables |
| --- | --- |
| `tests/examples/test_postgres_store_live.py` | `XAI_TEST_POSTGRES_DSN` |
| `tests/observability/test_otel_live.py` | `XAI_TEST_OTEL_ENDPOINT` (an OTLP/HTTP endpoint) |
| `tests/observability/test_langfuse_live.py` | `XAI_TEST_LANGFUSE_HOST`, `XAI_TEST_LANGFUSE_PUBLIC_KEY`, `XAI_TEST_LANGFUSE_SECRET_KEY` |
| `tests/live/test_llm_explanation_live.py` and the model-backed examples | `XAI_TEST_LLM_API_KEY`, optionally `XAI_TEST_LLM_BASE_URL` and `XAI_TEST_LLM_MODEL` |

The model-backed examples and the LLM explanation engine also run in every
normal test run, offline: `tests/fakes.py` provides `ScriptedChatModel`, a
LangChain `GenericFakeChatModel` that accepts tool binding and replays the
replies a real model would give. The live variants above then only confirm
that a real provider behaves the same way.

### How each example is tested

| Example | In every normal run | Needs for a real run |
| --- | --- | --- |
| `custom_framework.py`, `minimal_langgraph.py`, `fraud_review.py`, `retrieval_and_tools.py`, `canonical_model_gallery.py`, `failure_modes.py`, `human_in_the_loop.py`, `multi_agent_retry_correlation.py`, `explanation_disclosure_matrix.py` | Executed as written | Nothing |
| `create_agent_decision_explanation.py`, `create_agent_inside_node.py`, `deepagents_agent.py` | Executed with a scripted model | A model API key (live suite above) |
| `mcp_playwright_tool_agent.py` | Executed with the MCP client, tools, and model mocked | Node.js 20+, a browser, network access, and a model API key; run manually as described in [MCP tools](../examples/mcp-tools.md#testing) |
| `postgres_store.py` | Its store class is tested against a fake connection pool; the script itself is not run | A PostgreSQL server (`XAI_TEST_POSTGRES_DSN`) |

To run PostgreSQL and an OpenTelemetry Collector locally with Docker or Podman,
first save this collector configuration as `otel.yaml`:

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug: {}
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
```

```bash
docker run -d --name xai-postgres -e POSTGRES_PASSWORD=xai -e POSTGRES_DB=xai \
    -p 127.0.0.1:55432:5432 postgres:18-alpine
docker run -d --name xai-otel -p 127.0.0.1:4318:4318 \
    -v "$PWD/otel.yaml:/etc/otel.yaml:ro" \
    otel/opentelemetry-collector:latest --config=/etc/otel.yaml

export XAI_TEST_POSTGRES_DSN=postgresql://postgres:xai@localhost:55432/xai
export XAI_TEST_OTEL_ENDPOINT=http://localhost:4318
uv pip install opentelemetry-exporter-otlp-proto-http
uv run pytest -m "live or postgres"
```

For Langfuse, run a self-hosted instance (see the
[Langfuse self-hosting guide](https://langfuse.com/self-hosting)) and create a
project key. Use disposable test services only: PostgreSQL tests truncate
`agxai_records` in the configured database. Never point them at production.

## Live LLM evaluation

`scripts/run-live-llm-evaluation.py` runs the LLM explanation engine over fixed
scenarios and reports schema validity, grounding against expected terms, policy
safety, and latency:

```bash
export OPENAI_API_KEY=...          # never pass keys as command-line arguments
uv run python scripts/run-live-llm-evaluation.py --model gpt-4o-mini
```

Use `--base-url` (or `OPENAI_BASE_URL`) for OpenAI-compatible endpoints. Reports
are written as JSON and Markdown under `reports/live-llm-evaluation/`, which is
ignored by git. The results are repeatable engineering checks, not a
statistical claim about model accuracy.

## Documentation

```bash
uv run zensical build --strict           # fails on broken links and references
uv run python scripts/check_site_links.py # also checks links rendered from docstrings
node scripts/render-diagrams.mjs        # re-render diagrams after editing diagrams/*.mmd
node scripts/render-diagrams.mjs --check
```

Diagrams are rendered with Mermaid CLI 12.2.0, installed globally
(`npm install --global --allow-scripts=puppeteer @mermaid-js/mermaid-cli@12.2.0`,
Node.js 22.13 or later). The check needs only Node.js, and fails when a
rendered image is missing, stale, or has no source.
