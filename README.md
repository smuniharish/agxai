<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/agxai/master/docs/assets/logo.svg" alt="agxai logo" width="96">
</p>

<h1 align="center">agxai</h1>

<p align="center">
  <a href="https://github.com/smuniharish/agxai/actions/workflows/ci.yml"><img src="https://github.com/smuniharish/agxai/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://agxai.readthedocs.io/"><img src="https://readthedocs.org/projects/agxai/badge/?version=latest" alt="Documentation"></a>
  <a href="https://pypi.org/project/agxai/"><img src="https://img.shields.io/pypi/v/agxai.svg" alt="PyPI"></a>
  <a href="https://pypi.org/project/agxai/"><img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg" alt="Python 3.12 | 3.13 | 3.14 | 3.15"></a>
  <img src="https://img.shields.io/badge/coverage-100%25-brightgreen.svg" alt="Coverage 100%">
  <img src="https://img.shields.io/badge/typing-typed-blue.svg" alt="Typed">
  <a href="https://github.com/smuniharish/agxai/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

**Recorded evidence, decisions, and audience-safe explanations for AI agents.**

agxai records what your agent ran, the evidence it used and the decisions it
made, then explains each decision to the reader asking: in full for an
auditor, with internal scores withheld for a customer. LangGraph and LangChain
support ships as an optional extra, and any other framework connects through
one ABC.

<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/agxai/master/docs/assets/diagrams/architecture-overview.png" alt="agxai architecture" width="720">
</p>

## Why agxai

An agent routes a payment to human review. The customer asks why, and so does
an auditor. Today the usual answers fall short:

- **Traces show what ran, not why.** Langfuse and OpenTelemetry
  record spans, latency and tokens. They don't record which evidence a decision
  rested on, or which alternatives were rejected.
- **Asking the model to explain itself gives a story, not evidence.** A
  rationale written after the fact can't be traced back to recorded facts.
- **Different readers need different answers.** An auditor needs the fraud
  score and its source; a customer must not see it. Redacting by hand in each
  endpoint is easy to get wrong.
- **Explainability code ends up tied to one framework.** Moving from LangGraph
  to another framework means rewriting it.

How agxai addresses each one:

| Problem                           | What agxai does                                                                                                                         |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Traces don't say why              | Records evidence, decisions, alternatives and provenance as typed, versioned data, next to the execution it captures automatically      |
| Self-explanations aren't evidence | Builds explanations from recorded facts without requesting or inferring a model's private reasoning                                     |
| Audiences need different views    | A disclosure policy controls explanation fields; disclosure notes are included when permitted                                           |
| Code tied to one framework        | A framework-neutral core; LangGraph and LangChain are an optional extra, and other frameworks plug in through `FrameworkInstrumentor` |

agxai doesn't replace your tracing. Its events can be sent to Langfuse or any
OpenTelemetry backend and joined to your traces by run and trace ID.

## Highlights

