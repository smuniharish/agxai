"""Print a real JSON example of every canonical model, all from one recorded run.

The concept pages of the documentation quote this script's output: an `Execution`,
`Evidence`, a `Decision`, a provenance lineage, an `AttributionResult`, a
`PolicyDecision`, and an `Explanation`. Everything is produced through the public
recording API rather than built by hand.

Run with:

    uv run python examples/canonical_model_gallery.py
"""

import asyncio

from agxai import (
    Audience,
    DecisionFactorInput,
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    ExplanationContext,
    ExplanationRequest,
    FinishRunRequest,
    LineageQuery,
    PolicyProvider,
    ProvenanceInput,
    ProvenanceStore,
    StartRunRequest,
    StateDeltaInput,
    ToolExecutionInput,
    ToolStatus,
    XAIConfig,
    XAIRuntime,
)

CONTEXT_FIELDS = {"context"}


def banner(title: str) -> None:
    print(f"\n========== {title} ==========")


async def main() -> None:
    runtime = XAIRuntime(
        XAIConfig(application_id="payments", tenant_id="acme-bank", graph_id="fraud-review")
    )
    try:
        run = await runtime.start_run(
            StartRunRequest(
                context=runtime.context_from_config({"metadata": {"trace_id": "trace-8841"}})
            )
        )

        with runtime.activate_run(run):
            await runtime.record_state_delta(
                StateDeltaInput(
                    node_id="score_transaction",
                    before={"risk_score": 0.0},
                    after={"risk_score": 0.91},
                )
            )
            await runtime.record_tool(
                ToolExecutionInput(
                    tool_name="fraud_detector",
                    status=ToolStatus.SUCCEEDED,
                    latency_ms=42.5,
                    output_reference="fraud-detector://scores/txn-8841",
                )
            )
            score = await runtime.record_evidence(
                EvidenceInput(
                    evidence_type=EvidenceType.TOOL_RESULT,
                    summary="Fraud detector scored the transaction 0.91 (high risk).",
                    content_reference="fraud-detector://scores/txn-8841",
                    confidence=0.97,
                    quality=0.9,
                )
            )
            threshold = await runtime.record_evidence(
                EvidenceInput(
                    evidence_type=EvidenceType.POLICY,
                    summary="Bank policy requires human review above a 0.80 risk score.",
                    content_reference="policy://fraud/review-threshold",
                    confidence=1.0,
                )
            )
            decision = await runtime.record_decision(
                DecisionInput(
                    selected_action="HUMAN_REVIEW",
                    decision_type=DecisionType.ROUTING,
                    candidate_actions=["AUTO_APPROVE", "HUMAN_REVIEW", "AUTO_DECLINE"],
                    evidence_ids=[score.id, threshold.id],
                    factors=[
                        DecisionFactorInput(
                            name="fraud_risk_score", value=0.91, weight=0.8, evidence_ids=[score.id]
                        ),
                        DecisionFactorInput(
                            name="review_threshold",
                            value=0.8,
                            weight=0.2,
                            evidence_ids=[threshold.id],
                        ),
                    ],
                    confidence=0.91,
                )
            )
            await runtime.record_provenance(
                ProvenanceInput(
                    source_id="bank-api://accounts/4471/transactions/8841",
                    target_id="transaction://8841",
                    relation="PRODUCED_BY",
                )
            )
            await runtime.record_provenance(
                ProvenanceInput(
                    source_id="transaction://8841", target_id=score.id, relation="DERIVED_FROM"
                )
            )
            await runtime.record_provenance(
                ProvenanceInput(source_id=score.id, target_id=decision.id, relation="SUPPORTED_BY")
            )
        await runtime.finish_run(FinishRunRequest(run=run))

        banner("Execution")
        print(run.execution.model_dump_json(indent=2))

        banner("Evidence")
        print(score.model_dump_json(indent=2, exclude=CONTEXT_FIELDS))

        banner("Decision")
        print(decision.model_dump_json(indent=2, exclude=CONTEXT_FIELDS))

        banner("Provenance lineage of the decision")
        store = runtime.registry.require(ProvenanceStore)
        for link in await store.lineage(
            LineageQuery(entity_id=str(decision.id), context=run.execution.context)
        ):
            print(link.model_dump_json(indent=2, include={"source_id", "target_id", "relation"}))

        context = ExplanationContext(
            execution=run.execution,
            decision=decision,
            evidence=[score, threshold],
            audience=Audience.AUDITOR,
        )
        banner("Attribution")
        attribution = await runtime.attribute(context)
        print(attribution.model_dump_json(indent=2, exclude=CONTEXT_FIELDS))

        banner("Policy decision (end user, exposure)")
        policy = runtime.registry.require(PolicyProvider)
        end_user = context.model_copy(update={"audience": Audience.END_USER})
        exposure = await policy.evaluate(end_user)
        print(exposure.model_dump_json(indent=2, exclude=CONTEXT_FIELDS))

        banner("Explanation (auditor)")
        explanation = await runtime.explain_decision(
            ExplanationRequest(decision_id=decision.id, audience=Audience.AUDITOR)
        )
        print(explanation.model_dump_json(indent=2, exclude=CONTEXT_FIELDS))
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
