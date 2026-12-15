"""A `FrameworkInstrumentor` template for an agent framework agxai does not bundle.

Copy this file, then adapt the three marked places to your framework:

1. `Agent`: point it at your framework's agent class.
2. `InstrumentedAgent`: wrap exactly the agent's entry points, nothing else.
3. `AgentInstrumentor.step` and `tool_call`: call them from your framework's
   public step or tool callbacks, if it has any.

The wrapper must observe and never steer: it returns the agent's result
unchanged and re-raises its exceptions. ``test_instrumentor.py`` checks this.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any

from agxai import (
    ExecutionStatus,
    FrameworkInstrumentor,
    NodeExecutionInput,
    StartRunRequest,
    ToolExecutionInput,
    ToolStatus,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

logger = logging.getLogger(__name__)

# Exceptions that cancel a step rather than fail it; ``capture`` finishes the run
# as cancelled for the same ones, so the node and run statuses agree.
_CANCELLATIONS = (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)

# (1) Replace with your framework's agent class, for example
# ``from your_framework import Agent``.
Agent = Any


class InstrumentedAgent:
    """(2) Called exactly like the agent; each top-level call becomes one run."""

    def __init__(self, agent: Agent, instrumentor: AgentInstrumentor) -> None:
        self._agent = agent
        self._instrumentor = instrumentor

    async def arun(self, task: str, *, config: Mapping[str, Any] | None = None) -> str:
        async with self._instrumentor.capture(self._request(config)):
            return await self._agent.arun(task)

    def run(self, task: str, *, config: Mapping[str, Any] | None = None) -> str:
        with self._instrumentor.capture_sync(self._request(config)):
            return self._agent.run(task)

    def _request(self, config: Mapping[str, Any] | None) -> StartRunRequest:
        # Application and tenant come from XAIConfig; ``config`` sets graph, run, and trace
        # IDs per call, and XAIConfig.identity_metadata guards the namespace.
        return StartRunRequest(context=self._instrumentor.runtime.context_from_config(config))

    def __getattr__(self, name: str) -> Any:
        # Everything that is not an entry point behaves exactly as on the agent.
        return getattr(self._agent, name)


class AgentInstrumentor(FrameworkInstrumentor[Agent, InstrumentedAgent]):
    """Records each agent call as a run, plus the steps and tools reported to it."""

    def instrument(self, target: Agent) -> InstrumentedAgent:
        return InstrumentedAgent(target, self)

    @asynccontextmanager
    async def step(self, name: str, **metadata: Any) -> AsyncGenerator[None, None]:
        """(3) Record one framework step as a node, with its timing and outcome.

        A cancelled or interrupted step is recorded as ``CANCELLED``, any other
        error as ``FAILED``; either way the original exception is re-raised,
        and a failure to record the node is logged rather than replacing it.
        """
        started_at = datetime.now(UTC)
        try:
            yield
        except BaseException as error:
            cancelled = isinstance(error, _CANCELLATIONS)
            status = ExecutionStatus.CANCELLED if cancelled else ExecutionStatus.FAILED
            try:
                await self._node(name, status, started_at, metadata)
            except Exception as failure:
                # Exception text can carry credentials; log only the type.
                logger.warning("could not record step %r: %s", name, type(failure).__name__)
            raise
        await self._node(name, ExecutionStatus.COMPLETED, started_at, metadata)

    async def tool_call(
        self, tool_name: str, *, started: float, failed: bool = False, **metadata: Any
    ) -> None:
        """(3) Record a tool call reported by the framework; ``started`` is a perf_counter()."""
        await self.runtime.record_tool(
            ToolExecutionInput(
                tool_name=tool_name,
                status=ToolStatus.FAILED if failed else ToolStatus.SUCCEEDED,
                latency_ms=(perf_counter() - started) * 1000,
                metadata=metadata,
            )
        )

    async def _node(
        self,
        name: str,
        status: ExecutionStatus,
        started_at: datetime,
        metadata: Mapping[str, Any],
    ) -> None:
        await self.runtime.record_node(
            NodeExecutionInput(
                node_id=name,
                status=status,
                started_at=started_at,
                ended_at=datetime.now(UTC),
                metadata=metadata,
            )
        )
