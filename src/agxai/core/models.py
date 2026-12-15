"""Versioned canonical models for framework-neutral agent explainability.

Every model is a Pydantic v2 model with ``extra="forbid"``, timezone-aware
timestamps, and finite floats, and carries a ``schema_version`` so serialized
payloads are self-describing contracts.

Records are deeply immutable values. Fields cannot be reassigned; collections
are tuples (frozensets for policy field sets); and ``metadata``, state values,
and factor values are `FrozenJson`, whose objects are read-only mappings and
whose arrays are tuples. A record can therefore be shared without copying.
Derive a changed record with ``model_copy(update=...)``. Serialization returns
plain JSON: dicts and lists.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer

from ._frozen import FrozenDict, FrozenMapping, FrozenValue

if TYPE_CHECKING:
    from collections.abc import Mapping

SCHEMA_VERSION = "2.0.0"

type EntityId = UUID | str
Metadata = FrozenMapping
"""Free-form JSON fields, held as a read-only mapping."""


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class CaptureMode(StrEnum):
    """How much of a node's state change is recorded."""

    FULL = "full"
    DELTA = "delta"
    SELECTIVE = "selective"
    CUSTOM = "custom"
    NONE = "none"


class FailureMode(StrEnum):
    """What happens when an instrumentation operation fails."""

    FAIL_OPEN = "fail_open"
    FAIL_CLOSED = "fail_closed"
    STRICT = "strict"


class IdentityMetadataMode(StrEnum):
    """Whether per-call metadata may set a run's application and tenant.

    The application and tenant IDs name the namespace that stores read, write,
    and delete in. They are not proof of identity: see `XAIConfig.identity_metadata`.
    """

    REJECT = "reject"
    """A call whose metadata names another application or tenant raises ``ValueError``."""
    IGNORE = "ignore"
    """Identity metadata is ignored; the configured application and tenant are used."""
    TRUSTED = "trusted"
    """Metadata sets the application and tenant. Only for metadata your server builds."""


class ExecutionStatus(StrEnum):
    """Lifecycle status of an execution or a node execution."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ToolStatus(StrEnum):
    """Outcome of a single tool invocation."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class DecisionType(StrEnum):
    """Common decision categories; any non-empty string is also accepted."""

    ROUTING = "routing"
    CLASSIFICATION = "classification"
    TOOL_SELECTION = "tool_selection"
    APPROVAL = "approval"
    REJECTION = "rejection"
    ESCALATION = "escalation"
    HITL = "hitl"
    FINAL_RESPONSE = "final_response"
    CUSTOM = "custom"


class EvidenceType(StrEnum):
    """Common evidence categories; any non-empty string is also accepted."""

    STATE = "state"
    TOOL_RESULT = "tool_result"
    RETRIEVAL_DOCUMENT = "retrieval_document"
    MEMORY = "memory"
    RULE = "rule"
    POLICY = "policy"
    MODEL_OUTPUT = "model_output"
    CUSTOM = "custom"


class Audience(StrEnum):
    """Built-in explanation audiences; any string is also accepted."""

    DEVELOPER = "developer"
    AUDITOR = "auditor"
    BUSINESS = "business"
    END_USER = "end_user"


class MemoryOperation(StrEnum):
    """Direction of a memory access."""

    READ = "read"
    WRITE = "write"


class HumanInteractionType(StrEnum):
    """Kind of human-in-the-loop interaction."""

    INTERRUPT = "interrupt"
    APPROVAL = "approval"
    REJECTION = "rejection"
    EDIT = "edit"
    RESUME = "resume"


class PolicyAction(StrEnum):
    """The data-handling action a policy decision governs."""

    CAPTURE = "capture"
    EXPOSE = "expose"


class StateChangeKind(StrEnum):
    """How a state key changed between the states before and after a node."""

    ADDED = "added"
    """The key was absent before the node and present after it."""
    REMOVED = "removed"
    """The key was present before the node and absent after it."""
    UPDATED = "updated"
    """The key was present on both sides with different values."""
    UNCHANGED = "unchanged"
    """The key was present on both sides with equal values; recorded only by ``FULL`` capture."""


