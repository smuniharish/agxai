# Policies

Three controls decide what is recorded and who may see it:

| Control | Applies to | Default |
| --- | --- | --- |
| [Redaction](#redaction) | Captured state, metadata, and other supported values | Deterministic credential patterns |
| [Capture policy](#capture-policy) | Each event, before it is recorded, stored, or emitted | Records everything |
| [Exposure policy](#exposure-policy) | Each explanation, per audience | Shows decision facts; notes that raw content and private memory are never included |

![The capture pipeline](../../assets/diagrams/capture-pipeline.png)

Policies decide what explanations disclose. They do not authenticate users:
your application decides who the audience is before it asks for an
explanation.

## Redaction

Captured values and prebuilt semantic artifacts are validated and sanitized
before dispatch. The caller's artifact is not modified. No caller-supplied
flag bypasses this boundary.

Direct dispatch through a runtime's plugin manager also checks that the
artifact matches a run issued by that runtime and applies its configured
redaction patterns. Use `runtime.record_artifact(..., run=run)` to add an
`AttributionResult`, `Explanation`, or `PolicyDecision` to the run as well as
dispatch it. A standalone `PluginManager`
sanitizes artifacts but cannot establish runtime ownership. These checks are
not authentication: runtime owners and registered plugins are trusted code.

**It redacts credential-named keys.** A mapping key is treated as a credential when any
dot-separated part of it, after normalization (camelCase, `-`, and spaces become
`_`; case is ignored), equals a credential name or ends with `_<name>`. The
names are `password`, `passwd`, `passphrase`, `secret`, `token`, `api_key`,
`apikey`, `auth`, `authorization`, `bearer`, `cookie`, `set_cookie`,
`credential(s)`, `private_key`, `client_secret`, `access_token`,
`refresh_token`, `auth_token`, `session_token`, `secret_key`, `jwt`, `dsn`, and
`connection_string`.

- Credential-named keys: `Authorization`, `x-api-key`, `OPENAI_API_KEY`, `accessToken`,
  `basic_auth`, `headers.authorization`, `db_password`
- Not matched as credential names: `token_usage`, `max_tokens`, `author`, `oauth_provider`,
  `secretary`, `keyword`

The value of a credential key is replaced with `"[not captured]"`. Obvious
credential assignments, bearer/basic authorization, common key shapes and
passwords in URLs are also redacted in strings. Textual authorization and
cookie headers are withheld through the end of their line, because they may
contain multiple credential-bearing fields.

**It makes values JSON-safe.** Real output for a mixed input:

```json
{
  "when": "2026-01-02T03:04:05+00:00",
  "id": "12345678-1234-5678-1234-567812345678",
  "amount": "9200.50",
  "path": "/srv/models/fraud.onnx",
  "tier": "gold",
  "blob": "<3 bytes>",
  "tags": ["a", "b"],
  "ratio": "nan",
  "limit": "inf",
  "login": {"user": "ana", "password": "[not captured]"},
  "point": {"x": 1, "token": "[not captured]"},
  "headers": {"Authorization": "[not captured]", "Accept": "json"},
  "cyclic": {"name": "loop", "self": "[circular reference]"}
}
```

Datetimes, UUIDs, decimals, and paths become strings. Enums become their value,
and bytes become their length. Sets are sorted. Pydantic models and dataclasses
become mappings, redacted the same way. Non-finite floats become `"nan"` or
`"inf"`, reference cycles are cut, and nesting deeper than 32 levels becomes
`"[max depth exceeded]"`.

Unsupported objects and serialization failures produce type-only placeholders,
not arbitrary object representations. `XAIConfig(redact_emails=True,
redact_phone_numbers=True, redaction_patterns=(...))` enables additional
best-effort patterns. These rules cannot recognize every credential, encoding,
or personal identifier and are not comprehensive PII detection. Use the
[capture mode](../../getting-started/configuration.md#state-capture) and a
capture policy to keep unwanted data out of the records.

## Capture policy

A `CapturePolicy` sees every event before it is recorded and returns a
`PolicyDecision` whose `allowed` flag decides whether the event is kept. A
dropped event is kept nowhere: not in the store, not in the observability
backend, and not in the run's `Execution`.

```python
from agxai import CapturePolicy, PolicyAction, PolicyDecision


class NoStateValuesForEU(CapturePolicy):
    """EU tenants: record which nodes ran, but not the state values they changed."""

    async def evaluate(self, event) -> PolicyDecision:
        drop = event.event_type == "state.transition" and event.context.tenant_id.startswith("eu-")
        return PolicyDecision(
            context=event.context,
            policy_id="eu-data-minimization",
            action=PolicyAction.CAPTURE,
            allowed=not drop,
        )


runtime.register(CapturePolicy, NoStateValuesForEU())
```

Running the same one-node graph for two tenants:

```text
us-bank: nodes=['classify'] state_transitions=1
eu-bank: nodes=['classify'] state_transitions=0
```

If the capture policy itself raises or times out, the event is **not**
captured, and the error is handled according to the
[failure mode](../../getting-started/configuration.md#failure-modes).

## Exposure policy

When an explanation is requested, the registered `PolicyProvider` evaluates
`PolicyAction.EXPOSE` for the audience and returns a `PolicyDecision`. The
explanation engines withhold a field when:

- `allowed` is `False`. Every section is withheld.
- the section is in `denied_fields`.
- `allowed_fields` is not empty and does not name the section, so the field
  works as an allowlist.

Denials override allows across applicable policies. Supported field names are
`summary`, `selected_action`, `decision_type`, `candidate_actions`, `reasons`,
`contributing_factors`, `factor_values`, `supporting_evidence`,
`evidence_descriptions`, `attribution`, `confidence`, `execution_status`,
`context`, `audience`, `id`, `timestamp`, `metadata`, and `disclosure`.
Required denied fields use placeholders: a redacted audience, zero UUID, or
epoch timestamp. Schema version remains a fixed structural constant.
When disclosure notes are allowed,
the engines add safe notes and policy reasons. Default `private_memory`,
`raw_content`, and `content_reference` restrictions cannot be overridden.
Policy decisions must belong to the same application, tenant, graph, and run;
the registered provider's action and audience must match the request.

By default, when an applicable policy restricts any exposure field beyond the
built-in raw-content and private-memory restrictions, the engine withholds the
entire explanation. This prevents inference from other fields, metadata,
context, policy reasons, or generated text. No LLM or custom explanation
engine is called in this mode.

### Combining policies

Exposure decisions are combined in one place, deterministically, and the
result does not depend on the order of the policies:

| Situation | Result |
| --- | --- |
| No applicable policy | Every field is shown except the built-in `private_memory`, `raw_content`, and `content_reference` restrictions. |
| A policy has `allowed=False` | Every field is withheld, whatever other policies allow. |
| One policy allows a field, another denies it | The field is withheld; denial always wins. |
| Several policies have `allowed_fields` | A field is shown only if every allowlist names it and no policy denies it. |
| Any policy has `withhold_related=True` and any policy restricts a field | The whole explanation is withheld, even when the restriction comes from a policy with `withhold_related=False`. |
| A policy is for another audience or action | It is ignored. |
| Policy evaluation raises, times out, or returns a mismatched decision | `explain` raises `XAIInstrumentationError` in every failure mode; no explanation is returned. |

### Whole-explanation withholding

When `withhold_related=True` (the default) and any applicable policy denies a
field, returns `allowed=False`, or uses an allowlist, AGXAI returns a generic
explanation without decision or execution details. This avoids semantic
inference through fields such as `risk=0.91` or evidence saying "review above
0.8" when `selected_action` is restricted. It also avoids sending restricted
input to LLMs and custom engines. Built-in denials of `private_memory`,
`raw_content`, and `content_reference` alone do not trigger this mode.

```python
PolicyDecision(
    context=context.execution.context,
    policy_id="no-inference",
    action=action,
    allowed=True,
    audience=context.audience,
    denied_fields={"selected_action"},
)
```

Setting `withhold_related=False` is an explicit opt-out that preserves
individually authorized fields. That mode uses deterministic matching and
bounded common-encoding checks, but cannot detect every paraphrase, arbitrary
encoding, or inference from a separately authorized value. Use it only after
reviewing all fields visible to that audience. See the
[disclosure boundary](../../architecture/disclosure-policy.md) for its limits.

The default `DefaultPolicyProvider` allows every section and records that raw
content and private memory are never exposed. Real output for an end user:

```json
{
  "policy_id": "default-exposure",
  "action": "expose",
  "allowed": true,
  "audience": "end_user",
  "reason": "Private memory and raw content are withheld by default.",
  "allowed_fields": [],
  "denied_fields": ["content_reference", "private_memory", "raw_content"],
  "withhold_related": false,
  "metadata": {}
}
```

The default provider opts out only for its built-in raw-content and
private-memory denials, which do not add those values to explanations. To
deliberately permit partial disclosure for other restrictions, set
`withhold_related=False` in your own `PolicyProvider` and review each audience:

```python
class CustomerSafePolicy(PolicyProvider):
    """End users see the outcome and reasons; other audiences see everything."""

    async def evaluate(self, context: ExplanationContext, action: PolicyAction) -> PolicyDecision:
        end_user = context.audience == Audience.END_USER
        return PolicyDecision(
            context=context.execution.context,
            policy_id="customer-safe",
            action=action,
            allowed=True,
            audience=context.audience,
            denied_fields={"contributing_factors", "supporting_evidence"} if end_user else set(),
            withhold_related=False,
            reason="Customers receive the outcome and reasons only." if end_user else None,
        )


runtime.register(PolicyProvider, CustomerSafePolicy())
```

The [Explanations](explanations.md#example-two-audiences-one-decision) page
shows what this policy produces for an auditor and for a customer. To verify a
policy across every audience, see
[Test disclosure policies](../how-to/disclosure-policies.md).
