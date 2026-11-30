from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from agxai import XAIRuntime
from agxai.core import Decision, DecisionFactor, RetrievedDocument
from agxai.core.inputs import (
    CheckpointInput,
    DecisionInput,
    EvidenceInput,
    ExplanationRequest,
    HumanInteractionInput,
    InputModel,
    MemoryInput,
    NodeExecutionInput,
    ProvenanceInput,
    RetrievalInput,
    StateDeltaInput,
    ToolExecutionInput,
)
from tests.helpers import context


def test_decision_candidates_must_include_the_selected_action() -> None:
    assert DecisionInput(selected_action="a", candidate_actions=["a", "b"]).candidate_actions == (
        "a",
        "b",
    )
    assert DecisionInput(selected_action="a").candidate_actions == ()
    with pytest.raises(ValidationError, match="candidate_actions must include selected_action"):
        DecisionInput(selected_action="a", candidate_actions=["b"])


@pytest.mark.parametrize("field", ["id", "context", "timestamp", "unknown"])
def test_inputs_reject_runtime_owned_and_unknown_fields(field: str) -> None:
    fields: dict[str, Any] = {"evidence_type": "rule", field: "x"}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        EvidenceInput.model_validate(fields)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_inputs_reject_non_finite_floats(value: float) -> None:
    with pytest.raises(ValidationError):
        ToolExecutionInput(tool_name="search", latency_ms=value)


def test_inputs_reject_empty_names_and_are_frozen() -> None:
    with pytest.raises(ValidationError):
        DecisionInput(selected_action="")
    request = ToolExecutionInput(tool_name="search")
    with pytest.raises(ValidationError):
        request.tool_name = "other"  # pyrefly: ignore[read-only]


def _requests() -> list[InputModel | ExplanationRequest]:
    return [
        EvidenceInput(evidence_type="rule"),
        DecisionInput(selected_action="a"),
        ToolExecutionInput(tool_name="search"),
        RetrievalInput(retriever_id="r"),
        CheckpointInput(checkpoint_id="c"),
        MemoryInput(memory_id="m", operation="read"),
        ProvenanceInput(source_id="s", target_id="t", relation="DERIVED_FROM"),
        HumanInteractionInput(interaction_type="approval"),
        NodeExecutionInput(node_id="n", status="completed", started_at=datetime.now(UTC)),
        StateDeltaInput(node_id="n"),
        ExplanationRequest(
            decision=Decision(context=context(), decision_type="routing", selected_action="a")
        ),
    ]


@pytest.mark.parametrize("request_model", _requests(), ids=lambda item: type(item).__name__)
def test_every_request_field_rejects_reassignment(request_model: BaseModel) -> None:
    for name in type(request_model).model_fields:
        with pytest.raises(ValidationError, match="frozen"):
            setattr(request_model, name, getattr(request_model, name))


@pytest.mark.parametrize(
    ("model", "field", "items"),
    [
        (DecisionInput, "candidate_actions", ["a", "b"]),
        (DecisionInput, "evidence_ids", [uuid4()]),
        (DecisionInput, "provenance_ids", [uuid4()]),
        (DecisionInput, "factors", [DecisionFactor(name="score", value=1)]),
        (DecisionInput, "policy_references", ["policy"]),
        (RetrievalInput, "documents", [RetrievedDocument(document_id="d")]),
    ],
)
def test_request_collections_are_tuples_copied_from_the_caller(
    model: type[BaseModel], field: str, items: list[Any]
) -> None:
    required = {"selected_action": "a"} if model is DecisionInput else {"retriever_id": "r"}
    request = model(**required, **{field: items})
    value = getattr(request, field)
    expected = tuple(items)

    assert isinstance(value, tuple)
    assert value == expected
    with pytest.raises(AttributeError):
        value.append(items[0])  # pyrefly: ignore[missing-attribute]
    items.clear()
    assert getattr(request, field) == expected


