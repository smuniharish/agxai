"""Run-deletion request and outcome models; see `XAIRuntime.delete_run`."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .models import ExecutionContext


class DeletionStatus(StrEnum):
    """What one sink did with a run-deletion request."""

    COMPLETED = "completed"
    """The sink deleted every record of the run it holds (possibly none)."""
    UNSUPPORTED = "unsupported"
    """The sink cannot delete records; anything it received is still retained."""
    FAILED = "failed"
    """The sink tried and failed; some or all of its records may remain."""


class DeleteRunRequest(BaseModel):
    """A request to delete one run's records; see `XAIRuntime.delete_run`.

    Deletion is scoped to the context's application, tenant, and run; the
    graph and other context fields do not widen or narrow it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    context: ExecutionContext = Field(description="Identifies the run to delete.")


class SinkDeletion(BaseModel):
    """The outcome of a run-deletion request at one sink."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sink: Literal["store", "plugin", "observability", "runtime"]
    name: str = Field(description="The sink's class name.")
    registration: str | None = Field(
        default=None,
        description=(
            "For a plugin, its registration name, unique within the runtime, so two "
            "instances of one class are told apart; None for the other sinks, which "
            "have one registration each."
        ),
    )
    status: DeletionStatus
    deleted: int | None = Field(
        default=None, ge=0, description="Records the sink reported deleting, when completed."
    )
    error: str | None = Field(
        default=None, description="The exception type, when failed; never its message."
    )


class RunDeletionReport(BaseModel):
    """Every sink's outcome for one run-deletion request.

    The report never claims more than the sinks did: ``complete`` is true only
    when every sink completed. Sinks that are not AGXAI's to reach (backups,
    exports, records already read by the application) are not listed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    application_id: str
    tenant_id: str
    run_id: UUID
    results: tuple[SinkDeletion, ...] = ()

    @property
    def complete(self) -> bool:
        """Whether every listed sink completed the deletion."""
        return all(item.status is DeletionStatus.COMPLETED for item in self.results)

    @property
    def failed(self) -> tuple[SinkDeletion, ...]:
        """The sinks whose deletion failed; request deletion again to retry them."""
        return tuple(item for item in self.results if item.status is DeletionStatus.FAILED)

    @property
    def unsupported(self) -> tuple[SinkDeletion, ...]:
        """The sinks that cannot delete; erase their data through the backend itself."""
        return tuple(item for item in self.results if item.status is DeletionStatus.UNSUPPORTED)
