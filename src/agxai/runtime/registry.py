"""Instance-scoped capability registry."""

from __future__ import annotations

from typing import TypeVar, cast

from agxai.core.contracts import (
    AttributionEngine,
    CapturePolicy,
    ExplanationEngine,
    ObservabilityProvider,
    PolicyProvider,
    ProvenanceStore,
)

type AnyProvider = (
    ProvenanceStore
    | ObservabilityProvider
    | AttributionEngine
    | ExplanationEngine
    | PolicyProvider
    | CapturePolicy
)
"""A provider of at least one capability in `CAPABILITIES`."""

Capability = TypeVar("Capability", bound=AnyProvider)
Provider = TypeVar("Provider", bound=AnyProvider)

CAPABILITIES: tuple[type[object], ...] = (
    ProvenanceStore,
    ObservabilityProvider,
    AttributionEngine,
    ExplanationEngine,
    PolicyProvider,
    CapturePolicy,
)
"""The capability base classes a runtime resolves providers for."""


class Registry:
    """Map each capability base class to the provider one runtime uses for it."""

    def __init__(self) -> None:
        self._providers: dict[type[object], object] = {}

    def register(self, provider: Provider) -> Provider:
        """Register ``provider`` for every capability in `CAPABILITIES` it subclasses.

        A provider replaces the current provider of each of those capabilities.

        Raises:
            TypeError: If ``provider`` subclasses no capability.
        """
        capabilities = [
            capability for capability in CAPABILITIES if isinstance(provider, capability)
        ]
        if not capabilities:
            names = ", ".join(capability.__name__ for capability in CAPABILITIES)
            raise TypeError(f"{type(provider).__name__} does not subclass any of: {names}")
        for capability in capabilities:
            self._providers[capability] = provider
        return provider

    def get(self, capability: type[Capability]) -> Capability | None:
        """Return the provider of ``capability``, or ``None`` if none is registered."""
        return cast("Capability | None", self._providers.get(capability))

    def require(self, capability: type[Capability]) -> Capability:
        """Return the provider of ``capability``.

        Raises:
            LookupError: If no provider is registered.
        """
        provider = self.get(capability)
        if provider is None:
            raise LookupError(f"No provider registered for {capability.__name__}")
        return provider

    def remove(self, capability: type[Capability]) -> object | None:
        """Unregister ``capability`` and return its provider, if any."""
        return self._providers.pop(capability, None)

    def capabilities(self) -> tuple[type[object], ...]:
        """The registered capability base classes, in registration order."""
        return tuple(self._providers)
