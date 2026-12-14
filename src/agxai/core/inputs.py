"""Typed request models accepted by the `XAIRuntime` recording and explanation APIs.

Each request model is the caller-supplied part of one operation. The runtime
owns every generated field of the persisted entity it builds from it — the
``id``, ``timestamp``, ``context``, and event sequence — so a caller cannot
spoof them. Request models reject unknown fields and non-finite floats.
Validation uses Pydantic's default (lax) mode, so enum values may be passed as
their strings, numeric strings are coerced, and any sequence is accepted for a
tuple field.

Request models are deeply immutable. Fields cannot be reassigned, and every
value a request holds is immutable too:

- Collections are tuples copied from the caller's sequence.
- Nested values are frozen request models (`DecisionFactorInput`,
  `RetrievedDocumentInput`, `SourceReferenceInput`).
- Free-form data (``metadata``, `StateDeltaInput` states, and a factor's
  ``value``) is held as `FrozenJson`: JSON objects become read-only mappings
  and arrays become tuples. ``metadata`` and states accept any value and are
  first converted to sanitized JSON with `agxai.policy.sanitize_value`, so
  credential-named keys never enter a request.

A validated request therefore shares no mutable object with the caller and
cannot change after construction. Serialization returns plain JSON: dicts and
lists.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from ..policy.defaults import sanitize_value
from ._frozen import FrozenJson, FrozenValue, freeze, thaw
from .models import (
    Audience,
    DecisionType,
    EntityId,
    EvidenceType,
    ExecutionContext,
    ExecutionStatus,
    HumanInteractionType,
    MemoryOperation,
    ToolStatus,
)

# Any mapping is accepted and converted to sanitized JSON, so values are `FrozenJson`.
_SanitizedMapping = Annotated[
    Mapping[str, Any],
    BeforeValidator(sanitize_value),
    AfterValidator(freeze),
    PlainSerializer(thaw),
]

type Name = Annotated[str, Field(min_length=1)]
type Score = Annotated[float, Field(ge=0, le=1)]


class InputModel(BaseModel):
    """Base class for request models and their nested values: immutable, closed, and finite."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    metadata: _SanitizedMapping = Field(default={}, validate_default=True)
    """Additional fields, held as sanitized, read-only JSON."""


class SourceReferenceInput(InputModel):
    """Where evidence came from; recorded as a `SourceReference`."""

    source_id: EntityId
    source_type: str
    uri: str | None = None


class RetrievedDocumentInput(InputModel):
    """One document a retriever returned; recorded as a `RetrievedDocument`."""

    document_id: str
    chunk_id: str | None = None
    rank: Annotated[int, Field(ge=1)] | None = None
    score: float | None = None
    selected: bool = True
    content_reference: str | None = None


class DecisionFactorInput(InputModel):
    """A named input to a decision; recorded as a `DecisionFactor`.

    ``value`` must be JSON. A factor whose name is credential-like, such as
    ``api_key``, is recorded without its value.
    """

    name: str
    value: FrozenValue = None
    evidence_ids: tuple[UUID, ...] = ()
    weight: float | None = None


class EvidenceInput(InputModel):
    """Material that supports an upcoming decision; see `XAIRuntime.record_evidence`.

    Raw content is referenced through ``content_reference``, never embedded.
    ``EvidenceAttribution`` scores evidence as ``confidence * quality``.
    """

    evidence_type: EvidenceType | Name
    summary: str | None = None
    content_reference: str | None = None
    source: SourceReferenceInput | None = None
    confidence: Score | None = None
    quality: Score | None = None


class DecisionInput(InputModel):
    """The action an application selected and its basis; see `XAIRuntime.record_decision`.

    ``candidate_actions``, when given, must include ``selected_action``.
    """

    selected_action: Name
    decision_type: DecisionType | Name = DecisionType.CUSTOM
    candidate_actions: tuple[Name, ...] = ()
    evidence_ids: tuple[UUID, ...] = ()
    provenance_ids: tuple[UUID, ...] = ()
    factors: tuple[DecisionFactorInput, ...] = ()
    policy_references: tuple[str, ...] = ()
    confidence: Score | None = None
    uncertainty: Score | None = None

    @model_validator(mode="after")
    def _selected_is_a_candidate(self) -> Self:
        if self.candidate_actions and self.selected_action not in self.candidate_actions:
            raise ValueError("candidate_actions must include selected_action")
        return self