class CanonicalModel(BaseModel):
    """Base class for every versioned public contract."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Return the record with ``update`` applied, validated like a new record.

        Unlike `BaseModel.model_copy`, updated values are validated, so the
        result is as valid and deeply immutable as the original, and unknown
        fields are rejected. Records are immutable, so a copy is never needed
        to protect one: ``deep`` has no effect, and without ``update`` the
        record itself is returned.
        """
        del deep
        if not update:
            return self
        values = {name: getattr(self, name) for name in type(self).model_fields}
        return self.model_validate({**values, **update})


class IdentifiedModel(CanonicalModel):
    """A canonical model with a unique ID and a timezone-aware timestamp."""

    id: UUID = Field(default_factory=uuid4)
    timestamp: AwareDatetime = Field(default_factory=utc_now)


class ExecutionContext(CanonicalModel):
    """Correlation and isolation identifiers shared by every artifact of one run."""

    application_id: str
    tenant_id: str
    graph_id: str
    run_id: UUID = Field(default_factory=uuid4)
    thread_id: str | None = None
    trace_id: str | None = None
    checkpoint_id: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class ProvenanceLink(IdentifiedModel):
    """A lineage edge from an upstream ``source`` to a downstream ``target``.

    ``relation`` reads from the target back to the source, e.g. the target was
    ``DERIVED_FROM`` the source.
    """

    source_id: EntityId
    target_id: EntityId
    relation: Annotated[str, Field(min_length=1)]
    context: ExecutionContext
    metadata: Metadata = Field(default_factory=FrozenDict)


class EvidenceReference(CanonicalModel):
    """A reference from an explanation to a piece of supporting evidence."""

    evidence_id: UUID
    relationship: str = "supported_by"


class SourceReference(CanonicalModel):
    """Where a piece of evidence originated, by reference rather than by copy."""

    source_id: EntityId
    source_type: str
    uri: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class Evidence(IdentifiedModel):
    """Material supporting a decision: a summary plus a reference, never a payload dump."""

    evidence_type: EvidenceType | str
    context: ExecutionContext
    summary: str | None = None
    content_reference: str | None = None
    source: SourceReference | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    quality: float | None = Field(default=None, ge=0, le=1)
    metadata: Metadata = Field(default_factory=FrozenDict)


class StateChange(CanonicalModel):
    """One changed state key: its value before and after a node ran.

    ``kind`` tells a key that was added or removed apart from one whose value
    is ``None``: the absent side of an added or removed key is ``None``. It is
    ``None`` for a credential-named key present on both sides, whose hidden
    values are not compared, and for records written before it was added.
    """

    path: str
    before: FrozenValue = None
    after: FrozenValue = None
    kind: StateChangeKind | None = None


class StateTransition(IdentifiedModel):
    """The state changes produced by one node execution."""

    context: ExecutionContext
    node_id: str
    changes: tuple[StateChange, ...] = ()
    capture_mode: CaptureMode = CaptureMode.DELTA
    metadata: Metadata = Field(default_factory=FrozenDict)


class NodeExecution(IdentifiedModel):
    """Timing and outcome of one graph node execution."""

    context: ExecutionContext
    node_id: str
    parent_node_id: str | None = None
    status: ExecutionStatus
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    attempt: int = Field(default=1, ge=1)
    metadata: Metadata = Field(default_factory=FrozenDict)


class ToolExecution(IdentifiedModel):
    """Outcome and latency of one tool invocation."""

    context: ExecutionContext
    tool_id: str
    tool_name: str
    tool_call_id: str | None = None
    status: ToolStatus
    input_reference: str | None = None
    output_reference: str | None = None
    latency_ms: float | None = Field(default=None, ge=0)
    metadata: Metadata = Field(default_factory=FrozenDict)