def test_a_validated_decision_request_cannot_be_made_invalid() -> None:
    candidates = ["review"]
    request = DecisionInput(selected_action="review", candidate_actions=candidates)

    candidates[0] = "approve"
    with pytest.raises(AttributeError):
        request.candidate_actions.remove("review")  # pyrefly: ignore[missing-attribute]
    assert request.selected_action in request.candidate_actions


def test_nested_models_validate_assignment_and_metadata_is_a_new_top_level_dict() -> None:
    factor = DecisionFactor(name="score", value=1)
    metadata: dict[str, Any] = {"nested": {"k": "v"}}
    request = DecisionInput(selected_action="a", factors=[factor], metadata=metadata)

    # Documented limits: nested models and metadata values are the caller's objects.
    assert request.factors[0] is factor
    assert request.metadata is not metadata
    assert request.metadata["nested"] is metadata["nested"]
    with pytest.raises(ValidationError):
        factor.weight = "heavy"  # pyrefly: ignore[bad-assignment]


async def test_recorded_records_are_isolated_from_later_request_mutation() -> None:
    runtime = XAIRuntime()
    run = await runtime.start_run()
    factor = DecisionFactor(name="score", value={"raw": 1}, evidence_ids=[uuid4()])
    metadata: dict[str, Any] = {"nested": {"k": "v"}}
    document = RetrievedDocument(document_id="d", metadata={"tags": ["a"]})
    decision_request = DecisionInput(selected_action="a", factors=[factor], metadata=metadata)
    retrieval_request = RetrievalInput(retriever_id="r", documents=[document])

    decision = await runtime.record_decision(decision_request, run=run)
    retrieval = await runtime.record_retrieval(retrieval_request, run=run)

    # Through the caller's retained references ...
    factor.value = {"raw": 2}
    factor.evidence_ids.clear()
    metadata["nested"]["k"] = "changed"
    tags = document.metadata["tags"]
    assert isinstance(tags, list)
    tags.append("b")
    # ... and through objects returned by the request's fields.
    decision_request.metadata["added"] = True
    decision_request.factors[0].name = "renamed"

    assert decision.factors[0].name == "score"
    assert decision.factors[0].value == {"raw": 1}
    assert len(decision.factors[0].evidence_ids) == 1
    assert decision.metadata == {"nested": {"k": "v"}}
    assert retrieval.documents[0].metadata == {"tags": ["a"]}
    assert run.decisions == [decision]
    assert run.execution.retrievals == [retrieval]
    await runtime.close()


async def test_runtime_revalidates_nested_values_mutated_in_place() -> None:
    runtime = XAIRuntime()
    run = await runtime.start_run()
    factor = DecisionFactor(name="score", value=1)
    request = DecisionInput(selected_action="a", factors=[factor])
    factor.evidence_ids.append("not-a-uuid")  # pyrefly: ignore[bad-argument-type]

    with pytest.raises(ValueError, match="failed validation"):
        await runtime.record_decision(request, run=run)
    assert run.decisions == []
    await runtime.close()


def test_requests_round_trip_through_json_and_publish_array_schemas() -> None:
    request = DecisionInput(
        selected_action="a",
        candidate_actions=["a", "b"],
        evidence_ids=[uuid4()],
        factors=[DecisionFactor(name="score", value=0.5)],
        metadata={"source": "test"},
    )

    data = request.model_dump(mode="json")
    assert data["candidate_actions"] == ["a", "b"]
    assert DecisionInput.model_validate_json(request.model_dump_json()) == request
    assert DecisionInput.model_validate(data) == request
    schema = DecisionInput.model_json_schema()["properties"]
    assert schema["candidate_actions"]["type"] == "array"
    assert schema["factors"]["items"] == {"$ref": "#/$defs/DecisionFactor"}


def test_invalid_collection_items_report_their_position() -> None:
    with pytest.raises(ValidationError) as error:
        DecisionInput(selected_action="a", evidence_ids=[uuid4(), "bad"])
    assert error.value.errors()[0]["loc"] == ("evidence_ids", 1)