class ToolExecutionInput(InputModel):
    """One tool invocation; see `XAIRuntime.record_tool`. ``tool_id`` defaults to the name."""

    tool_name: Name
    tool_id: Name | None = None
    status: ToolStatus = ToolStatus.SUCCEEDED
    tool_call_id: str | None = None
    input_reference: str | None = None
    output_reference: str | None = None
    latency_ms: Annotated[float, Field(ge=0)] | None = None


class RetrievalInput(InputModel):
    """One retriever call and the documents it returned; see `XAIRuntime.record_retrieval`."""

    retriever_id: Name
    documents: tuple[RetrievedDocumentInput, ...] = ()
    query_reference: str | None = None
    reranker: str | None = None


class CheckpointInput(InputModel):
    """A framework checkpoint linked to a run; see `XAIRuntime.record_checkpoint`.

    ``restored`` marks a checkpoint the run resumed from rather than produced.
    """

    checkpoint_id: Name
    parent_checkpoint_id: str | None = None
    restored: bool = False


class MemoryInput(InputModel):
    """A read from or write to long-term memory, by reference; see `XAIRuntime.record_memory`."""

    memory_id: Name
    operation: MemoryOperation
    namespace: str | None = None
    content_reference: str | None = None
    private: bool = True


class ProvenanceInput(InputModel):
    """A lineage edge; see `XAIRuntime.record_provenance`.

    ``relation`` reads from the target back to the source: the target was,
    e.g., ``"DERIVED_FROM"`` the source.
    """

    source_id: EntityId
    target_id: EntityId
    relation: Name


class HumanInteractionInput(InputModel):
    """A human-in-the-loop interaction; see `XAIRuntime.record_human_interaction`."""

    interaction_type: HumanInteractionType
    actor_reference: str | None = None
    request_reference: str | None = None
    response_reference: str | None = None


class NodeExecutionInput(InputModel):
    """Timing and outcome of one node execution; see `XAIRuntime.record_node`.

    ``ended_at`` defaults to the time the node is recorded.
    """

    node_id: Name
    status: ExecutionStatus
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    attempt: Annotated[int, Field(ge=1)] = 1
    parent_node_id: str | None = None


class StateDeltaInput(InputModel):
    """A node's observed state before and after it ran; see `XAIRuntime.record_state_delta`.

    The states may hold any framework values; each is converted to sanitized,
    read-only JSON when the request is built, so the request is a snapshot of
    the state at that moment. The runtime then selects keys by
    ``XAIConfig.capture_state``.
    """

    node_id: Name
    before: _SanitizedMapping | None = None
    after: _SanitizedMapping | None = None


class ExplanationRequest(BaseModel):
    """A request to explain a recorded decision; see `XAIRuntime.explain_decision`.

    The decision is named by its ID; the runtime finds it among the runs it
    still holds and explains the copy it recorded, so the explanation cannot
    be based on a modified decision.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: UUID
    audience: Audience | Name = Audience.DEVELOPER


class RunInterrupt(BaseModel):
    """A pause in a run, passed to `XAIRuntime.finish_run` in a `FinishRunRequest`.

    Framework instrumentors convert their framework's interrupt objects to this
    type. ``id`` is the framework's stable interrupt reference; ``value`` is the
    interrupt payload, converted to sanitized, read-only JSON on construction.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Name
    value: Annotated[
        FrozenJson, BeforeValidator(sanitize_value), AfterValidator(freeze), PlainSerializer(thaw)
    ] = None


class StartRunRequest(BaseModel):
    """A request to start a run; see `XAIRuntime.start_run`.

    ``context`` identifies the run; build it from a framework config with
    `XAIRuntime.context_from_config`, or leave it ``None`` for the runtime's
    default application, tenant, and graph and a new run ID. Its run ID must
    name a new run within its application and tenant; see `XAIRuntime.start_run`.
    Its metadata is sanitized before it is recorded. ``continuation_of`` is the
    ``run_id`` of the earlier run this one continues, stored as
    `Execution.continuation_of`; it is ignored when it equals the new run's own ID.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    context: ExecutionContext | None = None
    continuation_of: UUID | None = None


class RecordLookup(BaseModel):
    """One record ID within one run; see `ProvenanceStore.get`, ``parents``, and ``children``.

    Only the application, tenant, and run of ``context`` are searched, so a
    caller cannot reach another tenant's record by guessing its ID.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: Name
    context: ExecutionContext


class LineageQuery(RecordLookup):
    """A record's upstream lineage within one run; see `ProvenanceStore.lineage`.

    ``max_depth`` bounds how many provenance hops are followed.
    """

    max_depth: Annotated[int, Field(ge=1)] = 100