class RetrievedDocument(CanonicalModel):
    """A retrieved document or chunk, identified by reference and rank."""

    document_id: str
    chunk_id: str | None = None
    rank: int | None = Field(default=None, ge=1)
    score: float | None = None
    selected: bool = True
    content_reference: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class RetrievalExecution(IdentifiedModel):
    """One retriever call and the documents it returned."""

    context: ExecutionContext
    retriever_id: str
    query_reference: str | None = None
    documents: tuple[RetrievedDocument, ...] = ()
    reranker: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class MemoryReference(IdentifiedModel):
    """A read from or write to long-term memory, by reference."""

    context: ExecutionContext
    memory_id: str
    operation: MemoryOperation
    namespace: str | None = None
    content_reference: str | None = None
    private: bool = True
    metadata: Metadata = Field(default_factory=FrozenDict)


class CheckpointReference(IdentifiedModel):
    """A framework checkpoint associated with a run."""

    context: ExecutionContext
    checkpoint_id: str
    parent_checkpoint_id: str | None = None
    restored: bool = False
    metadata: Metadata = Field(default_factory=FrozenDict)


class HumanInteraction(IdentifiedModel):
    """A human-in-the-loop interrupt, approval, rejection, edit, or resume."""

    context: ExecutionContext
    interaction_type: HumanInteractionType
    actor_reference: str | None = None
    request_reference: str | None = None
    response_reference: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class ExceptionEvent(IdentifiedModel):
    """An exception observed during a run, by type and message."""

    context: ExecutionContext
    exception_type: str
    message: str
    metadata: Metadata = Field(default_factory=FrozenDict)


class DecisionFactor(CanonicalModel):
    """A named, optionally weighted input to a decision."""

    name: str
    value: FrozenValue = None
    evidence_ids: tuple[UUID, ...] = ()
    weight: float | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class Decision(IdentifiedModel):
    """The action an application selected, its alternatives, factors, and evidence."""

    context: ExecutionContext
    decision_type: DecisionType | str
    selected_action: str
    candidate_actions: tuple[str, ...] = ()
    evidence_ids: tuple[UUID, ...] = ()
    provenance_ids: tuple[UUID, ...] = ()
    factors: tuple[DecisionFactor, ...] = ()
    policy_references: tuple[str, ...] = ()
    confidence: float | None = Field(default=None, ge=0, le=1)
    uncertainty: float | None = Field(default=None, ge=0, le=1)
    metadata: Metadata = Field(default_factory=FrozenDict)


class AttributionContribution(CanonicalModel):
    """One factor's or evidence item's signed contribution to a decision."""

    factor_id: EntityId
    factor_type: str
    score: float
    label: str | None = None
    evidence_ids: tuple[UUID, ...] = ()
    rationale: str | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)


class AttributionResult(IdentifiedModel):
    """The output of an attribution method: contributions plus the method that produced them."""

    context: ExecutionContext
    subject_id: EntityId
    method: str
    contributions: tuple[AttributionContribution, ...] = ()
    normalized: bool = False
    confidence: float | None = Field(default=None, ge=0, le=1)
    metadata: Metadata = Field(default_factory=FrozenDict)


class PolicyDecision(IdentifiedModel):
    """The outcome of a policy evaluation for one action and audience.

    For ``PolicyAction.EXPOSE``, each field is withheld when ``allowed`` is
    false, when the field is in ``denied_fields``, or when a nonempty
    ``allowed_fields`` does not name it. Denial wins across policies. A safe
    ``reason`` is included only when disclosure notes are allowed.

    When ``withhold_related`` is true, any restriction beyond the built-in
    raw-content and private-memory defaults replaces the explanation with a
    generic policy response. Set it to false only when partial disclosure is
    an intentional, reviewed choice.
    """

    context: ExecutionContext
    policy_id: str
    action: PolicyAction
    allowed: bool
    audience: Audience | str | None = None
    reason: str | None = None
    allowed_fields: frozenset[str] = frozenset()
    denied_fields: frozenset[str] = frozenset()
    withhold_related: bool = True
    metadata: Metadata = Field(default_factory=FrozenDict)

    @field_serializer("allowed_fields", "denied_fields")
    def _serialize_field_set(self, value: frozenset[str]) -> list[str]:
        return sorted(value)


