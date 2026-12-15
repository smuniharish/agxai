# Select approved explanation text with an LLM

The default `StructuredExplanationEngine` produces precise but formulaic text.
`LLMExplanationEngine` asks an injected model to select from sentences already
approved by the structured engine. It must copy the approved summary exactly
and may select only complete approved reasons. Free-form paraphrases are
rejected because their disclosure cannot be verified deterministically.

## Enable it

LLM explanations need two explicit opt-ins: the engine is constructed with
`enabled=True`, and the runtime is configured with `llm_explanation_enabled=True`.
Credentials in the environment never enable anything on their own.

```bash
pip install "agxai[llm-openai]"
```

```python
from langchain_openai import ChatOpenAI

from agxai import (
    ExplanationEngine,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    XAIConfig,
    XAIRuntime,
)

model = ChatOpenAI(model="gpt-4o-mini", temperature=0)
runtime = XAIRuntime(XAIConfig(llm_explanation_enabled=True, operation_timeout_seconds=60))
runtime.register(
    LLMExplanationEngine(LLMExplanationEngineConfig(model=model, enabled=True, timeout=45))
)
```

Any LangChain chat model works, including OpenAI-compatible gateways via
`ChatOpenAI(base_url=...)`, Anthropic, or a local model. The model is injected:
the engine never creates one.

Two async timeouts apply. `timeout` applies to the model call, and the runtime's
`operation_timeout_seconds` (10 seconds by default) also covers the wait for
an instrumentation slot and the explanation step. Neither can interrupt
synchronous work that blocks the event loop. Set both to suit your model's latency.

## Output shape

For a routing decision, an accepted model response can look like:

```json
{
  "summary": "The routing decision selected 'HUMAN_REVIEW'.",
  "reasons": ["Selected action: HUMAN_REVIEW."],
  "disclosure": []
}
```

The exact approved sentences depend on the input and policy.

## What the model receives

A single JSON prompt containing:

- the approved structured summary and approved reasons, and nothing else from
  the record;
- the required output schema and fixed instructions to copy the summary,
  select complete approved reasons, and never provide hidden reasoning.

No separate audience, decision fields, factors, evidence, metadata, or policy
details are sent. Allowed decision facts can still appear within the approved
sentences. Raw content, content references, private memory, state values, and
tool payloads are never included.

## What is kept from the model's reply

The reply must be a JSON object with a `summary` string and optional `reasons`
and `disclosure` arrays; extra fields are rejected. A JSON code fence is
accepted. The prompt asks for all three fields. From the reply:

- `summary` must exactly equal the approved structured summary;
- every reason must exactly match an approved structured reason;
- `disclosure` must be empty; the policy's own notes are retained.

`contributing_factors` and `supporting_evidence` always come from the
structured engine. Input and output have size limits. Evidence and other
captured text are untrusted; model instructions never authorize disclosure.
Cross-field filtering also checks common normalized and encoded forms of
withheld values. By default, any policy restriction withholds
the whole explanation and the model is not called. This prevents a model from
inferring a restricted fact from the remaining fields. Setting
`withhold_related=False` explicitly opts back into partial explanations, where
paraphrases, arbitrary encodings, or facts inferred from separately authorized
fields can remain. See the
[disclosure boundary](../../architecture/disclosure-policy.md).

## When the model fails

A timeout, a provider error, or an invalid reply raises
`XAIInstrumentationError` from `explain` and `explain_decision`, in every
failure mode. The cause is kept in `runtime.errors`. To fall back to the
deterministic text, explain again with a runtime that shares the policy and
attribution providers but keeps the default structured engine:

```python
from agxai import ExplanationRequest

try:
    explanation = await runtime.explain_decision(
        ExplanationRequest(decision_id=decision.id, audience=audience)
    )
except XAIInstrumentationError:
    from agxai import AttributionEngine, ExplanationContext, PolicyProvider, XAIRuntime

    fallback = XAIRuntime()
    fallback.register(runtime.registry.require(PolicyProvider))
    fallback.register(runtime.registry.require(AttributionEngine))
    referenced = set(decision.evidence_ids)
    for factor in decision.factors:
        referenced.update(factor.evidence_ids)
    explanation = await fallback.explain(
        ExplanationContext(
            execution=run.execution,
            decision=decision,
            evidence=[item for item in run.evidence if not referenced or item.id in referenced],
            audience=audience,
        )
    )
```

The fallback has its own registry, so the primary runtime keeps its LLM engine.

## Verify it across audiences

The [disclosure matrix example](../../examples/disclosure-matrix.md) checks
one decision against two policies and all four built-in audiences. Live models
may fail the exact-output contract; test the model you intend to use.
