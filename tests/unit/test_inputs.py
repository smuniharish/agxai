from __future__ import annotations

import copy
import pickle
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from agxai import (
    ExecutionStatus,
    FinishRunRequest,
    LineageQuery,
    RecordLookup,
    Run,
    RunInterrupt,
    StartRunRequest,
    XAIRuntime,
)
from agxai.core.inputs import (
    CheckpointInput,
    DecisionFactorInput,
    DecisionInput,
    EvidenceInput,
    ExplanationRequest,
    HumanInteractionInput,
    InputModel,
    MemoryInput,
    NodeExecutionInput,
    ProvenanceInput,
    RetrievalInput,
    RetrievedDocumentInput,
    SourceReferenceInput,
    StateDeltaInput,
    ToolExecutionInput,
)
from tests.helpers import execution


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


def _requests() -> list[BaseModel]:
    context = execution().context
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
        SourceReferenceInput(source_id="s", source_type="policy"),
        RetrievedDocumentInput(document_id="d"),
        DecisionFactorInput(name="f"),
        ExplanationRequest(decision_id=uuid4()),
        StartRunRequest(context=context, continuation_of=uuid4()),
        FinishRunRequest(run=Run(execution()), interrupts=[RunInterrupt(id="i")]),
        RunInterrupt(id="i", value={"a": [1]}),
        RecordLookup(entity_id="e", context=context),
        LineageQuery(entity_id="e", context=context, max_depth=2),
    ]


@pytest.mark.parametrize("request_model", _requests(), ids=lambda item: type(item).__name__)
def test_every_request_rejects_unknown_fields(request_model: BaseModel) -> None:
    fields = {name: getattr(request_model, name) for name in type(request_model).model_fields}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        type(request_model)(**fields, unexpected=1)


def test_finish_requests_keep_the_run_and_derive_the_outcome_by_priority() -> None:
    run = Run(execution())
    error = ValueError("bad")
    interrupt = RunInterrupt(id="i")

    assert FinishRunRequest(run=run).run is run
    assert FinishRunRequest(run=run).status is ExecutionStatus.COMPLETED
    assert FinishRunRequest(run=run, pending_nodes=["n"]).status is ExecutionStatus.INTERRUPTED
    assert (
        FinishRunRequest(run=run, error=error, interrupts=[interrupt]).status
        is ExecutionStatus.FAILED
    )
    assert (
        FinishRunRequest(run=run, error=error, cancelled=True).status is ExecutionStatus.CANCELLED
    )
    with pytest.raises(ValidationError):
        FinishRunRequest(run=cast("Any", execution()))
    with pytest.raises(ValidationError):
        LineageQuery(entity_id="e", context=execution().context, max_depth=0)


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
        (DecisionInput, "factors", [DecisionFactorInput(name="score", value=1)]),
        (DecisionInput, "policy_references", ["policy"]),
        (RetrievalInput, "documents", [RetrievedDocumentInput(document_id="d")]),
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


_MUTATIONS: list[Callable[[Any], object]] = [
    lambda value: value.__setitem__("added", 1),
    lambda value: value.pop("nested"),
    lambda value: value["nested"].__setitem__("k", "changed"),
    lambda value: value["items"].append(3),
    lambda value: value["items"][1].__setitem__("deep", False),
]


def _metadata() -> dict[str, Any]:
    return {"nested": {"k": "v"}, "items": [1, {"deep": True}]}


def _frozen_metadata() -> dict[str, Any]:
    return {"nested": {"k": "v"}, "items": (1, {"deep": True})}


