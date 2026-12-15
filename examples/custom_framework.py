"""Extend agxai for your own framework without installing LangGraph."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from agxai import (
    Audience,
    DecisionInput,
    DecisionType,
    EvidenceInput,
    ExplanationRequest,
    FrameworkInstrumentor,
    StartRunRequest,
    XAIConfig,
    XAIRuntime,
)

type Agent = Callable[[float], Awaitable[str]]


class AgentInstrumentor(FrameworkInstrumentor[Agent, Agent]):
    """Wrap an async agent callable; adapt this boundary to your framework."""

    def instrument(self, target: Agent) -> Agent:
        async def call(amount: float) -> str:
            async with self.capture(StartRunRequest()):
                return await target(amount)

        return call


async def main() -> None:
    runtime = XAIRuntime(XAIConfig(application_id="payments", graph_id="custom-agent"))
    try:

        async def review(amount: float) -> str:
            if amount <= 0:
                raise ValueError("amount must be positive")
            evidence = await runtime.record_evidence(
                EvidenceInput(evidence_type="rule", summary=f"Transaction amount: {amount}.")
            )
            route = "REVIEW" if amount > 5000 else "APPROVE"
            await runtime.record_decision(
                DecisionInput(
                    selected_action=route,
                    decision_type=DecisionType.ROUTING,
                    candidate_actions=["APPROVE", "REVIEW"],
                    evidence_ids=[evidence.id],
                )
            )
            return route

        agent = AgentInstrumentor(runtime).instrument(review)
        with runtime.collect_runs() as runs:
            print(f"Route: {await agent(9200)}")
        (run,) = runs
        explanation = await runtime.explain_decision(
            ExplanationRequest(decision_id=run.decisions[0].id, audience=Audience.AUDITOR)
        )
        print(explanation.summary)

        # The agent's own exception reaches the caller unchanged; the run records the failure.
        with runtime.collect_runs() as runs:
            try:
                await agent(-1)
            except ValueError as error:
                print(f"Agent error preserved: {error}")
        print(f"Failed run status: {runs[0].execution.status.value}")
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
