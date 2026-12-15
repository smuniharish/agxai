"""No-op observability provider."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from .base import ObservabilityAdapter, ObservabilityAdapterConfig

if TYPE_CHECKING:
    from ..core.models import CanonicalEvent, ExecutionContext


class NoOpObservability(ObservabilityAdapter):
    """Discard events while preserving the provider lifecycle (the default provider)."""

    # Nothing is kept, so there is never anything left to delete.
    supports_run_deletion: ClassVar[bool] = True

    def __init__(self) -> None:
        super().__init__(ObservabilityAdapterConfig(deduplication_window=0))

    async def _emit(self, event: CanonicalEvent) -> None:
        del event

    async def delete_run(self, context: ExecutionContext) -> int:
        """Return ``0``: discarded events leave nothing to delete."""
        del context
        return 0
