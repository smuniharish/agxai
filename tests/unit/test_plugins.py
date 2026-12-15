import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import pytest
from pydantic import ValidationError

from agxai import (
    Decision,
    DecisionFactor,
    Evidence,
    PluginManager,
    PluginRegistration,
    XAIPlugin,
)
from agxai.policy import REDACTED
from tests.helpers import RecordingPlugin, context


def manager_with(plugins: list[XAIPlugin]) -> PluginManager:
    manager = PluginManager()
    for plugin in plugins:
        manager.add(plugin)
    return manager


def test_plugins_are_validated_when_added() -> None:
    manager = PluginManager()
    with pytest.raises(TypeError, match="does not subclass XAIPlugin"):
        manager.add(object())  # pyrefly: ignore[bad-argument-type]

    plugin = manager.add(RecordingPlugin())

    assert manager.plugins == (plugin,)


def test_every_registration_gets_a_unique_name_in_registration_order() -> None:
    manager = PluginManager()
    first = manager.add(RecordingPlugin("first"))
    named = manager.add(PluginRegistration(plugin=RecordingPlugin("named"), name="analytics"))
    second = manager.add(RecordingPlugin("second"))
    # An explicit name that a later fallback would use is skipped by the fallback.
    manager.add(PluginRegistration(plugin=RecordingPlugin("taken"), name="RecordingPlugin-3"))
    third = manager.add(RecordingPlugin("third"))
    # The same instance registered twice is two registrations.
    again = manager.add(first)

    assert [
        (item.name, cast("RecordingPlugin", item.plugin).name) for item in manager.registrations
    ] == [
        ("RecordingPlugin", "first"),
        ("analytics", "named"),
        ("RecordingPlugin-2", "second"),
        ("RecordingPlugin-3", "taken"),
        ("RecordingPlugin-4", "third"),
        ("RecordingPlugin-5", "first"),
    ]
    assert manager.plugins[0] is first is again
    assert manager.plugins[2] is second
    assert manager.plugins[4] is third
    assert cast("RecordingPlugin", named).name == "named"
    # Names are fixed at registration, so reading them again gives the same names.
    assert manager.registrations == manager.registrations


def test_duplicate_and_unsafe_registration_names_are_rejected() -> None:
    manager = PluginManager()
    manager.add(RecordingPlugin())
    manager.add(PluginRegistration(plugin=RecordingPlugin(), name="primary"))

    for taken in ("primary", "RecordingPlugin"):
        with pytest.raises(ValueError, match="already registered"):
            manager.add(PluginRegistration(plugin=RecordingPlugin(), name=taken))
    for unsafe in ("", "postgresql://user:hunter2@db/xai", "password=hunter2", "a b", "x" * 129):
        with pytest.raises(ValidationError):
            PluginRegistration(plugin=RecordingPlugin(), name=unsafe)
    with pytest.raises(ValidationError):
        PluginRegistration(plugin=object(), name="bad")  # pyrefly: ignore[bad-argument-type]
    assert [item.name for item in manager.registrations] == ["RecordingPlugin", "primary"]


async def test_named_registrations_receive_every_call_and_close_once() -> None:
    log: list[str] = []
    primary = RecordingPlugin("primary", log=log)
    analytics = RecordingPlugin("analytics", log=log)
    manager = PluginManager()
    manager.add(PluginRegistration(plugin=primary, name="primary"))
    manager.add(PluginRegistration(plugin=analytics, name="analytics"))
    artifact = Evidence(evidence_type="rule", context=context())

    await manager.record(artifact)
    await manager.close()
    await manager.close()

    assert primary.artifacts == analytics.artifacts == [artifact]
    assert log == ["primary.record", "analytics.record", "analytics.close", "primary.close"]
    with pytest.raises(RuntimeError, match="closed"):
        manager.add(PluginRegistration(plugin=RecordingPlugin(), name="late"))
    assert len(manager.registrations) == 2


def test_concurrent_registrations_get_distinct_names() -> None:
    manager = PluginManager()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: manager.add(RecordingPlugin()), range(64)))

    names = [item.name for item in manager.registrations]
    assert len(set(names)) == 64
    assert set(names) == {"RecordingPlugin", *(f"RecordingPlugin-{n}" for n in range(2, 65))}


async def test_every_plugin_receives_every_call_in_order() -> None:
    log: list[str] = []
    first, second = RecordingPlugin("first", log=log), RecordingPlugin("second", log=log)
    manager = manager_with([first, second])
    artifact = Evidence(evidence_type="rule", context=context())

    await manager.record(artifact)
    await manager.flush()
    await manager.close()

    assert first.artifacts == second.artifacts == [artifact]
    assert log == [
        "first.record",
        "second.record",
        "first.flush",
        "second.flush",
        "second.close",
        "first.close",
    ]


