"""Instance-scoped plugin collection."""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from typing import TYPE_CHECKING

from agxai.core._operations import (
    operation_is_active,
    operation_scope,
    wait_for_shared_future,
    wait_protected,
)
from agxai.core.models import (
    AttributionResult,
    Decision,
    Evidence,
    Explanation,
    MemoryReference,
    PolicyDecision,
)
from agxai.policy import sanitize_model

from .base import SemanticArtifact, XAIPlugin

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable
    from typing import Any

logger = logging.getLogger(__name__)


class PluginManager:
    """Dispatch semantic artifacts and lifecycle calls to every registered plugin.

    Every call reaches every plugin even when one of them fails; the failures
    are then raised together (a single exception as-is, several as an
    `ExceptionGroup`) so the runtime can apply its failure mode once.
    """

    def __init__(
        self,
        plugins: Iterable[XAIPlugin] = (),
        *,
        _prepare: Callable[[SemanticArtifact], SemanticArtifact] | None = None,
        _admit: Callable[[], None] | None = None,
    ) -> None:
        self._plugins: list[XAIPlugin] = []
        self._lock = threading.Lock()
        self._prepare = _prepare
        self._admit = _admit
        self._sealed = False
        self._closed = False
        self._active = 0
        self._drained: Future[None] | None = None
        self._close_result: Future[None] | None = None
        for plugin in plugins:
            self.add(plugin)

    @property
    def plugins(self) -> tuple[XAIPlugin, ...]:
        """The registered plugins, in registration order."""
        with self._lock:
            return tuple(self._plugins)

    def add(self, plugin: XAIPlugin) -> XAIPlugin:
        """Register ``plugin``; raises `TypeError` if it does not subclass `XAIPlugin`."""
        if not isinstance(plugin, XAIPlugin):
            raise TypeError(f"{type(plugin).__name__} does not subclass XAIPlugin")
        with self._lock:
            if self._sealed:
                raise RuntimeError("plugin manager is closed")
            self._plugins.append(plugin)
        return plugin

    async def record(self, artifact: SemanticArtifact) -> None:
        """Validate and sanitize ``artifact``, then deliver independent copies."""
        plugins = self._start()
        try:
            with operation_scope(self):
                if type(artifact) not in (
                    Evidence,
                    Decision,
                    AttributionResult,
                    Explanation,
                    PolicyDecision,
                    MemoryReference,
                ):
                    raise TypeError("artifact must be a supported semantic model")
                if self._prepare is not None:
                    artifact = self._prepare(artifact)
                artifact = sanitize_model(artifact)
                await _call_all(
                    plugins, lambda plugin: plugin.record(artifact.model_copy(deep=True))
                )
        finally:
            self._finish()

    async def flush(self) -> None:
        """Flush every plugin."""
        plugins = self._start()
        try:
            with operation_scope(self):
                if self._admit is not None:
                    self._admit()
                await _call_all(plugins, lambda plugin: plugin.flush())
        finally:
            self._finish()

    async def close(self) -> None:
        """Drain in-flight dispatch and close plugins once, in reverse order."""
        if operation_is_active(self):
            raise RuntimeError("cannot close a plugin manager from its active operation")
        with self._lock:
            result = self._close_result
            owner = result is None
            if owner:
                self._sealed = True
                self._closed = True
                result = Future()
                drained = Future()
                self._close_result = result
                self._drained = drained
                if self._active == 0:
                    drained.set_result(None)
            elif result.done():
                return
        assert result is not None
        if not owner:
            await wait_for_shared_future(result)
            return
        drained = self._drained
        assert drained is not None
        plugins = tuple(reversed(self.plugins))
        task = asyncio.create_task(self._finish_close(result, drained, plugins))
        try:
            await wait_protected(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await wait_protected(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error("Plugin cleanup failed during cancellation: %s", type(error).__name__)
            raise

    def _seal(self) -> None:
        with self._lock:
            self._sealed = True

    def _start(self) -> tuple[XAIPlugin, ...]:
        with self._lock:
            if self._closed:
                raise RuntimeError("plugin manager is closed")
            self._active += 1
            return tuple(self._plugins)

    def _finish(self) -> None:
        with self._lock:
            self._active -= 1
            if self._active == 0 and self._drained is not None:
                self._drained.set_result(None)

    async def _finish_close(
        self, result: Future[None], drained: Future[None], plugins: tuple[XAIPlugin, ...]
    ) -> None:
        try:
            await asyncio.wrap_future(drained)
            await _call_all(plugins, lambda plugin: plugin.close(), finish_on_cancel=True)
        except BaseException as error:
            result.set_exception(error)
            raise
        else:
            result.set_result(None)


async def _call_all(
    plugins: Iterable[XAIPlugin],
    call: Callable[[XAIPlugin], Coroutine[Any, Any, None]],
    *,
    finish_on_cancel: bool = False,
) -> None:
    errors: list[Exception] = []
    cancelled: asyncio.CancelledError | None = None
    for plugin in plugins:
        try:
            await call(plugin)
        except asyncio.CancelledError as error:
            if not finish_on_cancel:
                raise
            cancelled = cancelled or error
        except Exception as error:
            errors.append(error)
    if cancelled is not None:
        if errors:
            logger.error("Plugin cleanup also failed during cancellation")
        raise cancelled
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup("multiple plugins failed", errors)
