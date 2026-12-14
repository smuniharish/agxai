"""Check that agxai is installed and works in this Python environment.

Runs offline and changes nothing. Prints one PASS, FAIL, or INFO line per check:

    python scripts/verify_setup.py              # core; LangGraph too when installed
    python scripts/verify_setup.py --langgraph  # require the LangGraph extra
    python scripts/verify_setup.py --json       # one JSON object on stdout

Exit codes: 0 every check passed, 1 a check failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import re
import sys
from importlib import metadata
from typing import TYPE_CHECKING, TypedDict

from agxai import FinishRunRequest, StartRunRequest, XAIConfig

if TYPE_CHECKING:
    from agxai import (
        ExplanationContext,
        PolicyDecision,
        PolicyProvider,
        Run,
        XAIRuntime,
    )

REQUIRED = {
    "pydantic": ((2, 14, 4), (3,)),
}
LANGGRAPH = {
    "langgraph": ((1, 3, 3), (2,)),
    "langchain-core": ((1, 9, 4), (2,)),
}
OPTIONAL = ("langfuse", "opentelemetry-sdk", "langchain-openai")
SCORE = 0.9173

failures: list[str] = []
results: list[dict[str, str]] = []
as_json = False


def emit(status: str, message: str) -> None:
    results.append({"status": status, "message": message})
    if not as_json:
        print(f"{status}  {message}")


def report(passed: bool, message: str) -> bool:
    emit("PASS" if passed else "FAIL", message)
    if not passed:
        failures.append(message)
    return passed


def installed(distribution: str) -> str | None:
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


def release(version: str) -> tuple[int, ...]:
    """The numeric release of a version string: "1.2.12rc1" -> (1, 2, 12)."""
    numbers = []
    for part in version.split(".")[:3]:
        digits = re.match(r"\d+", part)
        numbers.append(int(digits.group()) if digits else 0)
    return tuple(numbers)


def dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def check_environment(*, langgraph: bool) -> bool:
    report(
        sys.version_info >= (3, 12),
        f"Python {platform.python_version()} (3.12 or newer required)",
    )
    version = installed("agxai")
    if version is None:
        return report(False, "agxai is not installed: pip install agxai")
    report(release(version)[:1] == (2,), f"agxai {version} (2.x expected by this skill)")
    required = REQUIRED | LANGGRAPH if langgraph else REQUIRED
    for distribution, (lowest, below) in required.items():
        found = installed(distribution)
        compatible = found is not None and lowest <= release(found) < below
        report(
            compatible,
            f"{distribution} {found or 'is not installed'} "
            f"(>={dotted(lowest)},<{dotted(below)} required)"
            + (
                '; install "agxai[langgraph]"'
                if distribution in LANGGRAPH and not compatible
                else ""
            ),
        )
    extras = {name: installed(name) for name in OPTIONAL}
    present = [f"{name} {version}" for name, version in extras.items() if version]
    absent = [name for name, version in extras.items() if not version]
    emit(
        "INFO",
        f"optional integrations: {', '.join(present) or 'none'}"
        + (f" (not installed: {', '.join(absent)})" if absent else ""),
    )
    return not failures


class Review(TypedDict, total=False):
    amount: float
    score: float
    route: str


async def check_core() -> None:
    from agxai import (
        DecisionInput,
        EvidenceInput,
        ExecutionStatus,
        ExplanationRequest,
        XAIRuntime,
    )

    runtime = XAIRuntime(XAIConfig(application_id="verify-setup", graph_id="core"))
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(
            EvidenceInput(evidence_type="rule", summary="Amount exceeds the review threshold.")
        )
        decision = await runtime.record_decision(
            DecisionInput(selected_action="REVIEW", evidence_ids=[evidence.id])
        )
    await runtime.finish_run(FinishRunRequest(run=run))
    explanation = await runtime.explain_decision(ExplanationRequest(decision_id=decision.id))
    report(
        run.execution.status is ExecutionStatus.COMPLETED
        and bool(explanation.supporting_evidence)
        and not runtime.errors,
        "framework-neutral recording and explanation work",
    )
    await runtime.close()


def end_user_policy() -> PolicyProvider:
    from agxai import Audience, PolicyAction, PolicyDecision, PolicyProvider

    class EndUserPolicy(PolicyProvider):
        """End users see the outcome and reasons only."""

        async def evaluate(self, context: ExplanationContext) -> PolicyDecision:
            end_user = context.audience == Audience.END_USER
            return PolicyDecision(
                context=context.execution.context,
                policy_id="verify-setup",
                action=PolicyAction.EXPOSE,
                allowed=True,
                audience=context.audience,
                denied_fields={"contributing_factors", "supporting_evidence"}
                if end_user
                else set(),
                withhold_related=False,
            )

    return EndUserPolicy()


def review_graph(runtime: XAIRuntime):
    from langgraph.graph import END, START, StateGraph

    from agxai import (
        DecisionFactorInput,
        DecisionInput,
        DecisionType,
        EvidenceInput,
        EvidenceType,
    )

    async def score(state: Review) -> Review:
        await runtime.record_evidence(
            EvidenceInput(
                evidence_type=EvidenceType.TOOL_RESULT,
                summary=f"Risk model scored {SCORE}.",
                confidence=0.95,
            )
        )
        return {"score": SCORE}

    async def route(state: Review) -> Review:
        run = runtime.current_run
        assert run is not None
        evidence_ids = [item.id for item in run.evidence]
        await runtime.record_decision(
            DecisionInput(
                selected_action="REVIEW",
                decision_type=DecisionType.ROUTING,
                candidate_actions=["APPROVE", "REVIEW"],
                evidence_ids=evidence_ids,
                factors=[
                    DecisionFactorInput(
                        name="score", value=state["score"], evidence_ids=evidence_ids
                    )
                ],
            )
        )
        return {"route": "REVIEW"}

    builder = StateGraph(Review)
    builder.add_node("score", score)
    builder.add_node("route", route)
    builder.add_edge(START, "score")
    builder.add_edge("score", "route")
    builder.add_edge("route", END)
    return builder.compile()


async def check_recording() -> None:
    from agxai import Audience, ExplanationRequest, XAIRuntime

    runtime = XAIRuntime(
        XAIConfig(application_id="verify-setup", tenant_id="local", graph_id="review")
    )
    graph = runtime.instrument(review_graph(runtime))
    with runtime.collect_runs() as runs:
        result = await graph.ainvoke({"amount": 9200.0})
    run: Run = runs[0]
    nodes = [node.node_id for node in run.execution.nodes]
    report(
        result.get("route") == "REVIEW"
        and nodes == ["score", "route"]
        and len(run.evidence) == len(run.decisions) == 1,
        f"instrumented graph recorded nodes {nodes}, "
        f"{len(run.execution.state_transitions)} state changes, "
        f"{len(run.evidence)} evidence, {len(run.decisions)} decision",
    )

    auditor = await runtime.explain_decision(
        ExplanationRequest(decision_id=run.decisions[0].id, audience=Audience.AUDITOR)
    )
    report(
        bool(auditor.contributing_factors and auditor.supporting_evidence),
        f"auditor explanation: {auditor.summary}",
    )

    runtime.register(end_user_policy())
    customer = await runtime.explain_decision(
        ExplanationRequest(decision_id=run.decisions[0].id, audience=Audience.END_USER)
    )
    report(
        not customer.contributing_factors
        and not customer.supporting_evidence
        and str(SCORE) not in customer.model_dump_json(exclude={"timestamp"})
        and len(customer.disclosure) == 2,
        "end-user explanation withholds the score and announces it",
    )
    report(not runtime.errors, f"no instrumentation errors ({len(runtime.errors)} recorded)")
    await runtime.close()


async def check_human_in_the_loop() -> None:
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    from agxai import ExecutionStatus, XAIRuntime

    def approve(state: Review) -> Review:
        answer = interrupt({"question": "Approve?"})
        return {"route": "APPROVED" if answer else "REJECTED"}

    builder = StateGraph(Review)
    builder.add_node("approve", approve)
    builder.add_edge(START, "approve")
    builder.add_edge("approve", END)
    runtime = XAIRuntime(
        XAIConfig(application_id="verify-setup", tenant_id="local", graph_id="approval")
    )
    graph = runtime.instrument(builder.compile(checkpointer=InMemorySaver()))
    thread = {"configurable": {"thread_id": "verify-setup"}}
    with runtime.collect_runs() as runs:
        await graph.ainvoke({"amount": 1.0}, thread)
        await graph.ainvoke(Command(resume=True), thread)
    paused, resumed = runs
    report(
        paused.execution.status is ExecutionStatus.INTERRUPTED
        and resumed.execution.status is ExecutionStatus.COMPLETED
        and resumed.execution.continuation_of == paused.run_id
        and any(item.restored for item in resumed.execution.checkpoints),
        "interrupt and resume recorded and linked through the checkpoint",
    )
    await runtime.close()


def main() -> int:
    global as_json
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--langgraph", action="store_true", help="Require the LangGraph extra.")
    parser.add_argument("--json", action="store_true", help="Print one JSON object to stdout.")
    arguments = parser.parse_args()
    as_json = arguments.json
    langgraph = arguments.langgraph or installed("langgraph") is not None
    if not langgraph:
        emit("INFO", 'LangGraph checks skipped; install "agxai[langgraph]" to enable them.')
    if check_environment(langgraph=langgraph):
        checks = [check_core]
        if langgraph:
            checks.extend((check_recording, check_human_in_the_loop))
        for check in checks:
            try:
                asyncio.run(check())
            except Exception as error:  # report every failing check, then the summary
                report(False, f"{check.__name__}: {type(error).__name__}: {error}")
    summary = "All checks passed." if not failures else f"{len(failures)} check(s) failed."
    if as_json:
        print(json.dumps({"ok": not failures, "summary": summary, "checks": results}, indent=2))
    else:
        print(summary)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
