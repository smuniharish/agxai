"""Run one recorded decision through every policy x audience x engine combination.

Two exposure policies (permissive, and audience-scoped: business and end-user audiences
get the outcome and reasons only) are combined with the four built-in audiences and
both explanation engines. The deterministic engine always runs; the LLM engine runs
when ``OPENAI_API_KEY`` is set (optionally ``OPENAI_BASE_URL`` and ``OPENAI_MODEL``).
Every row is checked against the policy, so a disclosure regression fails the script.

Run with:

    uv run --extra llm-openai python examples/explanation_disclosure_matrix.py
"""

import asyncio
import os
import time
from contextlib import AsyncExitStack

from _shared import chat_model

from agxai import (
    Audience,
    DecisionFactorInput,
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    ExplanationContext,
    ExplanationEngine,
    ExplanationRequest,
    FinishRunRequest,
    LLMExplanationEngine,
    LLMExplanationEngineConfig,
    PolicyAction,
    PolicyDecision,
    PolicyProvider,
    StartRunRequest,
    StructuredExplanationEngine,
    XAIConfig,
    XAIRuntime,
)

RESTRICTED = frozenset({Audience.BUSINESS, Audience.END_USER})


class PermissivePolicy(PolicyProvider):
    async def evaluate(self, context: ExplanationContext) -> PolicyDecision:
        return PolicyDecision(
            context=context.execution.context,
            policy_id="permissive",
            action=PolicyAction.EXPOSE,
            allowed=True,
            audience=context.audience,
            reason="Full disclosure to every audience.",
        )


class AudienceScopedPolicy(PolicyProvider):
    async def evaluate(self, context: ExplanationContext) -> PolicyDecision:
        restricted = context.audience in RESTRICTED
        return PolicyDecision(
            context=context.execution.context,
            policy_id="audience-scoped",
            action=PolicyAction.EXPOSE,
            allowed=True,
            audience=context.audience,
            denied_fields={"contributing_factors", "supporting_evidence"} if restricted else set(),
            withhold_related=False,
            reason="Outcome and reasons only." if restricted else "Full disclosure.",
        )


async def record_underwriting_decision(runtime: XAIRuntime):
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        bureau = await runtime.record_evidence(
            EvidenceInput(
                evidence_type=EvidenceType.TOOL_RESULT,
                summary="Credit bureau score 612 (subprime band).",
                content_reference="credit-bureau://reports/9931",
                confidence=0.95,
            )
        )
        rule = await runtime.record_evidence(
            EvidenceInput(
                evidence_type=EvidenceType.POLICY,
                summary="Underwriting policy requires manual review below a 650 score.",
                content_reference="policy://underwriting/manual-review",
                confidence=1.0,
            )
        )
        decision = await runtime.record_decision(
            DecisionInput(
                selected_action="MANUAL_REVIEW",
                decision_type=DecisionType.ROUTING,
                candidate_actions=["AUTO_APPROVE", "MANUAL_REVIEW", "AUTO_DECLINE"],
                evidence_ids=[bureau.id, rule.id],
                factors=[
                    DecisionFactorInput(
                        name="credit_score", value=612, weight=0.7, evidence_ids=[bureau.id]
                    ),
                    DecisionFactorInput(
                        name="review_threshold", value=650, weight=0.3, evidence_ids=[rule.id]
                    ),
                ],
            )
        )
    await runtime.finish_run(FinishRunRequest(run=run))
    return run, decision


async def main() -> None:
    use_llm = bool(os.getenv("OPENAI_API_KEY"))
    runtime = XAIRuntime(
        XAIConfig(
            llm_explanation_enabled=use_llm, operation_timeout_seconds=60, graph_id="underwriting"
        )
    )
    try:
        _run, decision = await record_underwriting_decision(runtime)
        engines: dict[str, ExplanationEngine] = {"structured": StructuredExplanationEngine()}
        policies = {"permissive": PermissivePolicy(), "audience-scoped": AudienceScopedPolicy()}

        header = f"{'audience':<10} {'policy':<16} {'engine':<10} {'factors':>7} {'evidence':>8}"
        print(f"{header}  summary")
        rows = 0
        async with AsyncExitStack() as resources:
            if use_llm:
                model = await resources.enter_async_context(chat_model())
                engines["llm"] = LLMExplanationEngine(
                    LLMExplanationEngineConfig(model=model, enabled=True, timeout=60)
                )
            for audience in Audience:
                for policy_name, policy in policies.items():
                    for engine_name, engine in engines.items():
                        runtime.register(policy)
                        runtime.register(engine)
                        started = time.perf_counter()
                        explanation = await runtime.explain_decision(
                            ExplanationRequest(decision_id=decision.id, audience=audience)
                        )
                        elapsed = time.perf_counter() - started
                        withheld = policy_name == "audience-scoped" and audience in RESTRICTED
                        assert bool(explanation.contributing_factors) is not withheld
                        assert len(explanation.supporting_evidence) == (0 if withheld else 2)
                        rows += 1
                        print(
                            f"{audience:<10} {policy_name:<16} {engine_name:<10} "
                            f"{len(explanation.contributing_factors):>7} "
                            f"{len(explanation.supporting_evidence):>8}  "
                            f"{explanation.summary}  [{elapsed:.2f}s]"
                        )
        print(f"\n{rows} combinations checked; every row matched its disclosure policy.")
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
