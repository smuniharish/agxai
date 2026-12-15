# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.2] - 2026-12-15

### Breaking

Every AGXAI-owned public operation now takes exactly one explicit request
object. Framework-required signatures (LangChain callbacks, `Runnable` methods,
context managers) are unchanged. There is no compatibility layer. The canonical
`schema_version` (`2.0.0`) and stored records are unaffected.

| Before | After |
| --- | --- |
| `XAIRuntime(config, registry, application_id=..., tenant_id=..., graph_id=..., plugins=..., custom_state_capture=...)` | `XAIRuntime(XAIConfig(application_id=..., tenant_id=..., graph_id=..., custom_state_capture=...))`; add plugins with `runtime.plugins.add(plugin)` |
| `start_run(config, continuation_of=...)` | `start_run(StartRunRequest(context=runtime.context_from_config(config), continuation_of=...))` |
| `finish_run(run, error, cancelled=..., interrupts=..., pending_nodes=...)` | `finish_run(FinishRunRequest(run=run, error=..., cancelled=..., interrupts=..., pending_nodes=...))` |
| `record_*(request, run=run)` | `record_*(request)` inside `with runtime.activate_run(run):` |
| `explain_decision(request, run=run)` | `explain_decision(request)`; the runtime finds the run that recorded the decision |
| `record_artifact(artifact, run=run)` | `record_artifact(artifact)`; the artifact's context selects the run |
| `register(Capability, provider)` | `register(provider)`, which registers the provider for every capability it subclasses |
| `FrameworkInstrumentor.capture(config)` / `capture_sync(config)` | `capture(StartRunRequest(...))` / `capture_sync(StartRunRequest(...))` |
| `PolicyProvider.evaluate(context, action)` | `evaluate(context)`, returning an `EXPOSE` decision |
| `ProvenanceStore.get/parents/children(entity_id, context=...)` | `get/parents/children(RecordLookup(entity_id=..., context=...))` |
| `ProvenanceStore.lineage(entity_id, context=..., max_depth=...)` | `lineage(LineageQuery(entity_id=..., context=..., max_depth=...))` |
| `PluginManager(plugins=...)` | `PluginManager()` and `add(plugin)` |
| `sanitize_value/sanitize_mapping/sanitize_model(value, redact_emails=..., redact_phone_numbers=..., patterns=...)` | `Redactor(redact_emails=..., redact_phone_numbers=..., patterns=...).value/mapping/model(value)`; the module functions apply the default redaction only |
| Provider constructor arguments | One typed configuration object, optional where every setting has a default: `RuleBasedAttribution(RuleBasedAttributionConfig(rules=..., normalize=...))`, `HybridAttribution(HybridAttributionConfig(rule_based=..., evidence=..., rule_weight=..., evidence_weight=..., normalize=...))`, `LLMExplanationEngine(LLMExplanationEngineConfig(model=..., enabled=..., timeout=...))`, `LangfuseObservability(LangfuseObservabilityConfig(client=..., owns_client=..., deduplication_window=...))`, `OpenTelemetryObservability(OpenTelemetryObservabilityConfig(tracer=... \| tracer_provider=..., tracer_name=..., owns_provider=..., deduplication_window=...))` |
| `ObservabilityAdapter.__init__(deduplication_window=...)` in a custom adapter | `super().__init__(config)` with an `ObservabilityAdapterConfig` or a subclass of it |
| `PluginManager(_prepare=..., _admit=...)` | Removed. The runtime wires its own manager internally; `PluginManager()` takes no arguments |
| `ProvenanceStoreContract.make_query(application_id, tenant_id, run_id, ...)` | `make_query(StoreFilter(...))`; override it with the same single parameter |
| `custom_state_capture=lambda before, after: ...` (`StateSelector` took two mappings) | `custom_state_capture=lambda request: ...` with `request.before` and `request.after` (`StateCaptureRequest`) |
| Attribution rule `lambda factor, context: ...` | `lambda request: ...` with `request.factor` and `request.context` (`AttributionRuleRequest`); the `Rule` alias is now `AttributionRule` |
| `InstrumentedGraph(graph, runtime)` | `runtime.instrument(graph)` or `LangGraphInstrumentor(runtime).instrument(graph)`; direct construction raises `TypeError` |
| Caller metadata `xai_application_id` / `xai_tenant_id` chose the run's namespace | Rejected with `ValueError` unless it matches the configured IDs. Set `XAIConfig(identity_metadata=IdentityMetadataMode.TRUSTED)` only when the metadata comes from your own authenticated server-side code, or `IGNORE` to drop it. See [Tenant identity is not authentication](https://agxai.readthedocs.io/en/latest/security/#tenant-identity-is-not-authentication) |