@pytest.mark.parametrize(
    "build",
    [
        lambda metadata: EvidenceInput(evidence_type="rule", metadata=metadata),
        lambda metadata: DecisionInput(selected_action="a", metadata=metadata),
        lambda metadata: ToolExecutionInput(tool_name="t", metadata=metadata),
        lambda metadata: RetrievalInput(retriever_id="r", metadata=metadata),
        lambda metadata: CheckpointInput(checkpoint_id="c", metadata=metadata),
        lambda metadata: MemoryInput(memory_id="m", operation="read", metadata=metadata),
        lambda metadata: ProvenanceInput(
            source_id="s", target_id="t", relation="USED", metadata=metadata
        ),
        lambda metadata: HumanInteractionInput(interaction_type="approval", metadata=metadata),
        lambda metadata: NodeExecutionInput(
            node_id="n", status="completed", started_at=datetime.now(UTC), metadata=metadata
        ),
        lambda metadata: StateDeltaInput(node_id="n", metadata=metadata),
        lambda metadata: SourceReferenceInput(source_id="s", source_type="t", metadata=metadata),
        lambda metadata: RetrievedDocumentInput(document_id="d", metadata=metadata),
        lambda metadata: DecisionFactorInput(name="f", metadata=metadata),
    ],
)
@pytest.mark.parametrize("mutate", _MUTATIONS)
def test_metadata_is_deeply_immutable_and_isolated_from_the_caller(
    build: Callable[[dict[str, Any]], InputModel], mutate: Callable[[Any], object]
) -> None:
    metadata = _metadata()
    request = build(metadata)

    mutate(metadata)
    with pytest.raises((TypeError, AttributeError)):
        mutate(request.metadata)
    assert request.metadata == _frozen_metadata()
    assert request.model_dump()["metadata"] == _metadata()


@pytest.mark.parametrize("mutate", _MUTATIONS)
@pytest.mark.parametrize("field", ["before", "after"])
def test_state_snapshots_are_deeply_immutable_and_isolated_from_the_caller(
    field: str, mutate: Callable[[Any], object]
) -> None:
    state = _metadata()
    request = StateDeltaInput.model_validate({"node_id": "n", field: state})

    mutate(state)
    with pytest.raises((TypeError, AttributeError)):
        mutate(getattr(request, field))
    assert getattr(request, field) == _frozen_metadata()


def test_nested_request_models_and_factor_values_are_deeply_immutable() -> None:
    value: dict[str, Any] = {"scores": [1, 2], "detail": {"k": "v"}}
    evidence_ids = [uuid4()]
    factor = DecisionFactorInput(name="score", value=value, evidence_ids=evidence_ids)
    request = DecisionInput(selected_action="a", factors=[factor])
    evidence = EvidenceInput(
        evidence_type="rule", source=SourceReferenceInput(source_id="s", source_type="policy")
    )
    retrieval = RetrievalInput(
        retriever_id="r", documents=[RetrievedDocumentInput(document_id="d")]
    )

    value["scores"].append(3)
    value["detail"]["k"] = "changed"
    evidence_ids.clear()
    nested = request.factors[0]
    with pytest.raises(ValidationError, match="frozen"):
        nested.name = "renamed"  # pyrefly: ignore[read-only]
    assert evidence.source is not None
    with pytest.raises(ValidationError, match="frozen"):
        evidence.source.uri = "https://example.test"  # pyrefly: ignore[read-only]
    with pytest.raises(ValidationError, match="frozen"):
        retrieval.documents[0].selected = False  # pyrefly: ignore[read-only]
    assert isinstance(nested.value, Mapping)
    with pytest.raises(AttributeError):
        nested.value["scores"].append(4)  # pyrefly: ignore[bad-index, missing-attribute]
    with pytest.raises(TypeError):
        nested.value["detail"]["k"] = "changed"  # pyrefly: ignore[bad-index, unsupported-operation]
    with pytest.raises(AttributeError):
        nested.evidence_ids.clear()  # pyrefly: ignore[missing-attribute]
    assert nested.value == {"scores": (1, 2), "detail": {"k": "v"}}
    assert len(nested.evidence_ids) == 1
    assert request.model_dump()["factors"][0]["value"] == {"scores": [1, 2], "detail": {"k": "v"}}


