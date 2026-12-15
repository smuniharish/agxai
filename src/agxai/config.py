"""Programmatic, instance-scoped runtime configuration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from .core.models import CaptureMode, FailureMode, IdentityMetadataMode
from .policy import Redactor


@dataclass(frozen=True, slots=True, kw_only=True)
class StateCaptureRequest:
    """What a `StateSelector` receives: one node's state before and after it ran.

    The runtime builds it. Both mappings are the node's state as read-only,
    sanitized JSON: credential-named keys are redacted, unsupported objects are
    replaced by a marker, nested mappings are read-only, and arrays are tuples.
    They are passed as they are, without a copy, so a selector cannot change
    what the runtime records except through its return value.
    """

    before: Mapping[str, Any]
    after: Mapping[str, Any]

    def __post_init__(self) -> None:
        for name in ("before", "after"):
            if not isinstance(getattr(self, name), Mapping):
                raise TypeError(f"StateCaptureRequest.{name} must be a mapping")


type StateSelector = Callable[[StateCaptureRequest], Mapping[str, Any]]
"""Given one `StateCaptureRequest`, return the mapping of fields to record."""


class XAIConfig(BaseModel):
    """Configuration owned by one runtime instance, and its only constructor argument.

    ``XAIConfig`` is passed once to `XAIRuntime` and is immutable
    (``frozen=True``): to change a setting, build a new ``XAIConfig`` and a new
    ``XAIRuntime``. Providers and credentials (storage, observability,
    attribution, explanation, policy) are registered separately through
    `XAIRuntime.register`, and plugins are added through
    ``XAIRuntime.plugins.add``, never through this object. ``XAIConfig`` never
    reads environment variables, so two runtimes in one process (one per
    tenant, or one per test) can never share configuration by accident.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    application_id: str = Field(
        default="application",
        min_length=1,
        description=(
            "Default application identifier of every recorded `ExecutionContext`; "
            "a run's context can override it."
        ),
    )
    tenant_id: str = Field(
        default="default", min_length=1, description="Default tenant identifier."
    )
    graph_id: str = Field(default="graph", min_length=1, description="Default graph identifier.")
    identity_metadata: IdentityMetadataMode = Field(
        default=IdentityMetadataMode.REJECT,
        description=(
            "Whether a call's metadata (`xai_application_id`, `xai_tenant_id` "
            "in a `RunnableConfig` or the mapping given to "
            "`XAIRuntime.context_from_config`) may set the run's application "
            "and tenant, the namespace its records are stored, read, and "
            "deleted in. `REJECT` (default) raises `ValueError` when the "
            "metadata names another application or tenant than this "
            "configuration. `IGNORE` uses this configuration's IDs whatever "
            "the metadata says. `TRUSTED` lets the metadata choose: use it only "
            "when your server builds that metadata from authenticated context, "
            "never when it forwards a caller's config. `xai_graph_id` and "
            "`xai_run_id` name a graph and a new run inside the namespace and "
            "are accepted in every mode."
        ),
    )
    capture_state: CaptureMode = Field(
        default=CaptureMode.DELTA,
        description=(
            "How much of a node's state change is recorded. `DELTA` (default) "
            "records only keys whose value changed. `FULL` records every key "
            "present before or after the node, even if unchanged. `SELECTIVE` "
            "records only the changed keys named in `capture_fields`. `CUSTOM` "
            "delegates selection to `custom_state_capture`. `NONE` disables "
            "state-transition capture."
        ),
    )
    custom_state_capture: SkipJsonSchema[StateSelector | None] = Field(
        default=None,
        exclude=True,
        description=(
            "Required when `capture_state` is `CUSTOM`. A `StateSelector`: "
            "called with one `StateCaptureRequest` holding the node's state "
            "before and after it ran, as read-only sanitized JSON mappings, it "
            "returns the mapping of fields to record."
        ),
    )
    capture_fields: frozenset[str] = Field(
        default=frozenset(),
        description=(
            "State keys recorded when `capture_state` is `SELECTIVE`; ignored "
            "otherwise. The empty default means `SELECTIVE` records nothing "
            "until fields are named."
        ),
    )
    capture_checkpoints: bool = Field(
        default=True,
        description=(
            "Whether instrumented calls of a graph compiled with a checkpointer, "
            "and given a `thread_id`, read the thread's state to link the run to "
            "LangGraph checkpoints: the checkpoint each run wrote last, the "
            "checkpoint a resumed run continued from (with "
            "`Execution.continuation_of` naming the run that wrote it), and "
            "static breakpoints. Each call costs one state read, plus one more "
            "when the input is `None` or a `Command`. Set `False` to skip the "
            "reads; interrupts are still recorded."
        ),
    )
    failure_mode: FailureMode = Field(
        default=FailureMode.FAIL_OPEN,
        description=(
            "What happens when an instrumentation operation fails (a storage "
            "write raises, an exporter times out, a policy provider errors). "
            "`FAIL_OPEN` (default) records the error in `XAIRuntime.errors`, "
            "logs it as a warning on the `agxai.runtime.runtime` logger, and "
            "lets the application continue. `FAIL_CLOSED` re-raises it as "
            "`XAIInstrumentationError`, including from inside an instrumented "
            "graph call. `STRICT` behaves like `FAIL_CLOSED` and also refuses to "
            "drop records silently: semantic artifacts (evidence, decisions, "
            "memory references) require at least one registered plugin, and "
            "execution and provenance records require a `ProvenanceStore`. "
            "A successful provider call does not imply durable persistence."
        ),
    )
    llm_explanation_enabled: bool = Field(
        default=False,
        description=(
            "Whether an `ExplanationEngine` with `requires_llm = True` may run. "
            "When `False` (default), `XAIRuntime.explain` raises "
            "`XAIInstrumentationError` before any policy evaluation, attribution, "
            "or model call happens. The default `StructuredExplanationEngine` "
            "never calls a model and is unaffected by this flag."
        ),
    )
    max_concurrency: int = Field(
        default=32,
        ge=1,
        description=(
            "Maximum number of instrumentation operations (store writes, event "
            "emission, policy evaluation, plugin dispatch) in flight at once "
            "across every thread and event loop using this runtime. Raise it "
            "when the backend sustains more concurrent writes; lower it to bound "
            "load on a rate-limited backend."
        ),
    )
    operation_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description=(
            "Async timeout, in seconds, for one instrumentation operation, "
            "including time spent waiting for a `max_concurrency` slot. The "
            "timeout can cancel an async wait, but cannot interrupt synchronous "
            "work that blocks the event loop. A `TimeoutError` is handled "
            "according to `failure_mode`."
        ),
    )
    redact_emails: bool = Field(
        default=False,
        description="Apply a best-effort email-address pattern to captured string values.",
    )
    redact_phone_numbers: bool = Field(
        default=False,
        description="Apply a best-effort phone-number pattern to captured string values.",
    )
    redaction_patterns: tuple[str, ...] = Field(
        default=(),
        description="Additional trusted regular expressions whose matches are redacted.",
    )

    @field_validator("redaction_patterns")
    @classmethod
    def _validate_redaction_patterns(cls, patterns: tuple[str, ...]) -> tuple[str, ...]:
        Redactor(patterns=patterns)
        return patterns

    @property
    def redactor(self) -> Redactor:
        """The `Redactor` built from this configuration's redaction settings."""
        return Redactor(
            redact_emails=self.redact_emails,
            redact_phone_numbers=self.redact_phone_numbers,
            patterns=self.redaction_patterns,
        )

    @model_validator(mode="after")
    def _custom_capture_has_selector(self) -> Self:
        if self.capture_state is CaptureMode.CUSTOM and self.custom_state_capture is None:
            raise ValueError("CaptureMode.CUSTOM requires custom_state_capture")
        return self