async def test_one_failure_does_not_starve_other_plugins() -> None:
    log: list[str] = []
    healthy = RecordingPlugin("healthy", log=log)
    manager = manager_with([RecordingPlugin("broken", fail=True, log=log), healthy])

    with pytest.raises(ValueError, match="broken failed"):
        await manager.close()

    assert log == ["healthy.close", "broken.close"]


async def test_multiple_failures_are_grouped() -> None:
    manager = manager_with([RecordingPlugin("a", fail=True), RecordingPlugin("b", fail=True)])

    with pytest.raises(ExceptionGroup) as raised:
        await manager.flush()

    assert [str(error) for error in raised.value.exceptions] == ["a failed", "b failed"]


async def test_plugin_mutation_and_failure_cannot_contaminate_other_plugins() -> None:
    class MutatingPlugin(XAIPlugin):
        async def record(self, artifact) -> None:
            with pytest.raises(TypeError):
                artifact.metadata["password"] = "PLUGIN_SECRET_123"
            with pytest.raises(ValidationError, match="frozen"):
                artifact.metadata = {"password": "PLUGIN_SECRET_123"}
            raise ValueError("plugin failed")

    healthy = RecordingPlugin("healthy")
    manager = manager_with([MutatingPlugin(), healthy])
    artifact = Evidence(evidence_type="rule", context=context(), metadata={"safe": "value"})

    with pytest.raises(ValueError, match="plugin failed"):
        await manager.record(artifact)

    assert healthy.artifacts[0].metadata == {"safe": "value"}
    assert artifact.metadata == {"safe": "value"}


async def test_direct_plugin_dispatch_validates_and_sanitizes_artifacts() -> None:
    plugin = RecordingPlugin()
    manager = manager_with([plugin])
    artifact = Decision(
        context=context(),
        decision_type="routing",
        selected_action="ok",
        factors=[DecisionFactor(name="api_key", value="FACTOR_SECRET")],
        metadata={"headers": {"authorization": "Bearer HEADER_SECRET"}},
    )

    await manager.record(artifact)

    captured = plugin.artifacts[0]
    assert "FACTOR_SECRET" not in captured.model_dump_json()
    assert "HEADER_SECRET" not in captured.model_dump_json()
    assert captured.metadata["headers"] == {"authorization": REDACTED}
    assert artifact.factors[0].value == "FACTOR_SECRET"


async def test_malformed_prebuilt_artifacts_are_rejected_without_exposing_values() -> None:
    plugin = RecordingPlugin()
    manager = manager_with([plugin])
    malformed = Evidence.model_construct(
        evidence_type="rule",
        context={"password": "INVALID_ARTIFACT_SECRET"},  # pyrefly: ignore[bad-argument-type]
    )

    with pytest.raises(ValueError, match="failed validation or sanitization") as error:
        await manager.record(malformed)

    assert "INVALID_ARTIFACT_SECRET" not in str(error.value)
    assert plugin.artifacts == []


async def test_custom_preparation_cannot_bypass_plugin_sanitization() -> None:
    plugin = RecordingPlugin()
    manager = PluginManager._bound(lambda artifact: artifact, lambda: None)
    manager.add(plugin)
    artifact = Evidence(
        evidence_type="rule", context=context(), metadata={"password": "PREPARATION_SECRET"}
    )

    await manager.record(artifact)

    assert "PREPARATION_SECRET" not in plugin.artifacts[0].model_dump_json()


async def test_plugin_registration_is_rejected_after_close() -> None:
    manager = manager_with([RecordingPlugin()])
    await manager.close()

    with pytest.raises(RuntimeError, match="closed"):
        manager.add(RecordingPlugin())
    with pytest.raises(RuntimeError, match="closed"):
        await manager.record(Evidence(evidence_type="rule", context=context()))