class ExplanationContext(CanonicalModel):
    """The request to explain: an execution, an optional decision, and an audience."""

    execution: Execution
    decision: Decision | None = None
    evidence: tuple[Evidence, ...] = ()
    attribution: AttributionResult | None = None
    policies: tuple[PolicyDecision, ...] = ()
    audience: Audience | str = Audience.DEVELOPER


class Explanation(IdentifiedModel):
    """A policy-filtered, audience-specific account of a decision."""

    context: ExecutionContext
    audience: Audience | str
    summary: Annotated[str, Field(min_length=1)]
    reasons: tuple[str, ...] = ()
    supporting_evidence: tuple[EvidenceReference, ...] = ()
    contributing_factors: tuple[AttributionContribution, ...] = ()
    disclosure: tuple[str, ...] = ()
    metadata: Metadata = Field(default_factory=FrozenDict)


class Execution(IdentifiedModel):
    """The record of one graph run: status, timing, and everything observed during it.

    ``continuation_of`` is the ``run_id`` of the earlier run whose checkpoint
    this run continued from: the interrupted run it resumed, the failed run it
    retried, or the run whose history it replayed.
    """

    context: ExecutionContext
    status: ExecutionStatus
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    continuation_of: UUID | None = None
    nodes: tuple[NodeExecution, ...] = ()
    state_transitions: tuple[StateTransition, ...] = ()
    tools: tuple[ToolExecution, ...] = ()
    retrievals: tuple[RetrievalExecution, ...] = ()
    memory: tuple[MemoryReference, ...] = ()
    checkpoints: tuple[CheckpointReference, ...] = ()
    human_interactions: tuple[HumanInteraction, ...] = ()
    exceptions: tuple[ExceptionEvent, ...] = ()
    metadata: Metadata = Field(default_factory=FrozenDict)


class XAIEvent(IdentifiedModel):
    """Base class for canonical events; ``sequence`` orders events within a run."""

    context: ExecutionContext
    sequence: int = Field(ge=0)


class ExecutionStartedEvent(XAIEvent):
    """Emitted when a run starts."""

    event_type: Literal["execution.started"] = "execution.started"


class ExecutionCompletedEvent(XAIEvent):
    """Emitted when a run completes successfully."""

    event_type: Literal["execution.completed"] = "execution.completed"


class ExecutionFailedEvent(XAIEvent):
    """Emitted when a run fails or is cancelled."""

    event_type: Literal["execution.failed"] = "execution.failed"
    error: ExceptionEvent


class StateTransitionEvent(XAIEvent):
    """Emitted when a node's state change is recorded."""

    event_type: Literal["state.transition"] = "state.transition"
    transition: StateTransition


class NodeExecutionEvent(XAIEvent):
    """Emitted when a node finishes, fails, or is interrupted."""

    event_type: Literal["node.execution"] = "node.execution"
    node: NodeExecution


class ToolExecutionEvent(XAIEvent):
    """Emitted when a tool invocation finishes."""

    event_type: Literal["tool.execution"] = "tool.execution"
    tool: ToolExecution


class RetrievalExecutionEvent(XAIEvent):
    """Emitted when a retriever call finishes."""

    event_type: Literal["retrieval.execution"] = "retrieval.execution"
    retrieval: RetrievalExecution


class CheckpointEvent(XAIEvent):
    """Emitted when a checkpoint is linked to a run."""

    event_type: Literal["checkpoint"] = "checkpoint"
    checkpoint: CheckpointReference


class InterruptEvent(XAIEvent):
    """Emitted when a human interaction (interrupt, resume, approval, ...) is recorded."""

    event_type: Literal["interrupt"] = "interrupt"
    interaction: HumanInteraction


type CanonicalEvent = Annotated[
    ExecutionStartedEvent
    | ExecutionCompletedEvent
    | ExecutionFailedEvent
    | StateTransitionEvent
    | NodeExecutionEvent
    | ToolExecutionEvent
    | RetrievalExecutionEvent
    | CheckpointEvent
    | InterruptEvent,
    Field(discriminator="event_type"),
]
