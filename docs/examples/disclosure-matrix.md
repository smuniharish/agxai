# Disclosure matrix

One recorded underwriting decision is explained for every combination of two
exposure policies, the four built-in audiences, and both explanation engines.
Every row is checked against its policy, so a disclosure regression makes the
script fail. Source:
[`examples/explanation_disclosure_matrix.py`](https://github.com/smuniharish/agxai/blob/master/examples/explanation_disclosure_matrix.py).

```bash
uv run python examples/explanation_disclosure_matrix.py
```

## The policies

`PermissivePolicy` discloses everything to everyone. `AudienceScopedPolicy`
gives business and end-user audiences the outcome and reasons only:
this example explicitly opts into partial disclosure with
`withhold_related=False`. Review all authorized fields for inference risks.

```python
RESTRICTED = frozenset({Audience.BUSINESS, Audience.END_USER})


class AudienceScopedPolicy(PolicyProvider):
    async def evaluate(self, context: ExplanationContext, action: PolicyAction) -> PolicyDecision:
        restricted = context.audience in RESTRICTED
        return PolicyDecision(
            context=context.execution.context,
            policy_id="audience-scoped",
            action=action,
            allowed=True,
            audience=context.audience,
            denied_fields={"contributing_factors", "supporting_evidence"} if restricted else set(),
            withhold_related=False,
            reason="Outcome and reasons only." if restricted else "Full disclosure.",
        )
```

Each row registers a policy and an engine, explains the decision, and asserts
the result:

```python
withheld = policy_name == "audience-scoped" and audience in RESTRICTED
assert bool(explanation.contributing_factors) is not withheld
assert len(explanation.supporting_evidence) == (0 if withheld else 2)
```

## Output without a model

```text
audience   policy           engine     factors evidence  summary
developer  permissive       structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
developer  audience-scoped  structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
auditor    permissive       structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
auditor    audience-scoped  structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
business   permissive       structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
business   audience-scoped  structured       0        0  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
end_user   permissive       structured       4        2  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]
end_user   audience-scoped  structured       0        0  The routing decision selected 'MANUAL_REVIEW'.  [0.00s]

8 combinations checked; every row matched its disclosure policy.
```

## Optional live model

With `OPENAI_API_KEY` set, each combination also runs through
`LLMExplanationEngine`. The model must copy the approved summary exactly and
select only approved reasons. A nonconforming response fails the script.

## What to notice

- **The policy, not the engine, decides disclosure.** The LLM rows withhold
  exactly what the structured rows withhold, because withheld sections never
  reach the model.
- **The model selects, it does not authorize or paraphrase.** Accepted summaries,
  attribution and evidence match the deterministic engine's.
- **Run it in CI.** The assertions make the script a regression test for your
  policies; see [Test disclosure policies](../guide/how-to/disclosure-policies.md).
