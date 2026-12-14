# Security

`agxai` records how decisions were made, so its records can be as
sensitive as the decisions themselves. This page lists what the library
protects by default and what a deployment must still decide.

## Built in

- **Credential redaction.** Values under credential-named keys are replaced
  with `"[not captured]"` before any record is created, including in state,
  metadata, interrupt payloads, resume answers, factor values, and source and
  document metadata. See [Redaction](guide/concepts/policies.md#redaction).
- **Minimal capture.** State capture records only changed keys by default.
  Tool records keep no arguments or results, and evidence, retrieved documents,
  and memory are recorded by ID or URI rather than by content. Graph state is
  different: whatever a captured state key holds is recorded, so an agent's
  `messages`, which carry tool arguments and results, are stored under the
  default `DELTA` mode. See [What can enter the record](#what-can-enter-the-record).
- **No model reasoning requested.** Built-in explanations do not request or
  infer chain-of-thought. Applications must not put private reasoning into
  captured state or other supplied values; the redactor cannot reliably
  identify arbitrary reasoning text.
- **Tenant isolation.** Every record carries application, tenant, and run IDs,
  and store queries are scoped by them.
- **Policy-filtered explanations.** Every explanation passes the exposure
  policy. If the policy fails, no explanation is returned.
- **Opt-in model calls.** LLM-phrased explanations need two explicit settings,
  and the model receives only the facts the policy allows.
- **No ambient configuration.** The core reads no environment variables.
  Provider SDKs read their own credentials, and nothing is enabled by the mere
  presence of a key.

## What can enter the record

| Source | What is stored | How to limit it |
| --- | --- | --- |
| Tool calls (`ToolExecution`) | Tool name, `tool_call_id`, status, latency; never arguments or results | Nothing to do |
| Graph state (`StateTransition`) | The values of captured keys, after redaction of credential-named keys | Choose a [capture mode](getting-started/configuration.md#state-capture): `SELECTIVE` or `CUSTOM` to leave keys such as `messages` out, `NONE` to record no state |
| Evidence, decisions, metadata, human interactions | The values your code or the graph's interrupts supply | Pass summaries and references, not payloads |
| Exceptions | The error type and message | Avoid putting sensitive values into error messages |

Leaving a state key out removes only that copy: the same content can still
arrive through another key, a value your code records, or a tracing backend.
Redaction matches credential-named keys and optional patterns; it does not find
page text, documents, or personal data in arbitrary strings. Recording less also
leaves less to audit, so choose the narrowest capture that still answers the
questions your reviewers ask. The [MCP guide](guide/how-to/mcp-tools.md#where-tool-payloads-can-still-appear)
shows a selector that keeps tool names without their payloads.

## Your responsibilities

| Area | What to do |
| --- | --- |
| Personal data | Deterministic patterns are best-effort, not complete PII detection. Enable optional email/phone patterns as needed and use `SELECTIVE`, `CUSTOM`, or a [capture policy](guide/concepts/policies.md#capture-policy) to minimize records. |
| Audience | Authenticate the caller before choosing the `audience` of an explanation. Policies trust the audience they are given. |
| Policies | Test every audience's view; see [Test disclosure policies](guide/how-to/disclosure-policies.md). |
| Storage | Restrict access to the store and tracing backends, encrypt at rest, and apply your retention period. A database store should run with a least-privileged role; see the [PostgreSQL store example](examples/postgres-store.md#operating-it). |
| Erasure | `XAIRuntime.delete_run` deletes one run from the runtime, the store, and every plugin or provider that supports deletion, and reports each outcome. It is not a guarantee of complete erasure: tracing backends, plugin storage that does not support deletion, backups, replicas, exports, and copies your application holds must be erased by you. Treat a report that is not `complete` as unfinished; see [Deleting a run](architecture/storage.md#deleting-a-run). |
| Deletion authorization | `delete_run` does not authenticate or authorize anyone. Its application, tenant, and run scope selects and isolates records; it is not an access check, and holding an `ExecutionContext` is not proof of permission. Before calling it, authenticate the caller, authorize them for the application, the tenant, and that run, and build the context from trusted server-side values, never from identifiers the caller supplies unchecked. See [Authorizing a deletion](architecture/storage.md#authorizing-a-deletion). |
| Model providers | LLM-phrased explanations send policy-allowed facts to the model provider. Use a provider and region your data agreements permit. |
| Failure mode | Choose `FAIL_CLOSED` where an action must not happen without its record; see [Configure failure modes](guide/how-to/failure-modes.md). |
| Secrets | Load provider credentials and database URLs from a secret store, never from source control. |
| Dependencies | Install only the extras you use, and pin versions in your application. |

## Reporting a vulnerability

Report vulnerabilities privately, as described in the repository's
[security policy](https://github.com/smuniharish/agxai/blob/master/SECURITY.md).
Do not open a public issue.
