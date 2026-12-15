"""Execute the example scripts so the documented workflows keep working."""

from __future__ import annotations

import ast
import importlib
import os
import runpy
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from langchain_core.messages import AIMessage

from tests.fakes import ScriptedChatModel, scripted_model, tool_call

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from agxai import Run

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

pytestmark = pytest.mark.examples

OFFLINE = {
    "custom_framework.py": [
        "Route: REVIEW",
        "The routing decision selected 'REVIEW'.",
        "Agent error preserved: amount must be positive",
        "Failed run status: failed",
    ],
    "minimal_langgraph.py": ["answer: answer None -> 'Echo: Why?'"],
    "fraud_review.py": [
        "Route: HUMAN_REVIEW",
        "The routing decision selected 'HUMAN_REVIEW'.",
        "Contributing factors are withheld by policy.",
        " DERIVED_FROM transactions://txn-8841",
    ],
    "retrieval_and_tools.py": ['"retriever": "policy-index"', '"tool_call_id": "call_7Qk2"'],
    "canonical_model_gallery.py": [
        "========== Explanation (auditor) ==========",
        '"method": "hybrid"',
    ],
    "failure_modes.py": [
        "graph call returned {'value': 2}",
        "graph call raised XAIInstrumentationError",
    ],
    "human_in_the_loop.py": [
        '"status": "interrupted"',
        '"type": "resume"',
        '"restored": true',
        '"continuation_of": "',
        '"actor": "reviewer:ana"',
        '"approval"\n',
    ],
    "multi_agent_retry_correlation.py": ['"status": "timed_out"', '"status": "succeeded"'],
    "explanation_disclosure_matrix.py": ["8 combinations checked"],
}


