# MCP tools

An agent uses browser tools served by the
[Playwright MCP server](https://github.com/microsoft/playwright-mcp) over stdio.
The tools are loaded with `langchain-mcp-adapters`, so they are ordinary
LangChain tools, and every call is captured. Source:
[`examples/mcp_playwright_tool_agent.py`](https://github.com/smuniharish/agxai/blob/master/examples/mcp_playwright_tool_agent.py).

This is an external integration example: it needs Node.js, a browser, network
access, and a model API key, so CI runs it only against a mocked MCP boundary
(see [Testing](#testing)).

| Requirement | Value |
| --- | --- |
| MCP server | `@playwright/mcp@0.0.87`, pinned in `PLAYWRIGHT_MCP`; `npx -y` downloads it on first use |
| Node.js | 20 or newer, with `npx` on `PATH` |
| Browser | Chrome by default; `PLAYWRIGHT_MCP_BROWSER=msedge` (or another supported browser) selects another |
| Model | `OPENAI_API_KEY`, optionally `OPENAI_BASE_URL` and `OPENAI_MODEL` |
| Python | the `examples` dependency group and the `llm-openai` extra |

```bash
export OPENAI_API_KEY=...
uv run --group examples --extra llm-openai python examples/mcp_playwright_tool_agent.py
```

The example starts the server with `npx -y @playwright/mcp@0.0.87 --headless
--isolated` over stdio, inside one `client.session(...)` block. `--isolated`
keeps the browser profile in memory. When the block exits, normally or on
error, the session ends, which stops the server process and its browser.

## The agent

```python
client = MultiServerMCPClient(
    {"playwright": {"command": npx, "args": arguments, "transport": "stdio"}}
)
runtime = XAIRuntime(XAIConfig(graph_id="mcp-browser-agent"))
async with client.session("playwright") as session, chat_model() as model:
    tools = await load_mcp_tools(session)
    agent = create_agent(model, tools)
    with runtime.collect_runs() as runs:
        result = await runtime.instrument(agent).ainvoke(
            {"messages": [{"role": "user", "content": task}]}
        )
```

## Output

Real output from a live OpenAI-compatible chat model and the Playwright MCP
server:

```text
Loaded 25 MCP tools, e.g. ['browser_close', 'browser_resize', 'browser_console_messages', 'browser_handle_dialog']
Agent: Example Domain

--- Captured MCP tool calls ---
[
  {
    "tool": "browser_navigate",
    "status": "succeeded",
    "tool_call_id": "call_civ6Cs9tAhbLtotMzjcJGLfw",
    "latency_ms": 9535.6
  }
]
```

## What to notice

- **MCP needs no special support.** The tool call is recorded with its MCP tool
  name, outcome, latency, and the model's `tool_call_id`.
- **The tool record holds no page content.** Its arguments and results are not
  kept on the tool record. The agent's `messages` state does contain them, and
  the default state capture records it; change `capture_state` to keep it out.
  Record what a result showed as evidence when a decision relies on it; see
  [Capture MCP tool calls](../guide/how-to/mcp-tools.md).

## Testing

`tests/examples/test_examples.py` runs the example in CI with the MCP client,
tool loading, and model replaced by fakes. It checks the pinned launch command,
tool loading, the tool call and its input, the captured tool record, that a
tool failure propagates out of the example and is recorded as failed, and that
the session is closed in both cases. It does not start Node.js, a browser, or a
model.

To validate against the real server, run the command above. To check only that
the pinned server package installs and runs, without a model or browser:

```bash
npx -y @playwright/mcp@0.0.87 --help
```
