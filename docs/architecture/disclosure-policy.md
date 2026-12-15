# Disclosure policy

`agxai` controls information at two boundaries: what is **recorded**,
and what is **disclosed** in an explanation. This page describes those runtime
controls and their limitations. The separate
[architecture publication guidance](../development/contributing.md#architecture-disclosure)
applies to public documentation.

## Recording boundary

![The capture pipeline](../assets/diagrams/capture-pipeline.png)

1. **Redaction.** Free-form values (state, metadata, interrupt payloads,
   resume answers, decision factor values, and source and document metadata)
   are converted to JSON-safe data, and credential-named keys are replaced
   with `"[not captured]"`. A factor whose name is a credential name keeps no
   value at all. See
   [Redaction](../guide/concepts/policies.md#redaction).
2. **Capture mode.** `XAIConfig.capture_state` limits which state keys are
   recorded at all: changed keys only, every key, named keys, a custom
   selection, or none.
3. **Capture policy.** The `CapturePolicy` sees each event and can drop it. A
   dropped event is not added to the run's `Execution`, not written to the
   store, and not emitted. If the policy fails, the event is dropped.
4. **Sinks.** Allowed events go to the store and the observability provider,
   subject to the runtime's [concurrency limit and async timeout](runtime.md#concurrency-and-timeouts),
   with failures handled by the failure mode.

## Disclosure boundary

![How an explanation is built](../assets/diagrams/explanation-flow.png)

1. **LLM gate.** An LLM-backed engine runs only if
   `XAIConfig.llm_explanation_enabled` is set. This is checked before anything
   else.
2. **Exposure policy.** The `PolicyProvider` decides, for the audience, which
   sections may be shown.
3. **Rendering.** The engine fills only the allowed sections. Withheld sections
   stay empty and are announced with fixed notices when `disclosure` is
   permitted. Policy-supplied reasons are filtered separately. A withheld
   section never reaches a model, and withheld factor values do not reappear
   in `reasons`.
4. **Fail closed.** If any step fails, `XAIInstrumentationError` is raised
   instead of returning an explanation.

## What the controls guarantee

- Captured and prebuilt semantic artifacts are validated and sanitized before
  dispatch; obvious credential patterns are redacted on a copy.
- A dropped event leaves no trace in the store, the observability backend, or
  the run's `Execution`.
- An explanation is never returned without its exposure policy having been
  evaluated.
- The built-in LLM engine filters explicit denied fields before its model call
  and only accepts already approved structured sentences afterwards. Its prompt
  contains only the approved summary and reasons, schema, and fixed instructions;
  it does not send extra evidence, metadata, or policy details.
- Cross-field filtering also recognizes withheld values in common normalized,
  escaped, and encoded forms, not only verbatim. Text too large to check
  fails closed: no explanation is returned.
- Built-in engines do not deliberately include raw content or private memory
  in explanations or model prompts. They may inspect private memory
  identifiers and references when filtering known restricted values.

## What they do not do

- **Authenticate audiences.** The policy trusts the `audience` it is given.
  Your application must decide who the caller is.
- **Recognize all secrets or personal data.** Pattern matching is best-effort;
  email and phone patterns are opt-in. Encoded values and unknown formats can
  remain, so configure capture and disclosure for your data.
- **Classify all sensitive inputs.** When a policy denies a field, the default
  `withhold_related=True` suppresses the complete explanation and prevents
  sending it to an LLM or custom engine. If a policy does not classify a value
  as restricted, agxai cannot infer that it should be hidden. Explicitly
  setting `withhold_related=False` opts back into partial disclosure, where
  paraphrases, arbitrary encodings, and semantic inference can remain. See
  [whole-explanation withholding](../guide/concepts/policies.md#whole-explanation-withholding).
- **Secure the backends.** Access control, encryption at rest, and retention in
  your database and tracing tools remain your responsibility.
- **Enforce retention.** How long records are kept is your decision. Erase one
  run with `await runtime.delete_run(DeleteRunRequest(context=...))`, from an
  erasure request or a retention job, and check that the report is complete;
  places that cannot delete, such as tracing backends, must be erased there.
  See [Deleting a run](storage.md#deleting-a-run). The runtime evaluates
  capture (`PolicyAction.CAPTURE`) and exposure (`PolicyAction.EXPOSE`)
  policies only, and never deletes records on its own.

See [Security](../security.md) for deployment guidance.