def run_example(
    name: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> str:
    monkeypatch.syspath_prepend(str(EXAMPLES))
    runpy.run_path(str(EXAMPLES / name), run_name="__main__")
    return capsys.readouterr().out


@pytest.mark.parametrize(("name", "expected"), OFFLINE.items(), ids=list(OFFLINE))
def test_offline_examples_run(
    name: str,
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    output = run_example(name, capsys, monkeypatch)

    for text in expected:
        assert text in output


@pytest.mark.parametrize("name", OFFLINE, ids=list(OFFLINE))
def test_offline_examples_close_every_runtime_they_create(
    name: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agxai import XAIRuntime

    created: list[int] = []
    closed: list[int] = []
    init, close = XAIRuntime.__init__, XAIRuntime.close

    def tracking_init(self: XAIRuntime, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        created.append(id(self))

    async def tracking_close(self: XAIRuntime) -> None:
        closed.append(id(self))
        await close(self)

    monkeypatch.setattr(XAIRuntime, "__init__", tracking_init)
    monkeypatch.setattr(XAIRuntime, "close", tracking_close)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    run_example(name, capsys, monkeypatch)

    assert created
    assert sorted(closed) == sorted(created)


def test_every_example_closes_its_runtime_in_a_finally_block() -> None:
    """Examples that need live services cannot run offline; their cleanup is checked in source."""
    for path in sorted(EXAMPLES.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if not any(
            isinstance(node, ast.Call) and getattr(node.func, "id", None) == "XAIRuntime"
            for node in ast.walk(tree)
        ):
            continue
        closes_in_finally = any(
            isinstance(node, ast.Try)
            and any(
                isinstance(call, ast.Await)
                and isinstance(call.value, ast.Call)
                and isinstance(call.value.func, ast.Attribute)
                and call.value.func.attr == "close"
                and getattr(call.value.func.value, "id", None) == "runtime"
                for statement in node.finalbody
                for call in ast.walk(statement)
            )
            for node in ast.walk(tree)
        )
        assert closes_in_finally, f"{path.name} does not await runtime.close() in a finally block"


def test_every_example_is_covered() -> None:
    scripts = {path.name for path in EXAMPLES.glob("*.py") if not path.name.startswith("_")}

    assert scripts == set(OFFLINE) | set(LIVE) | {
        "mcp_playwright_tool_agent.py",
        "postgres_store.py",
    }
    assert set(SCRIPTED) == set(LIVE)


LIVE = {
    "create_agent_decision_explanation.py": ["The escalation decision selected"],
    "create_agent_inside_node.py": ['"intake"', '"check_fraud_risk"'],
    "deepagents_agent.py": ['"word_count: succeeded"'],
}

FRAUD_CHECK = [
    tool_call("check_fraud_risk", {"transaction_id": "txn-8841", "amount": 9200}, "call_f1"),
    AIMessage(content="Transaction txn-8841 is high risk (0.91)."),
]
# The replies a real model would give, so the model-backed examples run offline.
SCRIPTED: dict[str, tuple[list[AIMessage], list[str]]] = {
    "create_agent_decision_explanation.py": (
        FRAUD_CHECK,
        [
            "Agent: Transaction txn-8841 is high risk (0.91).",
            '"tool_call_id": "call_f1"',
            "The escalation decision selected 'ESCALATE_FOR_REVIEW'.",
        ],
    ),
    "create_agent_inside_node.py": (
        FRAUD_CHECK,
        [
            '"intake"',
            '"check_fraud_risk"',
            '"ESCALATE_FOR_REVIEW"',
            "Answer: Transaction txn-8841 is high risk (0.91).",
        ],
    ),
    "deepagents_agent.py": (
        [
            tool_call("word_count", {"text": "explainability makes agents accountable."}, "c1"),
            AIMessage(content="The text has 4 words."),
        ],
        ['"word_count: succeeded"', '"status": "completed"', "Agent: The text has 4 words."],
    ),
}


@pytest.mark.parametrize("name", SCRIPTED, ids=list(SCRIPTED))
def test_llm_examples_run_with_a_scripted_model(
    name: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    if name == "deepagents_agent.py":
        pytest.importorskip("deepagents")
    replies, expected = SCRIPTED[name]
    monkeypatch.syspath_prepend(str(EXAMPLES))
    shared = importlib.import_module("_shared")

    @asynccontextmanager
    async def chat_model() -> AsyncGenerator[ScriptedChatModel, None]:
        yield scripted_model(*replies)

    monkeypatch.setattr(shared, "chat_model", chat_model)

    output = run_example(name, capsys, monkeypatch)

    for text in expected:
        assert text in output


@pytest.mark.live
@pytest.mark.parametrize(("name", "expected"), LIVE.items(), ids=list(LIVE))
def test_llm_examples_run(name: str, expected: list[str]) -> None:
    api_key = os.getenv("XAI_TEST_LLM_API_KEY")
    if not api_key:
        pytest.skip("XAI_TEST_LLM_API_KEY is not configured")
    pytest.importorskip("langchain_openai")
    if name == "deepagents_agent.py":
        pytest.importorskip("deepagents")
    environment = {**os.environ, "OPENAI_API_KEY": api_key, "PYTHONIOENCODING": "utf-8"}
    for source, target in (
        ("XAI_TEST_LLM_BASE_URL", "OPENAI_BASE_URL"),
        ("XAI_TEST_LLM_MODEL", "OPENAI_MODEL"),
    ):
        if value := os.getenv(source):
            environment[target] = value

    # Each example runs in its own process, as users run them: LLM SDKs cache HTTP
    # clients per process, which must not outlive one example's event loop.
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and example path
        [sys.executable, str(EXAMPLES / name)],
        cwd=EXAMPLES,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    for text in expected:
        assert text in completed.stdout


class FakeMCPClient:
    """Stands in for ``MultiServerMCPClient``: records the launch and the session lifetime."""

    instances: ClassVar[list[FakeMCPClient]] = []

    def __init__(self, connections: dict[str, dict[str, Any]]) -> None:
        self.connections = connections
        self.opened: list[str] = []
        self.closed: list[str] = []
        FakeMCPClient.instances.append(self)

    @asynccontextmanager
    async def session(self, name: str) -> AsyncGenerator[str, None]:
        self.opened.append(name)
        try:
            yield name
        finally:
            self.closed.append(name)


class RecordingRuntime:
    """Wraps ``XAIRuntime.collect_runs`` so a test can read the runs an example collected."""

    collected: ClassVar[list[list[Run]]] = []


def run_mcp_example(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    navigate: Any,
) -> tuple[str, FakeMCPClient, list[dict[str, Any]]]:
    pytest.importorskip("langchain_mcp_adapters")
    import langchain_mcp_adapters.client
    import langchain_mcp_adapters.tools
    from langchain_core.tools import StructuredTool

    import agxai

    calls: list[dict[str, Any]] = []

    def browser_navigate(url: str) -> str:
        """Open a URL."""
        calls.append({"url": url})
        return navigate(url)

    def browser_close() -> str:
        """Close the page."""
        return "closed"

    async def load_mcp_tools(session: str) -> list[StructuredTool]:
        assert session == "playwright"
        return [
            StructuredTool.from_function(browser_navigate),
            StructuredTool.from_function(browser_close),
        ]

    collected = RecordingRuntime.collected = []
    original = agxai.XAIRuntime.collect_runs

    @contextmanager
    def collect_runs(self: agxai.XAIRuntime) -> Generator[list[Run], None, None]:
        with original(self) as runs:
            collected.append(runs)
            yield runs

    FakeMCPClient.instances = []
    monkeypatch.setattr(langchain_mcp_adapters.client, "MultiServerMCPClient", FakeMCPClient)
    monkeypatch.setattr(langchain_mcp_adapters.tools, "load_mcp_tools", load_mcp_tools)
    monkeypatch.setattr(agxai.XAIRuntime, "collect_runs", collect_runs)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.delenv("PLAYWRIGHT_MCP_BROWSER", raising=False)
    monkeypatch.syspath_prepend(str(EXAMPLES))
    shared = importlib.import_module("_shared")

    @asynccontextmanager
    async def chat_model() -> AsyncGenerator[ScriptedChatModel, None]:
        yield scripted_model(
            tool_call("browser_navigate", {"url": "https://example.com"}, "call_nav"),
            AIMessage(content="Example Domain"),
        )

    monkeypatch.setattr(shared, "chat_model", chat_model)
    try:
        output = run_example("mcp_playwright_tool_agent.py", capsys, monkeypatch)
    finally:
        (client,) = FakeMCPClient.instances
    return output, client, calls


def test_the_mcp_example_launches_the_pinned_server_and_captures_its_tool_calls(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    output, client, calls = run_mcp_example(
        capsys, monkeypatch, navigate=lambda url: f"Page title: Example Domain ({url})"
    )

    assert client.connections == {
        "playwright": {
            "command": "/usr/bin/npx",
            "args": ["-y", "@playwright/mcp@0.0.87", "--headless", "--isolated"],
            "transport": "stdio",
        }
    }
    assert "@latest" not in (EXAMPLES / "mcp_playwright_tool_agent.py").read_text("utf-8")
    assert calls == [{"url": "https://example.com"}]
    assert "Loaded 2 MCP tools, e.g. ['browser_navigate', 'browser_close']" in output
    assert "Agent: Example Domain" in output
    ((run,),) = RecordingRuntime.collected
    (tool,) = run.execution.tools
    assert (tool.tool_name, tool.status.value, tool.tool_call_id) == (
        "browser_navigate",
        "succeeded",
        "call_nav",
    )
    assert run.execution.status.value == "completed"
    # The tool record keeps no arguments or results; the default DELTA state capture
    # records the agent's messages, which do contain them (documented in mcp-tools.md).
    assert (tool.input_reference, tool.output_reference) == (None, None)
    assert "example.com" not in tool.model_dump_json()
    assert "example.com" in run.execution.model_dump_json(include={"state_transitions"})
    assert client.opened == client.closed == ["playwright"]


def test_the_mcp_example_propagates_a_tool_failure_and_still_closes_the_server(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(url: str) -> str:
        raise RuntimeError("browser crashed")

    with pytest.raises(RuntimeError, match="browser crashed"):
        run_mcp_example(capsys, monkeypatch, navigate=crash)

    (client,) = FakeMCPClient.instances
    assert client.opened == client.closed == ["playwright"]
    ((run,),) = RecordingRuntime.collected
    assert run.execution.status.value == "failed"
    assert [(tool.tool_name, tool.status.value) for tool in run.execution.tools] == [
        ("browser_navigate", "failed")
    ]
