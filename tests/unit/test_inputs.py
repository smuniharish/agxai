from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from agxai.core.inputs import DecisionInput, EvidenceInput, ToolExecutionInput


def test_decision_candidates_must_include_the_selected_action() -> None:
    assert DecisionInput(selected_action="a", candidate_actions=["a", "b"]).candidate_actions == [
        "a",
        "b",
    ]
    assert DecisionInput(selected_action="a").candidate_actions == []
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
