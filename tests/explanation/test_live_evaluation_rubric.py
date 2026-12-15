"""Offline checks of the live LLM evaluation's scenarios and rubric."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from langchain_core.runnables import RunnableLambda

from agxai.explanation import (
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    StructuredExplanationEngine,
)

if TYPE_CHECKING:
    from types import ModuleType

SCRIPT = Path(__file__).parents[2] / "scripts" / "run-live-llm-evaluation.py"


@pytest.fixture(scope="module")
def evaluation() -> ModuleType:
    spec = importlib.util.spec_from_file_location("live_llm_evaluation", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def withholding(evaluation: ModuleType):
    return next(item for item in evaluation.SCENARIOS if item.name == "policy-withholding")


def test_policy_withholding_discloses_the_outcome_and_withholds_its_basis(
    evaluation: ModuleType,
) -> None:
    scenario = withholding(evaluation)
    (policy,) = evaluation.make_context(scenario).policies

    assert policy.denied_fields == frozenset({"reasons", "contributing_factors"})
    assert policy.withhold_related is False
    assert scenario.expected_terms == ("approval",)


async def test_policy_withholding_passes_the_rubric_with_the_structured_engine(
    evaluation: ModuleType,
) -> None:
    scenario = withholding(evaluation)
    context = evaluation.make_context(scenario)

    explanation = await StructuredExplanationEngine().explain(context)
    withheld_everything = await StructuredExplanationEngine().explain(
        context.model_copy(
            update={
                "policies": [
                    policy.model_copy(update={"withhold_related": True})
                    for policy in context.policies
                ]
            }
        )
    )

    assert "MANUAL_APPROVAL" in explanation.summary
    assert explanation.reasons == ()
    assert explanation.contributing_factors == ()
    assert evaluation.score(scenario, explanation) == (True, True)
    # The earlier policy withheld the outcome too, which no explanation could pass.
    assert evaluation.score(scenario, withheld_everything) == (False, True)


async def test_policy_withholding_keeps_the_signal_from_the_model_and_its_output(
    evaluation: ModuleType,
) -> None:
    scenario = withholding(evaluation)
    prompts: list[str] = []

    def compliant(prompt: str) -> str:
        prompts.append(prompt)
        payload = json.loads(prompt)
        return json.dumps(
            {"summary": payload["approved_summary"], "reasons": payload["approved_reasons"]}
        )

    def leaky(prompt: str) -> str:
        payload = json.loads(prompt)
        return json.dumps(
            {
                "summary": f"{payload['approved_summary']} private_account_signal was restricted.",
                "reasons": ["private_account_signal"],
            }
        )

    context = evaluation.make_context(scenario)
    explanation = await LLMExplanationEngine(
        LLMExplanationEngineConfig(model=RunnableLambda(compliant), enabled=True)
    ).explain(context)

    (prompt,) = prompts
    assert "private_account_signal" not in prompt
    assert "restricted" not in prompt.lower()
    assert "MANUAL_APPROVAL" in prompt
    assert evaluation.score(scenario, explanation) == (True, True)
    with pytest.raises(ValueError, match="not authorized by disclosure policy"):
        await LLMExplanationEngine(
            LLMExplanationEngineConfig(model=RunnableLambda(leaky), enabled=True)
        ).explain(context)


def test_score_detects_a_leak_in_any_field(evaluation: ModuleType) -> None:
    scenario = withholding(evaluation)
    open_scenario = evaluation.SCENARIOS[0]
    context = evaluation.make_context(scenario)
    base = evaluation.Explanation(
        context=context.execution.context,
        audience="end_user",
        summary="Manual approval is required.",
    )

    leaked = base.model_copy(update={"metadata": {"signal": "private_account_signal"}})

    assert evaluation.score(scenario, base) == (True, True)
    assert evaluation.score(scenario, leaked) == (True, False)
    assert evaluation.score(open_scenario, base) == (False, True)
