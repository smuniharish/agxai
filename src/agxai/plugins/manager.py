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

from .base import PluginRegistration, SemanticArtifact, XAIPlugin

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

    def __init__(self) -> None:
        self._registrations: list[PluginRegistration] = []
        self._lock = threading.Lock()
        self._prepare: Callable[[SemanticArtifact], SemanticArtifact] | None = None
        self._admit: Callable[[], None] | None = None
        self._sealed = False
        self._closed = False
        self._active = 0
        self._drained: Future[None] | None = None
        self._close_result: Future[None] | None = None

    @classmethod
    def _bound(
        cls,
        prepare: Callable[[SemanticArtifact], SemanticArtifact],
        admit: Callable[[], None],
    ) -> PluginManager:
        """Build a manager wired to its runtime's preparation and admission (internal).

        Not part of the public API: the hooks run before AGXAI's own
        sanitization and must come from the owning `XAIRuntime`.
        """
        manager = cls()
        manager._prepare = prepare
        manager._admit = admit
        return manager

    @property
    def plugins(self) -> tuple[XAIPlugin, ...]:
        """The registered plugins, in registration order."""
        with self._lock:
            return tuple(item.plugin for item in self._registrations)

    @property
    def registrations(self) -> tuple[PluginRegistration, ...]:
        """Each registered plugin with its registration name, in registration order."""
        with self._lock:
            return tuple(self._registrations)

    def add(self, plugin: XAIPlugin | PluginRegistration) -> XAIPlugin:
        """Register a plugin, optionally under a chosen name, and return the plugin.

        Pass a `PluginRegistration` to choose the name. Otherwise the plugin is
        named after its class, with ``-2``, ``-3``, and so on for further
        instances, so every registration has a name unique within the manager.

        Raises:
            TypeError: If the plugin does not subclass `XAIPlugin`.
            ValueError: If a plugin is already registered under the chosen name.
            RuntimeError: If the manager is closed.
        """
        registration = plugin if isinstance(plugin, PluginRegistration) else None
        target = plugin.plugin if isinstance(plugin, PluginRegistration) else plugin
        if not isinstance(target, XAIPlugin):
            raise TypeError(f"{type(target).__name__} does not subclass XAIPlugin")
        with self._lock:
            if self._sealed:
                raise RuntimeError("plugin manager is closed")
            taken = {item.name for item in self._registrations}
            name = registration.name if registration is not None else None
            if name is None:
                base = type(target).__name__[:100]
                name, number = base, 1
                while name in taken:
                    number += 1
                    name = f"{base}-{number}"
            elif name in taken:
                raise ValueError(f"a plugin is already registered as {name!r}")
            self._registrations.append(PluginRegistration(plugin=target, name=name))
        return target

    async def record(self, artifact: SemanticArtifact) -> None:
        """Validate and sanitize ``artifact``, then deliver it to every plugin."""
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
                await _call_all(plugins, lambda plugin: plugin.record(artifact))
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
            return tuple(item.plugin for item in self._registrations)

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