- **Drop-in LangGraph and LangChain capture.** `runtime.instrument(graph)`
  records `invoke`, `stream`, `batch`, `batch_as_completed`, `transform` and
  `astream_events` (v1 and v2), sync and async, with inputs, outputs and
  exceptions unchanged. LangGraph's experimental v3 streaming (`stream_events`,
  `astream_events(version="v3")`) and the deprecated `astream_log` are not
  recorded; see [Supported calls](docs/integrations/langgraph.md#supported-calls).
  It works with `StateGraph`, the functional API, `create_agent`, `deepagents`,
  subgraphs and MCP tools.
- **Human-in-the-loop aware.** Interrupts and resumes are recorded with the
  reviewer's answer, and a resumed run is linked to the checkpoint and run it
  continues, even across processes.
- **Explanations from records.** Heuristic attribution scores the recorded
  factors and evidence; it does not establish causal influence.
- **Per-audience disclosure.** Developers, auditors, business owners and end
  users each get what their policy allows.
- **Safe by default.** Captured state and metadata have credential-named keys
  redacted, explanations fail closed, model-assisted selection needs two opt-ins,
  and instrumentation failures never break your graph unless you ask them to.
  See the [redaction limits](docs/guide/concepts/policies.md#redaction).
- **Extensible through ABCs.** Subclass `FrameworkInstrumentor` for Agno,
  CrewAI or your own loop, and `ProvenanceStore` for your database. A complete
  PostgreSQL store is included as an example.
- **Small and typed.** The core depends only on Pydantic, ships type hints,
  and is tested on Python 3.12 to 3.15 with 100% statement and branch coverage.

## Installation

```bash
pip install "agxai[langgraph]"   # with LangGraph and LangChain
pip install agxai                # core only, for any other framework
```

Optional extras:

| Extra          | Adds                                                                |
| -------------- | ------------------------------------------------------------------- |
| `langgraph`  | LangGraph 1.x and LangChain Core 1.x instrumentation                |
| `langfuse`   | `LangfuseObservability`                                           |
| `otel`       | `OpenTelemetryObservability`                                      |
| `llm-openai` | Model-assisted selection of approved text with `langchain-openai` |
| `all`        | Every extra above                                                   |

## Quickstart

A payment-review node records the fraud score as evidence and routes the
payment to human review. The same decision is then explained to an auditor and
to the customer, whose policy withholds the score. The policy sets
`withhold_related=False` to opt into partial disclosure, so check that the
fields left visible don't reveal the score indirectly:

```python
import asyncio
from typing import TypedDict

from langgraph.graph import START, StateGraph

from agxai import (
    Audience,
    DecisionFactorInput,
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    ExplanationRequest,
    PolicyAction,
    PolicyDecision,
    PolicyProvider,
    XAIConfig,
    XAIRuntime,
)


class HideScoresFromCustomers(PolicyProvider):
    async def evaluate(self, context):
        hidden = {"contributing_factors", "supporting_evidence"}
        return PolicyDecision(
            context=context.execution.context,
            policy_id="hide-scores",
            action=PolicyAction.EXPOSE,
            allowed=True,
            audience=context.audience,
            denied_fields=hidden if context.audience == Audience.END_USER else set(),
            withhold_related=False,
        )


runtime = XAIRuntime(XAIConfig(application_id="payments"))
runtime.register(HideScoresFromCustomers())


class Payment(TypedDict, total=False):
    amount: float
    route: str


async def review(state: Payment) -> Payment:
    score = await runtime.record_evidence(
        EvidenceInput(evidence_type=EvidenceType.TOOL_RESULT, summary="Fraud model scored 0.91.")
    )
    await runtime.record_decision(
        DecisionInput(
            selected_action="HUMAN_REVIEW",
            decision_type=DecisionType.ROUTING,
            candidate_actions=["AUTO_APPROVE", "HUMAN_REVIEW"],
            factors=[DecisionFactorInput(name="fraud_score", value=0.91, evidence_ids=[score.id])],
            evidence_ids=[score.id],
        )
    )
    return {"route": "HUMAN_REVIEW"}


graph = runtime.instrument(StateGraph(Payment).add_node(review).add_edge(START, "review").compile())


async def main() -> None:
    try:
        with runtime.collect_runs() as runs:
            await graph.ainvoke({"amount": 9200.0})
        (run,) = runs
        for audience in (Audience.AUDITOR, Audience.END_USER):
            explanation = await runtime.explain_decision(
                ExplanationRequest(decision_id=run.decisions[0].id, audience=audience)
            )
            print(f"[{audience}]", *explanation.reasons, *explanation.disclosure, sep="\n  ")
    finally:
        await runtime.close()


asyncio.run(main())
```

Output:

```text
[auditor]
  Selected action: HUMAN_REVIEW.
  Alternatives considered: AUTO_APPROVE.
  Factor fraud_score was 0.91.
[end_user]
  Selected action: HUMAN_REVIEW.
  Alternatives considered: AUTO_APPROVE.
  Contributing factors are withheld by policy.
  Supporting evidence is withheld by policy.
```

The [quickstart](https://agxai.readthedocs.io/en/latest/getting-started/quickstart/)
builds a two-node version step by step.

### Your own framework

The core has no framework dependency. Wrap your agent's entry point in
`capture(StartRunRequest())` and record evidence and decisions as above:

```python
from agxai import FrameworkInstrumentor, StartRunRequest


class AgentInstrumentor(FrameworkInstrumentor[Agent, Agent]):
    def instrument(self, target: Agent) -> Agent:
        async def call(amount: float) -> str:
            async with self.capture(StartRunRequest()):
                return await target(amount)

        return call


agent = AgentInstrumentor(runtime).instrument(review)
```

See the [custom framework guide](https://agxai.readthedocs.io/en/latest/integrations/custom-frameworks/).

### Your own database

Records are kept in memory by default. Subclass `ProvenanceStore` and register
it; `agxai.testing.ProvenanceStoreContract` checks your store against the
contract:

```python
from agxai import ProvenanceStore


class MyStore(ProvenanceStore):
    async def write(self, item): ...
    async def get(self, lookup): ...
    def query(self, query): ...
    async def children(self, lookup): ...
    async def parents(self, lookup): ...
    async def delete_run(self, context): ...


runtime.register(MyStore())
```

See the [PostgreSQL store example](https://agxai.readthedocs.io/en/latest/examples/postgres-store/).

To erase a finished run, call
`await runtime.delete_run(DeleteRunRequest(context=run.execution.context))`. It deletes
the run from the store and from every plugin or observability provider that
supports deletion, and reports each place as completed, unsupported, or
failed. Tracing backends, backups, and earlier exports are not erased; see
[Deleting a run](https://agxai.readthedocs.io/en/latest/architecture/storage/#deleting-a-run).
`delete_run` does not check who is asking: authorize the caller for the
tenant and run before calling it.

## Benchmarks

A five-node LangGraph graph, 50 runs per scenario, with the default in-memory
store and `tracemalloc` running:

| Scenario              | p50 ms | p95 ms | Added at p50 |
| --------------------- | -----: | -----: | -----------: |
| Without agxai         |  11.60 |  12.65 |              |
| agxai, no provider    | 103.26 | 113.11 |     +91.7 ms |
| agxai + OpenTelemetry | 127.41 | 140.17 |    +115.8 ms |
| agxai + Langfuse      | 136.10 | 160.57 |    +124.5 ms |

Measured on one machine; see
[Benchmarks](https://agxai.readthedocs.io/en/latest/benchmarks/) for the method,
memory use and how to reproduce.

## Downloads

<p>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527agxai%2527%2BFORMAT%2BJSON&query=%24.data%5B0%5D.v&label=downloads&color=blue&cacheSeconds=3600" alt="Total downloads"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527agxai%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfWeek%2528today%2528%2529%252C%2B1%2529%2BFORMAT%2BJSON&query=%24.data%5B0%5D.v&label=this+week&color=blue&cacheSeconds=3600" alt="Downloads this week"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527agxai%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfMonth%2528today%2528%2529%2529%2BFORMAT%2BJSON&query=%24.data%5B0%5D.v&label=this+month&color=blue&cacheSeconds=3600" alt="Downloads this month"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527agxai%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfYear%2528today%2528%2529%2529%2BFORMAT%2BJSON&query=%24.data%5B0%5D.v&label=this+year&color=blue&cacheSeconds=3600" alt="Downloads this year"></a>
</p>
<p>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528toString%2528y%2529%252C%2B%2527%253A%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2BtoYear%2528date%2529%2By%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527agxai%2527%2BGROUP%2BBY%2By%2BORDER%2BBY%2By%2529%2BFORMAT%2BJSON&query=%24.data%5B0%5D.v&label=by+year&color=blue&cacheSeconds=3600" alt="Downloads by year"></a>
</p>
<p>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'A%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20A&color=blue&cacheSeconds=3600" alt="Downloads from countries A"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'B%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20B&color=blue&cacheSeconds=3600" alt="Downloads from countries B"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'C%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20C&color=blue&cacheSeconds=3600" alt="Downloads from countries C"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'D%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20D&color=blue&cacheSeconds=3600" alt="Downloads from countries D"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'E%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20E&color=blue&cacheSeconds=3600" alt="Downloads from countries E"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'F%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20F&color=blue&cacheSeconds=3600" alt="Downloads from countries F"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'G%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20G&color=blue&cacheSeconds=3600" alt="Downloads from countries G"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'H%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20H&color=blue&cacheSeconds=3600" alt="Downloads from countries H"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'I%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20I&color=blue&cacheSeconds=3600" alt="Downloads from countries I"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'J%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20J&color=blue&cacheSeconds=3600" alt="Downloads from countries J"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'K%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20K&color=blue&cacheSeconds=3600" alt="Downloads from countries K"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'L%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20L&color=blue&cacheSeconds=3600" alt="Downloads from countries L"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'M%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20M&color=blue&cacheSeconds=3600" alt="Downloads from countries M"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'N%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20N&color=blue&cacheSeconds=3600" alt="Downloads from countries N"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'P%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20P&color=blue&cacheSeconds=3600" alt="Downloads from countries P"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'R%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20R&color=blue&cacheSeconds=3600" alt="Downloads from countries R"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'S%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20S&color=blue&cacheSeconds=3600" alt="Downloads from countries S"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'T%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20T&color=blue&cacheSeconds=3600" alt="Downloads from countries T"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'U%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20U&color=blue&cacheSeconds=3600" alt="Downloads from countries U"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/agxai"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat(groupArray(concat(country_code%252C%2520'%2520'%252C%2520toString(c)))%252C%2520'%2520%257C%2520')%2520v%2520FROM%2520(SELECT%2520country_code%252C%2520sum(count)%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D'agxai'%2520AND%2520country_code%2520LIKE%2520'V%2525'%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC)%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=countries%20V&color=blue&cacheSeconds=3600" alt="Downloads from countries V"></a>
</p>

The counts come from the public ClickHouse PyPI dataset, which refreshes daily
and may be about a day behind. Shields caches badge images for up to an hour;
GitHub may cache them longer. Weeks start on Monday (UTC). For interactive
charts, visit the [ClickPy dashboard](https://clickpy.clickhouse.com/dashboard/agxai).

## Examples

Complete programs in [`examples/`](https://github.com/smuniharish/agxai/tree/master/examples),
each run in CI with its output checked:

- [Fraud review: full explanation](https://agxai.readthedocs.io/en/latest/examples/full-explanation/)
- [Human-in-the-loop](https://agxai.readthedocs.io/en/latest/examples/interrupt-hitl/)
- [Multi-agent retries and correlation](https://agxai.readthedocs.io/en/latest/examples/multi-agent-retry/)
- [Disclosure matrix](https://agxai.readthedocs.io/en/latest/examples/disclosure-matrix/)
- [Custom framework](https://agxai.readthedocs.io/en/latest/examples/custom-framework/)
- [PostgreSQL store](https://agxai.readthedocs.io/en/latest/examples/postgres-store/)

## Documentation

Full documentation: **[agxai.readthedocs.io](https://agxai.readthedocs.io/)**

- [Getting started](https://agxai.readthedocs.io/en/latest/getting-started/)
- [User guide](https://agxai.readthedocs.io/en/latest/guide/)
- [Integrations](https://agxai.readthedocs.io/en/latest/integrations/)
- [API reference](https://agxai.readthedocs.io/en/latest/api/)

Two [Agent Skills](https://agxai.readthedocs.io/en/latest/agent-skills/) teach
coding agents such as Claude Code, Codex, Cursor and GitHub Copilot to use
agxai correctly. `agxai` integrates it into your application, and
`agxai-extend` writes instrumentors for other frameworks and stores for your
database:

```bash
npx skills add smuniharish/agxai
```

agxai follows semantic versioning: minor releases add features without
breaking your code or your stored records. Major releases, such as 2.0, can
change the public API; 2.x still reads records written by 1.x. Changes are
listed in the [changelog](https://github.com/smuniharish/agxai/blob/master/CHANGELOG.md).

## Contributing

Contributions are welcome. See
[CONTRIBUTING.md](https://github.com/smuniharish/agxai/blob/master/CONTRIBUTING.md)
for the development setup and checks, and
[SECURITY.md](https://github.com/smuniharish/agxai/blob/master/SECURITY.md)
to report a vulnerability.

## License

Apache License 2.0. See
[LICENSE](https://github.com/smuniharish/agxai/blob/master/LICENSE).