async def test_plugin_close_drains_dispatch_and_is_idempotent() -> None:
    class Blocking(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def record(self, artifact) -> None:
            self.started.set()
            await self.release.wait()
            await super().record(artifact)

    plugin = Blocking()
    manager = manager_with([plugin])
    dispatch = asyncio.create_task(
        manager.record(Evidence(evidence_type="rule", context=context()))
    )
    await plugin.started.wait()
    closers = [asyncio.create_task(manager.close()) for _ in range(2)]
    await asyncio.sleep(0)
    try:
        with pytest.raises(RuntimeError, match="closed"):
            manager.add(RecordingPlugin())
        assert not plugin.log
    finally:
        plugin.release.set()
    await asyncio.gather(dispatch, *closers)

    assert plugin.log == ["plugin.record", "plugin.close"]


async def test_spawned_task_can_close_manager_after_dispatch_has_finished() -> None:
    class SpawningPlugin(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.go = asyncio.Event()
            self.closing: asyncio.Task[None] | None = None

        async def record(self, artifact) -> None:
            async def later() -> None:
                await self.go.wait()
                await manager.close()

            self.closing = asyncio.create_task(later())
            await super().record(artifact)

    plugin = SpawningPlugin()
    manager = manager_with([plugin])
    await manager.record(Evidence(evidence_type="rule", context=context()))
    assert plugin.closing is not None
    plugin.go.set()

    await plugin.closing

    assert plugin.log == ["plugin.record", "plugin.close"]


async def test_plugin_cannot_close_its_manager_during_dispatch() -> None:
    class ReentrantPlugin(RecordingPlugin):
        async def record(self, artifact) -> None:
            await manager.close()

    manager = manager_with([ReentrantPlugin()])
    with pytest.raises(RuntimeError, match="active operation"):
        await asyncio.wait_for(
            manager.record(Evidence(evidence_type="rule", context=context())), timeout=1
        )
    await manager.close()


async def test_plugin_close_continues_after_a_plugin_cancels() -> None:
    class Cancelling(RecordingPlugin):
        async def close(self) -> None:
            raise asyncio.CancelledError

    healthy = RecordingPlugin()
    manager = manager_with([healthy, Cancelling()])

    with pytest.raises(asyncio.CancelledError):
        await manager.close()

    assert healthy.log == ["plugin.close"]


async def test_cancelled_close_waits_for_other_plugins_and_reports_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BlockingFailure(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def close(self) -> None:
            self.started.set()
            await self.release.wait()
            raise ValueError("close failed")

    healthy, broken = RecordingPlugin(), BlockingFailure()
    manager = manager_with([healthy, broken])
    owner = asyncio.create_task(manager.close())
    await broken.started.wait()
    waiter = asyncio.create_task(manager.close())
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    broken.release.set()

    with pytest.raises(asyncio.CancelledError):
        await owner
    with pytest.raises(ValueError, match="close failed"):
        await waiter
    assert healthy.log == ["plugin.close"]
    assert "Plugin cleanup failed during cancellation" in caplog.text


async def test_unsupported_artifacts_are_rejected_before_any_plugin_runs() -> None:
    plugin = RecordingPlugin()
    manager = manager_with([plugin])

    with pytest.raises(TypeError, match="supported semantic model"):
        await manager.record(object())  # pyrefly: ignore[bad-argument-type]

    assert plugin.log == []


async def test_close_after_a_completed_close_does_not_close_plugins_again() -> None:
    plugin = RecordingPlugin()
    manager = manager_with([plugin])

    await manager.close()
    await manager.close()

    assert plugin.log == ["plugin.close"]


async def test_cancellation_raised_by_a_plugin_stops_dispatch() -> None:
    class Cancelling(RecordingPlugin):
        async def record(self, artifact) -> None:
            raise asyncio.CancelledError

    later = RecordingPlugin("later")
    manager = manager_with([Cancelling(), later])

    with pytest.raises(asyncio.CancelledError):
        await manager.record(Evidence(evidence_type="rule", context=context()))

    assert later.log == []


async def test_close_reports_failures_that_accompany_a_plugin_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Cancelling(RecordingPlugin):
        async def close(self) -> None:
            self.log.append(f"{self.name}.close")
            raise asyncio.CancelledError

    log: list[str] = []
    manager = manager_with(
        [RecordingPlugin("broken", fail=True, log=log), Cancelling("cancelling", log=log)]
    )

    with pytest.raises(asyncio.CancelledError):
        await manager.close()

    assert log == ["cancelling.close", "broken.close"]
    assert "Plugin cleanup also failed during cancellation" in caplog.text


async def test_repeated_cancellation_of_close_still_waits_for_plugin_cleanup() -> None:
    class Blocking(RecordingPlugin):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def close(self) -> None:
            self.started.set()
            await self.release.wait()
            await super().close()

    plugin = Blocking()
    manager = manager_with([plugin])
    closer = asyncio.create_task(manager.close())
    await plugin.started.wait()
    for _ in range(2):
        closer.cancel()
        await asyncio.sleep(0)
    assert not closer.done()

    plugin.release.set()

    with pytest.raises(asyncio.CancelledError):
        await closer
    assert plugin.log == ["plugin.close"]


def test_the_public_constructor_accepts_no_internal_hooks() -> None:
    with pytest.raises(TypeError):
        PluginManager(_prepare=lambda artifact: artifact)  # pyrefly: ignore[unexpected-keyword]
    with pytest.raises(TypeError):
        PluginManager(lambda artifact: artifact)  # pyrefly: ignore[bad-argument-count]


async def test_the_runtime_wires_its_manager_through_the_internal_factory() -> None:
    prepared: list[object] = []
    admitted: list[bool] = []

    def prepare(artifact: Any) -> Any:
        prepared.append(artifact)
        return artifact

    plugin = RecordingPlugin()
    manager = PluginManager._bound(prepare, lambda: admitted.append(True))
    manager.add(plugin)

    await manager.record(Evidence(evidence_type="rule", context=context()))
    await manager.flush()

    assert len(prepared) == 1
    assert admitted == [True]
    assert len(plugin.artifacts) == 1