- Configuration objects validate their combinations when built:
  `LLMExplanationEngineConfig(enabled=True)` requires a `model` and a positive
  `timeout`; `HybridAttributionConfig` rejects weights that are negative or not
  finite, or that are both zero; `LangfuseObservabilityConfig(owns_client=True)` requires a
  `client`; `OpenTelemetryObservabilityConfig` rejects `tracer` together with
  `tracer_provider` or `tracer_name`, and `owns_provider=True` without a
  `tracer_provider`; `deduplication_window` must not be negative.

- New request models `StartRunRequest`, `FinishRunRequest`, `RecordLookup`,
  and `LineageQuery`, and the `Redactor` class, are exported from `agxai`.
  `RunInterrupt` moved to `agxai.core.inputs` and is still exported from
  `agxai`.
- An attribution rule must return a real number: a `bool`, a numeric string,
  or any other non-real value now raises `TypeError` instead of being
  converted with `float()`. A non-finite number still raises `ValueError`.
- `StateCaptureRequest`, `StateSelector`, `AttributionRuleRequest`, and
  `AttributionRule` are exported from `agxai`.
- `Registry` and `XAIRuntime.register` type their provider and capability
  parameters by the capability base classes (`AnyProvider`).
- `XAIConfig(capture_state=CaptureMode.CUSTOM)` without
  `custom_state_capture` is rejected when the config is built.

### Added

- `XAIConfig.identity_metadata` (`IdentityMetadataMode`: `REJECT` by default,
  `IGNORE`, or `TRUSTED`) decides what caller-supplied `xai_application_id`
  and `xai_tenant_id` metadata may do. Configuration models
  `RuleBasedAttributionConfig`, `HybridAttributionConfig`,
  `LLMExplanationEngineConfig`, `LangfuseObservabilityConfig`, and
  `OpenTelemetryObservabilityConfig` are exported from `agxai`;
  `ObservabilityAdapterConfig` is exported from `agxai.observability` next to
  `ObservabilityAdapter`.
- `XAIRuntime.delete_run(DeleteRunRequest(context=...))` erases one finished
  run from the runtime's own handles, the provenance store, and every plugin or
  observability provider that declares `supports_run_deletion = True`. It
  returns a `RunDeletionReport` listing each place as `COMPLETED`,
  `UNSUPPORTED`, or `FAILED` (`DeletionStatus`); `complete` is true only when
  every place deleted. A failing place never stops the others and is recorded
  in `runtime.errors`; deletion is scoped to one application, tenant, and run
  and is safe to repeat. `XAIPlugin` and `ObservabilityProvider` gain an
  optional `delete_run(context)`; existing plugins and providers are reported
  as unsupported and keep working unchanged. The built-in OpenTelemetry and
  Langfuse adapters cannot delete exported data and report so. Tracing
  backends, backups, and earlier exports are never erased by AGXAI.
- Plugin registrations have names unique within their runtime.
  `PluginManager.add` also accepts a `PluginRegistration(plugin=..., name=...)`
  with an explicit name (letters, digits, `_`, `.`, `:`, `-`; at most 128
  characters; a duplicate raises `ValueError`). Without one, the first
  instance of a class is named after the class and later instances get `-2`,
  `-3`, and so on, in registration order. `PluginManager.registrations` lists
  them, and `SinkDeletion` gains an optional `registration` field, so a
  deletion report distinguishes two instances of the same plugin class.
  Existing plugins need no change, and `plugins` still returns the plugin
  instances.
- `StateChange.kind` (`StateChangeKind`: `added`, `removed`, `updated`,
  `unchanged`) tells an absent key from a key whose value is `None`. The field
  is additive; records stored without it still load, with `kind` `None`, and
  the schema version is unchanged.

