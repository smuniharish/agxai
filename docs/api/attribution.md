# Attribution engines

Deterministic engines that score how much each decision factor and piece of
evidence contributed to a decision. `HybridAttribution` is the default. See
[Attribution](../guide/concepts/attribution.md) for a worked example.

```python
from agxai import (
    AttributionEngine,
    HybridAttribution,
    HybridAttributionConfig,
    RuleBasedAttribution,
    RuleBasedAttributionConfig,
)

runtime.register(
    HybridAttribution(
        HybridAttributionConfig(
            rule_based=RuleBasedAttribution(
                RuleBasedAttributionConfig(rules={"customer_tenure_years": -0.3})
            ),
            rule_weight=0.7,
            evidence_weight=0.3,
        )
    )
)
```

::: agxai.attribution.engines.HybridAttribution

::: agxai.attribution.engines.RuleBasedAttribution

::: agxai.attribution.engines.AttributionRuleRequest

::: agxai.attribution.engines.EvidenceAttribution
