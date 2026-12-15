# Disclosure and explanations

Read this file when audiences must see different explanations, or when a model should select approved text. Copy `assets/test_disclosure_policy.py` into the project's tests and adapt it.

## Different explanations per audience

A `PolicyProvider` decides which explanation sections each audience may see.
Withheld sections are announced in `explanation.disclosure`.

```python
from agxai import (
    Audience,
    ExplanationContext,
    PolicyAction,
    PolicyDecision,
    PolicyProvider,
)


class CustomerSafePolicy(PolicyProvider):
    """End users see the outcome and reasons; other audiences see everything."""

    async def evaluate(self, context: ExplanationContext) -> PolicyDecision:
        end_user = context.audience == Audience.END_USER
        return PolicyDecision(
            context=context.execution.context,
            policy_id="customer-safe",
            action=PolicyAction.EXPOSE,
            allowed=True,
            audience=context.audience,
            denied_fields={"contributing_factors", "supporting_evidence"} if end_user else set(),
            withhold_related=False,
            reason="Customers receive the outcome and reasons only." if end_user else None,
        )


runtime.register(CustomerSafePolicy())
```

- Withholding `contributing_factors` also removes factor values from
  `reasons`.
- `allowed_fields`, when non-empty, is an allowlist of sections.
- By default, any applicable restriction beyond the built-in raw-content and
  private-memory restrictions withholds the entire explanation. The LLM and
  custom engines are not called. Set `withhold_related=False` only when partial
  disclosure has been explicitly reviewed and is intended.
- Test every audience, and check the serialized explanation for values that
  must never appear. Start from `assets/test_disclosure_policy.py`.

## LLM-phrased explanations

The structured engine is deterministic and needs no model. To have a model
select from approved sentences, both opt-ins are required:

```python
from agxai import (
    ExplanationEngine,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    XAIConfig,
    XAIRuntime,
)

runtime = XAIRuntime(XAIConfig(llm_explanation_enabled=True, operation_timeout_seconds=60))
runtime.register(
    LLMExplanationEngine(LLMExplanationEngineConfig(model=model, enabled=True, timeout=45))
)
```

The model receives only the approved summary and reasons, schema, and fixed
instructions. It must copy the summary and select only complete approved
reasons; no separate evidence, metadata, or policy details are sent. Free-form
paraphrases and model disclosure notes are rejected. When a policy restricts
any field, the default is to withhold the whole explanation and skip the model.
If `withhold_related=False` explicitly opts into partial disclosure, checks for
common normalized and encoded forms do not
detect every semantic inference or arbitrary encoding. An invalid or late reply raises
`XAIInstrumentationError`, so keep a structured fallback.
