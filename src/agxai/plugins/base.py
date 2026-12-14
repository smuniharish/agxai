"""Plugin contract for semantic artifacts recorded outside the core sinks."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from agxai.core.models import (
    AttributionResult,
    Decision,
    Evidence,
    Explanation,
    MemoryReference,
    PolicyDecision,
)

if TYPE_CHECKING:
    from agxai.core.models import ExecutionContext

type SemanticArtifact = (
    Evidence | Decision | AttributionResult | Explanation | PolicyDecision | MemoryReference
)


class XAIPlugin(ABC):
    """Base class for instance-scoped consumers of semantic artifacts.

    Evidence, decisions, memory references, and artifacts passed to
    `XAIRuntime.record_artifact` are delivered to every registered plugin as they
    are recorded. Subclass it and implement `record` to persist them, forward
    them to a review queue, or index them for search; override `flush` and
    `close` if the plugin buffers or holds resources.

    A plugin that keeps artifacts can let `XAIRuntime.delete_run` erase one
    run's artifacts: set ``supports_run_deletion`` and implement `delete_run`.
    Plugins that do not are reported as unable to delete.
    """

    supports_run_deletion: ClassVar[bool] = False
    """Whether `delete_run` is implemented; set it to ``True`` when overriding it."""

    @abstractmethod
    async def record(self, artifact: SemanticArtifact) -> None:
        """Receive one semantic artifact."""

    async def flush(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Deliver any buffered artifacts. The default does nothing."""

    async def close(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Flush and release resources. The default does nothing."""

    async def delete_run(self, context: ExecutionContext) -> int:
        """Delete the artifacts of the context's run and return how many were deleted.

        Delete only artifacts of the context's application, tenant, and run,
        and return ``0`` when there are none, so the call is idempotent. Raise
        when deletion fails; never report a deletion that did not happen.

        Raises:
            NotImplementedError: Unless a subclass implements it.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot delete run artifacts")


class PluginRegistration(BaseModel):
    """A plugin registered with a `PluginManager` under a name unique within it.

    Pass one to `PluginManager.add` to choose the name, for example to tell two
    instances of the same class apart in a `RunDeletionReport`. Without a name,
    the manager names the plugin after its class, adding ``-2``, ``-3``, and so
    on for further instances. Names are diagnostic labels: letters, digits,
    ``_``, ``.``, ``:``, and ``-``, so a connection string cannot be one. Do not
    put secrets in them. `PluginManager.registrations` always has the name set.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    plugin: XAIPlugin = Field(description="The registered plugin instance.")
    name: str | None = Field(
        default=None,
        pattern=r"^\w[\w.:-]{0,127}$",
        description="The registration name; assigned by the manager when omitted.",
    )
