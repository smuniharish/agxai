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

## Where tool payloads can still appear

The `ToolExecution` record keeps no arguments or results, because they often
contain page content or personal data. That is a property of the tool record
only. An agent built with `create_agent` keeps each tool call's arguments (in
the assistant message) and its result (in the tool message) in its `messages`
state, and the default `CaptureMode.DELTA` records every changed state key. With
the default settings, the page text a tool returned is therefore stored in the
run's `StateTransition` records.

Payloads can enter the record in three ways:

| Path | Holds tool arguments or results? |
| --- | --- |
| `ToolExecution` | No: name, `tool_call_id`, status, and latency only |
| `StateTransition` (state capture) | Yes, when a captured state key holds them, as `messages` does by default |
| Evidence, metadata, and other values you record | Whatever your code passes in |

Choose a capture mode that leaves `messages` out:

```python
def tool_calls(request: StateCaptureRequest):
    # Keep the names of the tools the agent called, not their arguments or results.
    return {
        "tool_calls": [
            call["name"]
            for message in request.after.get("messages", ())
            for call in message.get("tool_calls", ())
        ]
    }


runtime = XAIRuntime(
    XAIConfig(
        graph_id="mcp-browser-agent",
        capture_state=CaptureMode.CUSTOM,
        custom_state_capture=tool_calls,
    )
)
```

The selector receives the state as sanitized JSON mappings, so each message is a
mapping and arrays are tuples. For a navigation, the recorded change is
`("tool_calls", None, ["browser_navigate"])`: the URL in the arguments and the
page content in the result are not stored.

| Mode | Keeps | Loses |
| --- | --- | --- |
| `CUSTOM` | What your selector derives, such as tool names or message counts | Everything else in the state |
| `SELECTIVE` with `capture_fields` that omit `messages` | The changed keys you list | The conversation, including the model's answers |
| `NONE` | Nothing from state | All state history; nodes, tools, and decisions are still recorded |

Excluding `messages` removes only that copy. The same content can still reach
the record through another state key your graph writes it to, through evidence
summaries or metadata your code records, or through your tracing backend and
model provider, which agxai does not control. Credential-named keys are always
redacted, but page text and personal data have no reliable key name to match.
See [State capture](../../getting-started/configuration.md#state-capture).

## Tool results as evidence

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