### Fixed

- Preserve credential redaction when sanitizing a mapping changes the key name.
- Reduce parsing work for malformed model responses and large captured inputs.

- `delete_run` is coordinated with the run's own recording. Once it begins,
  the run admits no new record, explanation, or `finish_run` call
  (`ValueError`); operations already in progress, with their store writes,
  plugin deliveries, and events, finish first and are deleted with the run, so
  a deleted run's records can no longer reappear after a complete report.
  Concurrent deletions of one run are serialized, other runs are never waited
  for, a cancelled deletion leaves the run unchanged, and a plugin or provider
  deleting the run it is delivering raises `RuntimeError`. A run whose final
  `Execution` was not stored cannot be deleted until `finish_run` is retried.
- Deletion erases everything the runtime holds for the run. Each handle keeps
  only a tombstone `Execution` (application, tenant, graph, and run IDs,
  status, and times); context metadata, thread and trace IDs, exceptions,
  interrupt payloads, human interactions, events, and cached explanations are
  released.
- Run IDs are unique within their application and tenant. `start_run` raises
  `ValueError` for an ID used by a run this runtime holds or deleted, or found
  in the registered store; concurrent starts with one ID are serialized. A
  different graph ID does not make a reused ID distinct. The store check is a
  query, not a reservation, so runtimes sharing a store must still generate
  unique IDs.
- State changes record `{}` to `{"approval": None}` as an added key and the
  reverse as a removed key, instead of treating an absent key as `None` and
  recording nothing.
- `record_memory` adds the memory reference to the run's artifacts and to
  `Execution.memory` together, so the two can no longer disagree when plugin
  delivery fails under `FAIL_CLOSED` or `STRICT`.
- The live LLM evaluation's `policy-withholding` scenario now sets
  `withhold_related=False`, matching its purpose of showing the action while
  withholding reasons and factors; an offline test checks the scenario and its
  rubric.
- The custom instrumentor template in the `agxai-extend` skill records a
  cancelled step as `cancelled` rather than `failed`, and a failure to record
  a step never replaces the application's exception.
- `finish_run` is idempotent and retry-safe. The first call fixes the outcome
  and the IDs of every record and event it produces. A retry after a failed
  store write or event delivery resumes the remaining steps, so interrupted
  runs no longer record duplicate human interactions or `interrupt` events,
  and terminal events are never delivered twice. Concurrent calls wait for
  the call in progress, and a call with a different outcome raises
  `ValueError`. Retries are in-process only; AGXAI provides no durable outbox.
- Credential redaction treats mapping keys like free-text assignments. Keys
  such as `AWS_SECRET_ACCESS_KEY`, `secret-access-key`, `GITHUB_PAT`, and
  `personal_access_token` are now redacted in every captured mapping (state,
  state changes, metadata, factor values, interrupts, resume answers, and
  source and document metadata), in any case and with `-` or `_` separators,
  and a decision factor with such a name keeps no value. Ordinary names such as
  `monkey` or `keyboard` are not affected.
- `FrameworkInstrumentor.capture` and `capture_sync` re-raise the application's
  original exception, with its traceback, when recording the failed run also
  fails, in every failure mode, including for cancellation and
  `KeyboardInterrupt`. The recording error is added to `runtime.errors` and
  logged by type only, and the run stays `running` so `finish_run` can be
  retried. The LangGraph integration now also adds that error to
  `runtime.errors` instead of only logging it.

### Documentation

- Architecture pages describe public contracts and guarantees; internal
  implementation mechanics (module layout, concurrency helpers, filter limits)
  were removed. `storage.md` documents what `delete_run` erases in each place
  and what stays the deployment's responsibility.
- The Agent Skill API reference states that recording methods return the
  shared immutable record (no copy is made) and lists corrected provider and
  store signatures. A test checks the documented signatures against the code.
