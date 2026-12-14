# Capture MCP tool calls

Tools served by a [Model Context Protocol](https://modelcontextprotocol.io)
server become ordinary LangChain tools through
[`langchain-mcp-adapters`](https://github.com/langchain-ai/langchain-mcp-adapters).
An instrumented graph therefore records every MCP tool call like any other tool,
with no MCP-specific code.

## Load the tools and instrument the agent

```python
from langchain.agents import create_agent
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

client = MultiServerMCPClient(
    {
        "playwright": {
            "command": "npx",
            "args": ["-y", "@playwright/mcp@0.0.87", "--headless", "--isolated"],
            "transport": "stdio",
        }
    }
)
runtime = XAIRuntime(XAIConfig(graph_id="mcp-browser-agent"))

async with client.session("playwright") as session:
    tools = await load_mcp_tools(session)
    agent = runtime.instrument(create_agent(model, tools))
    with runtime.collect_runs() as runs:
        result = await agent.ainvoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Open https://example.com and report the page title.",
                    }
                ]
            }
        )
```

Pin the server version: `@latest` lets a new release change your tools without
a change in your code. `client.session(...)` starts one server process for the
block and stops it, with its browser, when the block exits, also on error.
Without a session, `client.get_tools()` returns tools that each start a new
server per call, so browser state does not carry from one call to the next.

## What is recorded

Real output of the [MCP example](../../examples/mcp-tools.md), run against the
Playwright MCP server with a live model:

```text
Loaded 25 MCP tools, e.g. ['browser_close', 'browser_resize', 'browser_console_messages', 'browser_handle_dialog']
Agent: Example Domain
```

```json
[
  {
    "tool": "browser_navigate",
    "status": "succeeded",
    "tool_call_id": "call_civ6Cs9tAhbLtotMzjcJGLfw",
    "latency_ms": 9535.6
  }
]
```

Each call records the MCP tool name, the outcome, the latency, and the model's
`tool_call_id`, so it can be matched to the assistant message that requested
it. A server error records the call as `failed`, and a timeout records it as
`timed_out`.

## Tool results as evidence

The tool record itself keeps no arguments or results, because they often
contain page content or personal data. The agent's `messages` state does
contain them, and the default `CaptureMode.DELTA` records each state change.
To keep page content out of the record entirely, set `capture_state` to
`CaptureMode.SELECTIVE` with keys that exclude `messages`, or to
`CaptureMode.NONE`; see [State capture](../../getting-started/configuration.md#state-capture).
When a result supports a decision, record what it showed as
[evidence](../concepts/evidence.md), and point back to the call:

```python
await runtime.record_evidence(
    EvidenceInput(
        evidence_type=EvidenceType.TOOL_RESULT,
        summary="The page title was 'Example Domain'.",
        content_reference=f"tool-call://{tool_call_id}",
    )
)
```

The [create_agent example](../../examples/create-agent.md) shows this pattern in
middleware that runs after the model's final answer.
