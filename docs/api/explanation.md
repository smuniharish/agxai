# Explanation engines

Engines that render an `Explanation` from a policy-filtered
`ExplanationContext`. The structured engine is the default. See
[Explanations](../guide/concepts/explanations.md) and
[LLM-phrased explanations](../guide/how-to/llm-explanations.md).

```python
from agxai import (
    ExplanationEngine,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    XAIConfig,
    XAIRuntime,
)

runtime = XAIRuntime(XAIConfig(llm_explanation_enabled=True))
runtime.register(LLMExplanationEngine(LLMExplanationEngineConfig(model=chat_model, enabled=True)))
```

::: agxai.explanation.engines.StructuredExplanationEngine

::: agxai.explanation.engines.LLMExplanationEngine

::: agxai.explanation.engines.ExplanationDraft