- The MCP example pins `@playwright/mcp@0.0.87` instead of `@latest`, runs
  all tool calls in one MCP session that is closed on exit, and documents the
  Node.js, browser, and key requirements. It runs in CI against a mocked MCP
  boundary; [Testing](https://agxai.readthedocs.io/en/latest/development/testing/) lists how every example is
  tested. The MCP guide now states that the default state capture records the
  agent's messages, including tool arguments and results.
- The public API test discovers every exported AGXAI-owned class and function,
  including inherited methods, and fails if an operation takes more than one
  request object, with named exemptions for framework-required signatures.
- The PostgreSQL store guide shows the current `ProvenanceStore` signatures
  (`get`, `parents`, and `children` take a `RecordLookup`; `lineage` takes a
  `LineageQuery`) and describes each method's scope, lineage, pool ownership,
  and erasure through `XAIRuntime.delete_run`. The provenance page and the
  README deletion example were corrected the same way; a test rejects the
  obsolete signatures.
- The security and storage pages state that `delete_run` does not
  authenticate or authorize the caller, and show the checks an application
  makes before calling it.
- The security page no longer claims that tool payloads are never copied. It
  lists what can enter the record, including tool arguments and results held
  in captured state, and the MCP guide shows a `CUSTOM` selector that keeps
  tool names without payloads. The configuration page documents run-ID
  uniqueness and state change kinds; the multi-agent guide no longer suggests
  sharing a run ID between processes.
- The security page has a "Tenant identity is not authentication" section, and
  the configuration page derives the tenant from authenticated server-side
  context instead of caller metadata, with the trusted internal case labelled
  separately.
- The plugin architecture page no longer claims that one `Registry` can be
  shared between runtimes: each runtime owns its registry, and sharing a
  provider instance means closing the runtimes together.
- The single-request rule is stated precisely: every input-bearing public
  operation takes one typed request or configuration object; lifecycle
  operations, properties, and framework-mandated signatures are listed as
  exceptions in the API reference.
- The README's LangGraph claim lists the recorded entry points and names the
  ones that are passed through unrecorded (`stream_events`,
  `astream_events(version="v3")`, `astream_log`).
- The README, the docs home page, the quickstart, and every example close the
  runtime in a `finally` block; tests check that each offline example closes
  every runtime it creates.
- `CONTRIBUTING.md` lists the branch-protection settings and required status
  checks for `master`.

### Tooling

- `scripts/check_site_links.py` checks root-relative links (against the
  `site_url` base path), image `src` and `srcset` (parsed with the HTML
  candidate rules, so data URLs with commas are one candidate), script and
  stylesheet references, CSS `url()` and `@import`, `name` anchors, and absolute
  links under the configured `site_url`, which it resolves in the local build
  instead of downloading. In the repository's own Markdown files it checks
  relative and root-relative links, links into the published site, heading
  anchors, and the references of raw HTML such as `<img srcset>`, with unit
  tests.
- The release workflow is now a preflight that runs before anything is
  published: a `v*` tag push or a manual dispatch runs the complete CI
  workflow, checks that the tag matches the package version and that the
  version is not on PyPI yet, builds and checks the distributions, verifies the
  wheel alone, with each optional extra, and the source distribution, and
  uploads them with `SHA256SUMS`. It never publishes or creates a GitHub
  release; `CONTRIBUTING.md` describes the manual publication step.
- The public API test resolves every exported constructor, operation, factory,
  extension contract, and callback alias and requires each input to be one
  typed AGXAI object with a discoverable schema; variadic, mapping, and
  primitive inputs fail. Its exceptions are limited to externally mandated
  signatures, each naming the external contract it follows and a check that
  the wrapper still matches it. The skill API reference test compares every
  documented signature, field, and default with the code in both directions.

### Dependencies

- Raised minimum versions: `langgraph` 1.3.3, `langchain-core` 1.9.4,
  `langfuse` 5.3.0, `opentelemetry-api`/`opentelemetry-sdk` 1.46.1,
  `langchain-openai` 1.8.9, and the `uv_build` backend 0.13.15. Development,
  documentation and example groups move to their current releases.

## [2.0.1] - 2026-12-01

### Fixed

- Failed run startup no longer leaves an inaccessible `RUNNING` entry in
  `collect_runs`. If startup fails after the initial execution was persisted,
  the runtime attempts to mark it failed. `finish_run` persists a terminal
  `Execution` before updating the run's status or emitting its terminal event;
  when that write fails, the run remains `RUNNING` instead of reporting an
  unpersisted terminal state.

## [2.0.0] - 2026-11-30

### Breaking

Every `XAIRuntime.record_*` method and `explain_decision` now takes exactly one
typed request model, plus the optional keyword-only `run=`. The previous
positional and keyword signatures are removed, with no compatibility layer:

| Method | Request model |
| --- | --- |
| `record_evidence` | `EvidenceInput` |
| `record_decision` | `DecisionInput` |
| `record_provenance` | `ProvenanceInput` |
| `record_memory` | `MemoryInput` |
| `record_human_interaction` | `HumanInteractionInput` |
| `record_tool` | `ToolExecutionInput` |
| `record_retrieval` | `RetrievalInput` |
| `record_node` | `NodeExecutionInput` |
| `record_state_delta` | `StateDeltaInput` |
| `record_checkpoint` | `CheckpointInput` |
| `explain_decision` | `ExplanationRequest` |

For example, `record_decision("REVIEW", candidate_actions=[...])` becomes
`record_decision(DecisionInput(selected_action="REVIEW", candidate_actions=[...]))`.
Request models are frozen, reject unknown fields and non-finite numbers, and
contain no runtime-generated fields (`id`, `timestamp`, `context`). A
non-empty `candidate_actions` must now include `selected_action`. Stored
records and their `schema_version` are unchanged.

- Request models are deeply immutable. Collection fields
  (`candidate_actions`, `evidence_ids`, `provenance_ids`, `factors`,
  `policy_references`, and `documents`) are tuples copied from any sequence.
  Nested values are the new frozen `DecisionFactorInput`,
  `RetrievedDocumentInput`, and `SourceReferenceInput` request models, which
  replace `DecisionFactor`, `RetrievedDocument`, and `SourceReference` as
  request fields; the canonical models are still recorded.
- `metadata` and `StateDeltaInput.before`/`.after` are converted to sanitized
  JSON when the request is built and held as read-only mappings and tuples
  (`FrozenJson`); non-JSON objects become a type-only marker. A
  `DecisionFactorInput.value` must be JSON. Requests serialize to plain JSON
  and can be hashed, copied, and pickled.
- `ExplanationRequest` takes `decision_id` instead of a `Decision`;
  `explain_decision` explains the decision as recorded in the run and raises
  `ValueError` if the run recorded no decision with that ID.
- Canonical records are deeply immutable: models are frozen, list fields are
  tuples, `PolicyDecision.allowed_fields`/`denied_fields` are frozensets, and
  metadata, `DecisionFactor.value`, and `StateChange.before`/`.after` are
  read-only `FrozenJson`. `model_copy(update=...)` validates the update.
  Serialized JSON is unchanged. Read-only mappings keep their entries behind
  a private `MappingProxyType`, reject attribute assignment and deletion, and
  raise `TypeError` for values that are not JSON (such as sets or arbitrary
  objects) instead of keeping them.
- `record_*` methods return the recorded record, and `Run.artifacts`,
  `Run.evidence`, and `Run.decisions` return tuples of the run's own records,
  shared rather than copied and cached until a record of that kind arrives;
  `Run.execution` returns the current `Execution`, rebuilt only after new
  records. Reading a large run no longer copies it.
  `InMemoryProvenanceStore` keeps and returns records without copying them.
  `Run`'s constructor fields are private; only the runtime creates runs.
- `record_artifact` accepts only `AttributionResult`, `Explanation`, and
  `PolicyDecision`, and raises `TypeError` for evidence, decisions, and memory
  references, which must go through their `record_*` methods. Previously a
  prebuilt record with a caller-chosen `id` could be added to the run.
- The `agxai[langsmith]` extra and `LangSmithObservability` are removed.
  Use OpenTelemetry, which LangSmith and other backends can ingest, or
  Langfuse.

### Changed

- Enforce disclosure before model calls and on returned explanations. Model
  explanations now select approved sentences instead of generating free-form
  text; custom engines are similarly constrained by the runtime.
- Check common encodings and Unicode obfuscation of withheld values across
  explanation fields, bound disclosure text sizes, and send models only the
  approved summary and reasons rather than additional record details.
- Default `PolicyDecision.withhold_related` to true: any exposure restriction
  now withholds the entire explanation and skips LLM and custom engines.
  Setting it false explicitly opts into partial disclosure.
- Validate, copy, and sanitize semantic artifacts before plugin dispatch, and
  add configurable best-effort email, phone, and pattern redaction.
- Drain concurrent runtime, plugin, and observability operations during
  shutdown. `STRICT` requires a provenance store for execution and provenance
  records, but provider success does not imply durable persistence.
- Borrow Langfuse clients by default, including the SDK's shared client;
  pass `owns_client=True` to make the adapter shut down the client.
- Add live PyPI download badges, with country totals grouped alphabetically, to
  the README and documentation home page.
- Raise direct dependency minimums to Pydantic 2.14.4, LangChain Core 1.8.5,
  and LangGraph 1.2.24, and refresh the lockfile.

## [1.0.3] - 2026-11-18

### Changed

- Raise direct dependency minimums to current stable releases and refresh the
  lockfile for version 1.0.3.
- Simplify public architecture diagrams and document the publication-review
  standard while retaining integration, security, and API contracts.
- Document official upstream Agent Skills for Pydantic, the LangChain
  ecosystem, and Langfuse; keep package publishing manual and maintainer-owned.

## [1.0.2] - 2026-11-06

### Breaking

Every extension point is now an abstract base class that providers must
subclass. A class that only has the right methods is rejected, so a missing
method fails when the provider is defined, not on the first call.

- `ObservabilityProvider`, `CapturePolicy`, `PolicyProvider`,
  `AttributionEngine`, `ExplanationEngine`, and `XAIPlugin` change from
  `typing.Protocol` to abstract base classes, like `ProvenanceStore` and
  `FrameworkInstrumentor` already were. Add the base class to existing
  providers, for example `class MyPolicy(PolicyProvider):`.
  `XAIRuntime.register`, `Registry.register`, and `PluginManager` raise
  `TypeError` for a provider that does not subclass its capability.
- `ObservabilityProvider` and `XAIPlugin` provide no-op `flush` and `close`,
  and `ExplanationEngine` defaults `requires_llm` to `False`, so subclasses
  implement only `emit`, `record`, or `explain`.
- `agxai.core.protocols` is renamed `agxai.core.contracts`. Imports from
  `agxai` and `agxai.core` are unchanged.
- `InterruptLike` is replaced by the `RunInterrupt` value type (`id`,
  `value`). `XAIRuntime.finish_run(interrupts=...)` takes `RunInterrupt`s;
  the LangGraph integration converts LangGraph interrupts itself.
- `Registry.get` no longer re-checks a provider on every lookup; registration
  already guarantees the type.

### Added

- Python 3.15 is tested and declared.

## [1.0.1] - 2026-11-06

agxai records what an AI agent did, the evidence it relied on, and the
decisions it made, and explains each decision to one audience at a time under
a disclosure policy. This release describes the complete public API.

### Runtime

- `XAIRuntime` scopes every record to an application, tenant, and graph, and
  is the single entry point: `instrument`; `record_evidence`,
  `record_decision`, `record_retrieval`, `record_tool`, `record_node`,
  `record_state_delta`, `record_memory`, `record_provenance`,
  `record_artifact`, `record_human_interaction`, and `record_checkpoint`;
  `start_run`, `finish_run`, `activate_run`, and `collect_runs`; `attribute`,
  `explain`, and `explain_decision`; and `run_sync`, `flush`, and `close`.
- `XAIConfig` sets the failure mode (`FAIL_OPEN`, `FAIL_CLOSED`, `STRICT`),
  state capture (`FULL`, `DELTA`, `SELECTIVE`, `CUSTOM`, `NONE`), concurrency,
  timeouts, and checkpoint capture. Under
  `FAIL_OPEN` instrumentation never breaks the application: errors are kept in
  `XAIRuntime.errors` and logged as `WARNING`s on the `agxai` logger, which has
  a `NullHandler`. Explanations fail closed in every mode.
- `Registry` and `XAIRuntime.register` replace any provider: storage,
  observability, capture policy, disclosure policy, attribution, and
  explanation engines.

### Records

- A versioned canonical model (`schema_version` `"2.0.0"`) of Pydantic
  records: `Execution`, `NodeExecution`, `ToolExecution`, `StateTransition`,
  `Evidence`, `Decision` with `DecisionFactor`, `RetrievedDocument`,
  `HumanInteraction`, memory references, `ProvenanceLink`, and typed events. Timestamps are
  timezone-aware, numbers finite, and unknown fields rejected.
- State capture records changed keys only by default. Credential-named keys
  (`api_key`, `token`, `Set-Cookie`, `accessToken`, and similar) are never
  recorded with their values.

### Frameworks

- The core is framework-neutral and depends only on Pydantic.
- `agxai[langgraph]` instruments LangGraph graphs and LangChain Runnables
  through `XAIRuntime.instrument()`. It records nodes, state changes, tools,
  retrievers, interrupts, `Command(resume=...)` answers, static breakpoints,
  and checkpoints on every sync, async, streaming, batch, and
  `astream_events` entry point. Resumed, retried, and replayed runs name the
  run they continue in `Execution.continuation_of`.
- `FrameworkInstrumentor` is the abstract base class for other frameworks,
  such as Agno, CrewAI, or a custom agent loop, with `capture()` and
  `capture_sync()` run scopes. `examples/custom_framework.py` is a
  dependency-free integration.

### Explanations and disclosure

- `explain` and `explain_decision` build an explanation for an `Audience`
  (developer, auditor, business, or end user) from recorded evidence
  and decisions, never from model chain-of-thought.
- A `PolicyProvider` decides per audience which sections are shown; withheld
  sections are announced, not silently dropped. `DefaultPolicyProvider` and
  `DefaultCapturePolicy` are the defaults.
- `RuleBasedAttribution`, `EvidenceAttribution`, and `HybridAttribution`
  weigh decision factors and evidence. `StructuredExplanationEngine` phrases
  explanations deterministically; `LLMExplanationEngine` (`agxai[llm-openai]`
  or any LangChain chat model) phrases them with a model, after the policy
  filtered them.

### Storage

- `ProvenanceStore` is the abstract base class for persistence: implement
  `write`, `get`, `query`, `children`, `parents`, and `delete_run`; `lineage`
  and `close` are inherited. Records are keyed by application, tenant, run,
  record type, and ID, so tenants and runs never overwrite each other.
  `delete_run` serves erasure requests and retention jobs.
- `InMemoryProvenanceStore` is the default.
  `examples/postgres_store.py` is a tested JSONB store to copy.
- `agxai.testing.ProvenanceStoreContract` checks any store against the full
  store contract under pytest or `unittest`.

### Observability

- One `ObservabilityProvider` receives every event: `LangfuseObservability` (`agxai[langfuse]`),
  `OpenTelemetryObservability` (`agxai[otel]`), or `NoOpObservability`.
  `ObservabilityAdapter` and its helpers build new ones.
- `XAIPlugin` instances receive evidence, decisions, and semantic artifacts.

### Tooling

- Python 3.12 to 3.15, fully typed (`py.typed`), with 100% statement and
  branch coverage, property-based tests, a LangGraph feature matrix, and
  offline tests of the model-backed examples with a fake chat model. Live
  suites cover PostgreSQL, OpenTelemetry, Langfuse, and LLM endpoints.
- Fourteen runnable examples, and `scripts/benchmark_overhead.py` for latency
  and memory overhead.
- Agent Skills for coding agents: `agxai` to integrate the package and
  `agxai-extend` to write framework instrumentors and stores, each with
  evaluations.
- Documentation built with Zensical, with a generated API reference, rendered
  architecture diagrams, and a link check over the built site.

[Unreleased]: https://github.com/smuniharish/agxai/compare/67ad078...master
[2.0.2]: https://github.com/smuniharish/agxai/compare/12e4842...67ad078
[2.0.1]: https://github.com/smuniharish/agxai/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/smuniharish/agxai/compare/v1.0.3...v2.0.0
[1.0.3]: https://github.com/smuniharish/agxai/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/smuniharish/agxai/releases/tag/v1.0.2
[1.0.1]: https://github.com/smuniharish/agxai/releases/tag/v1.0.1
