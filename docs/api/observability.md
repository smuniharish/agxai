# Observability

Adapters that forward canonical events to tracing backends. Each adapter
belongs to an extra: `otel` or `langfuse`. See
[Integrations](../integrations/index.md) for setup and
[Observability architecture](../architecture/observability.md) for the
guarantees they share.

```python
from agxai import (
    ObservabilityProvider,
    OpenTelemetryObservability,
    OpenTelemetryObservabilityConfig,
)

runtime.register(
    OpenTelemetryObservability(OpenTelemetryObservabilityConfig(tracer_provider=provider))
)
```

## Adapters

::: agxai.observability.langfuse.LangfuseObservability

::: agxai.observability.otel.OpenTelemetryObservability

::: agxai.observability.noop.NoOpObservability

## Building an adapter

::: agxai.observability.base.ObservabilityAdapter

::: agxai.observability.base.correlation_fields

::: agxai.observability.base.event_payload

::: agxai.observability.langfuse.langfuse_trace_context

## Errors

::: agxai.observability.errors.ObservabilityAdapterError

::: agxai.observability.errors.AdapterClosedError

::: agxai.observability.errors.OptionalDependencyError
