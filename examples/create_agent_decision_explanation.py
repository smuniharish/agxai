"""Record and explain a decision from inside ``create_agent`` middleware.

``langchain.agents.create_agent`` compiles to an ordinary LangGraph graph, so
``XAIRuntime.instrument`` needs no special handling and every tool call is captured
automatically. ``AgentMiddleware.aafter_model`` runs after each model turn; once the
model answers without requesting another tool, the middleware records the tool
results the agent relied on as evidence and decides whether to escalate the case.

Requires ``OPENAI_API_KEY`` (optionally ``OPENAI_BASE_URL`` and ``OPENAI_MODEL``).

Run with:

    uv run --extra llm-openai python examples/create_agent_decision_explanation.py
"""

import asyncio
from typing import Any

from _shared import chat_model, show
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from agxai import (
    Audience,
    DecisionFactorInput,
    DecisionInput,
    DecisionType,
    EvidenceInput,
    EvidenceType,
    ExplanationRequest,
    XAIConfig,
    XAIRuntime,
)


@tool
def check_fraud_risk(transaction_id: str, amount: float) -> str:
    """Look up the fraud risk score for a transaction."""
    return "0.91" if amount > 5000 else "0.12"


class DecisionRecorder(AgentMiddleware):
    """When the agent finishes, record its tool results as evidence and decide on escalation."""

    def __init__(self, runtime: XAIRuntime, threshold: float = 0.8) -> None:
        super().__init__()
        self.runtime = runtime
        self.threshold = threshold

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # `runtime` is the agent's LangGraph runtime (injected by name); agxai's is self.runtime.
        messages = state["messages"]
        if getattr(messages[-1], "tool_calls", None):
            return None
        results = [message for message in messages if isinstance(message, ToolMessage)]
        evidence = [
            await self.runtime.record_evidence(
                EvidenceInput(
                    evidence_type=EvidenceType.TOOL_RESULT,
                    summary=f"{message.name} returned {message.text}.",
                    content_reference=f"tool-call://{message.tool_call_id}",
                    confidence=1.0,
                )
            )
            for message in results
        ]
        score = max((float(message.text) for message in results), default=0.0)
        await self.runtime.record_decision(
            DecisionInput(
                selected_action="ESCALATE_FOR_REVIEW" if score >= self.threshold else "NO_ACTION",
                decision_type=DecisionType.ESCALATION,
                candidate_actions=["ESCALATE_FOR_REVIEW", "NO_ACTION"],
                evidence_ids=[item.id for item in evidence],
                factors=[
                    DecisionFactorInput(
                        name="fraud_risk_score",
                        value=score,
                        evidence_ids=[item.id for item in evidence],
                    ),
                    DecisionFactorInput(name="escalation_threshold", value=self.threshold),
                ],
            )
        )
        return None


async def main() -> None:
    runtime = XAIRuntime(XAIConfig(graph_id="fraud-assistant"))
    try:
        async with chat_model() as model:
            agent = create_agent(
                model,
                tools=[check_fraud_risk],
                system_prompt=(
                    "You are a fraud review assistant. Use the tool, then answer briefly."
                ),
                middleware=[DecisionRecorder(runtime)],
            )
            with runtime.collect_runs() as runs:
                result = await runtime.instrument(agent).ainvoke(
                    {
                        "messages": [
                            {
                                "role": "user",
                                "content": "Transaction txn-8841 is $9200. Is it risky?",
                            }
                        ]
                    }
                )
        (run,) = runs

        print(f"Agent: {result['messages'][-1].content}")
        show(
            "Captured tool calls",
            [
                {"tool": item.tool_name, "tool_call_id": item.tool_call_id, "status": item.status}
                for item in run.execution.tools
            ],
        )
        explanation = await runtime.explain_decision(
            ExplanationRequest(decision_id=run.decisions[-1].id, audience=Audience.END_USER)
        )
        show("Explanation", explanation.model_dump(mode="json", include={"summary", "reasons"}))
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