def test_metadata_and_states_are_sanitized_json_from_construction() -> None:
    class Opaque:
        pass

    request = DecisionInput(
        selected_action="a",
        metadata={"api_key": "sk-secret", "object": Opaque(), "tags": {"b"}, 1: "int key"},  # pyrefly: ignore[bad-assignment]
    )
    delta = StateDeltaInput(node_id="n", before={"token": "t", "object": Opaque()})

    assert request.metadata == {
        "api_key": "[not captured]",
        "object": "<unsupported: Opaque>",
        "tags": ("b",),
        "1": "int key",
    }
    assert delta.before == {"token": "[not captured]", "object": "<unsupported: Opaque>"}
    with pytest.raises(ValidationError):
        DecisionInput(selected_action="a", metadata="not a mapping")  # pyrefly: ignore[bad-argument-type]


def test_factor_values_must_be_json() -> None:
    with pytest.raises(ValidationError) as error:
        DecisionFactorInput(name="f", value=object())  # pyrefly: ignore[bad-argument-type]
    assert error.value.errors()[0]["loc"][0] == "value"
    with pytest.raises(ValidationError):
        DecisionFactorInput(name="f", value=float("nan"))


def test_requests_hash_copy_and_pickle_by_value() -> None:
    request = DecisionInput(
        selected_action="a",
        factors=[DecisionFactorInput(name="f", value={"n": [1]})],
        metadata=_metadata(),
    )

    assert copy.deepcopy(request) == request
    assert request.model_copy(deep=True) == request
    assert pickle.loads(pickle.dumps(request)) == request  # noqa: S301 - the test's own data
    same = DecisionInput.model_validate(request.model_dump())
    assert same == request
    assert hash(same) == hash(request)


async def test_recorded_records_are_isolated_from_the_request_and_caller() -> None:
    runtime = XAIRuntime()
    run = await runtime.start_run(StartRunRequest())
    value: dict[str, Any] = {"raw": [1]}
    metadata = _metadata()
    decision_request = DecisionInput(
        selected_action="a",
        factors=[DecisionFactorInput(name="score", value=value)],
        metadata=metadata,
    )
    retrieval_request = RetrievalInput(
        retriever_id="r", documents=[RetrievedDocumentInput(document_id="d", metadata=metadata)]
    )

    with runtime.activate_run(run):
        decision = await runtime.record_decision(decision_request)
        retrieval = await runtime.record_retrieval(retrieval_request)
    value["raw"].append(2)
    metadata["nested"]["k"] = "changed"
    with pytest.raises(TypeError):
        decision.metadata["nested"]["k"] = "changed via record"  # pyrefly: ignore[unsupported-operation]

    assert decision.factors[0].value == {"raw": (1,)}
    assert retrieval.documents[0].metadata == _frozen_metadata()
    assert run.decisions[0].metadata == _frozen_metadata()
    assert decision_request.metadata == _frozen_metadata()
    assert run.execution.retrievals == (retrieval,)
    await runtime.close()


def test_requests_round_trip_through_json_and_publish_array_schemas() -> None:
    request = DecisionInput(
        selected_action="a",
        candidate_actions=["a", "b"],
        evidence_ids=[uuid4()],
        factors=[DecisionFactorInput(name="score", value={"weights": [0.5]})],
        metadata={"source": {"nested": ["test"]}},
    )

    data = request.model_dump(mode="json")
    assert data["candidate_actions"] == ["a", "b"]
    assert data["metadata"] == {"source": {"nested": ["test"]}}
    assert data["factors"][0]["value"] == {"weights": [0.5]}
    assert DecisionInput.model_validate_json(request.model_dump_json()) == request
    assert DecisionInput.model_validate(data) == request
    schema = DecisionInput.model_json_schema()["properties"]
    assert schema["candidate_actions"]["type"] == "array"
    assert schema["factors"]["items"] == {"$ref": "#/$defs/DecisionFactorInput"}
    assert schema["metadata"]["type"] == "object"
    assert schema["metadata"]["default"] == {}


def test_invalid_collection_items_report_their_position() -> None:
    with pytest.raises(ValidationError) as error:
        DecisionInput(selected_action="a", evidence_ids=[uuid4(), "bad"])
    assert error.value.errors()[0]["loc"] == ("evidence_ids", 1)
