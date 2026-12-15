"""The smallest instrumented graph: wrap it, run it, and inspect what was captured.

Run with:

    uv run python examples/minimal_langgraph.py
"""

import asyncio
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from agxai import XAIConfig, XAIRuntime


class State(TypedDict, total=False):
    question: str
    answer: str


def answer(state: State) -> State:
    return {"answer": f"Echo: {state['question']}"}


async def main() -> None:
    builder = StateGraph(State)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)

    runtime = XAIRuntime(XAIConfig(graph_id="minimal"))
    try:
        graph = runtime.instrument(builder.compile())

        with runtime.collect_runs() as runs:
            result = await graph.ainvoke({"question": "Why?"})

        execution = runs[0].execution
        print(result)
        print(f"status={execution.status} nodes={[node.node_id for node in execution.nodes]}")
        for transition in execution.state_transitions:
            for change in transition.changes:
                print(f"{transition.node_id}: {change.path} {change.before!r} -> {change.after!r}")
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
