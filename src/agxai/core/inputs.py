"""Typed request models accepted by the `XAIRuntime` recording and explanation APIs.

Each request model is the caller-supplied part of one operation. The runtime
owns every generated field of the persisted entity it builds from it — the
``id``, ``timestamp``, ``context``, and event sequence — so a caller cannot
spoof them. Request models are frozen, reject unknown fields, and reject
non-finite floats. Validation uses Pydantic's default (lax) mode, so enum
values may be passed as their strings, numeric strings are coerced, and any
sequence is accepted for a tuple field.

Immutability is shallow and deliberate. Fields cannot be reassigned, and
collection fields are tuples copied from the caller's sequence, so a validated
request cannot later fail its own validation. Nested canonical models
(`DecisionFactor`, `RetrievedDocument`, `SourceReference`, `Decision`) are the
instances the caller passed; they validate attribute assignment but are not
frozen. ``metadata`` is a new top-level dict whose values are the caller's
objects, and `StateDeltaInput` states are framework values held by reference.

The runtime does not trust any of these to stay unchanged: when an operation
is called, it builds the record from a re-validated, sanitized deep copy. A
record never shares a mutable object with its request, and later changes to
the request or to objects the caller still holds do not reach recorded data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .models import (
    Audience,
    Decision,
    DecisionFactor,
    DecisionType,
    EntityId,
    EvidenceType,
    ExecutionStatus,
    HumanInteractionType,
    MemoryOperation,
    RetrievedDocument,
    SourceReference,
    ToolStatus,
)

type Name = Annotated[str, Field(min_length=1)]
type Score = Annotated[float, Field(ge=0, le=1)]


class InputModel(BaseModel):
    """Base class for request models: immutable, closed, and finite."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    metadata: dict[str, Any] = Field(default_factory=dict)
    """Additional fields; sanitized to JSON by the runtime before storage."""


class EvidenceInput(InputModel):
    """Material that supports an upcoming decision; see `XAIRuntime.record_evidence`.

    Raw content is referenced through ``content_reference``, never embedded.
    ``EvidenceAttribution`` scores evidence as ``confidence * quality``.
    """

    evidence_type: EvidenceType | Name
    summary: str | None = None
    content_reference: str | None = None
    source: SourceReference | None = None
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
    factors: tuple[DecisionFactor, ...] = ()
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
    documents: tuple[RetrievedDocument, ...] = ()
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

    The states are framework values and are never stored as given: the
    runtime selects keys by ``XAIConfig.capture_state`` and sanitizes values.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    node_id: Name
    before: Mapping[str, Any] | None = None
    after: Mapping[str, Any] | None = None


class ExplanationRequest(BaseModel):
    """A request to explain a recorded decision; see `XAIRuntime.explain_decision`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Decision
    audience: Audience | Name = Audience.DEVELOPER
