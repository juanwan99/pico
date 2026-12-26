"""Acceptance-facing contracts for the external browser runtime (#2076)."""

from __future__ import annotations

import pytest


def test_runtime_exports_router_manager_and_registration() -> None:
    from app import external_browser_runtime as runtime

    assert runtime.router is not None
    assert callable(runtime.register_external_browser_tools)
    assert hasattr(runtime, "external_browser_runtime")


def test_only_observation_and_page_actions_are_registered() -> None:
    from app.external_browser_runtime import EXTERNAL_BROWSER_TOOLS

    assert set(EXTERNAL_BROWSER_TOOLS) == {
        "external_browser_status",
        "external_browser_snapshot",
        "external_browser_screenshot",
        "external_browser_tabs",
        "external_browser_navigate",
        "external_browser_navigate_back",
        "external_browser_click",
        "external_browser_hover",
        "external_browser_type",
        "external_browser_select_option",
        "external_browser_fill_form",
        "external_browser_press_key",
        "external_browser_wait_for",
    }
    assert not any("control" in name or "resume" in name or "authorize" in name for name in EXTERNAL_BROWSER_TOOLS)


@pytest.mark.asyncio
async def test_unconnected_tool_has_stable_error() -> None:
    from app.db import init_db
    from app.external_browser_runtime import ExternalBrowserRuntime
    from pico_orchestrator.gateway import ToolError

    await init_db()
    runtime = ExternalBrowserRuntime()
    with pytest.raises(ToolError) as exc:
        await runtime.invoke_for(_principal(), "external_browser_snapshot", {})
    assert exc.value.code == "external_browser.not_connected"


@pytest.mark.asyncio
async def test_connection_drop_during_cdp_attach_does_not_leave_page_managed(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.external_browser_runtime as runtime_module
    from app.external_browser_runtime import ExternalBrowserRuntime
    from pico_orchestrator.gateway import ToolError
    from sandbox_worker import external_browser

    runtime = ExternalBrowserRuntime()
    record = SimpleNamespace(connection_id="connection-a", state="connected", engine=None)
    calls = 0

    def connection_for(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return record if calls == 1 else None

    class FakePage:
        state = "observing"
        close_calls = 0

        async def close(self):
            self.close_calls += 1

    page = FakePage()
    monkeypatch.setenv("PICO_API_PORT", "18765")
    monkeypatch.setattr(runtime_module.registry, "connection_for", connection_for)
    monkeypatch.setattr(external_browser, "connect_external_browser", lambda *args, **kwargs: _resolved(page))

    with pytest.raises(ToolError) as exc:
        await runtime._page_for(_principal())

    assert exc.value.code == "external_browser.not_connected"
    assert page.close_calls == 1
    assert runtime._pages == {}


@pytest.mark.asyncio
async def test_concurrent_attach_is_serialized(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    import app.external_browser_runtime as runtime_module
    from app.external_browser_runtime import ExternalBrowserRuntime
    from sandbox_worker import external_browser

    runtime = ExternalBrowserRuntime()
    record = SimpleNamespace(connection_id="connection-a", state="connected", engine=None)
    active = 0
    calls = 0

    class FakePage:
        state = "observing"
        url = "https://example.test/"

        async def close(self):
            return None

    page = FakePage()

    def connection_for(*_args, **_kwargs):
        return record

    async def connect(*_args, **_kwargs):
        nonlocal active, calls
        calls += 1
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        active -= 1
        return page

    monkeypatch.setenv("PICO_API_PORT", "18765")
    monkeypatch.setattr(runtime_module.registry, "connection_for", connection_for)
    monkeypatch.setattr(external_browser, "connect_external_browser", connect)

    first, second = await asyncio.gather(runtime._page_for(_principal()), runtime._page_for(_principal()))
    assert first is second
    assert calls == 1


@pytest.mark.asyncio
async def test_stopped_page_is_closed_and_not_managed(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.external_browser_runtime as runtime_module
    from app.external_browser_runtime import ExternalBrowserRuntime
    from pico_orchestrator.gateway import ToolError
    from sandbox_worker import external_browser

    runtime = ExternalBrowserRuntime()
    record = SimpleNamespace(connection_id="connection-a", state="connected", engine=None)

    class FakePage:
        state = "stopped"
        close_calls = 0

        async def close(self):
            self.close_calls += 1

    page = FakePage()
    monkeypatch.setenv("PICO_API_PORT", "18765")
    monkeypatch.setattr(runtime_module.registry, "connection_for", lambda *_args, **_kwargs: record)
    monkeypatch.setattr(external_browser, "connect_external_browser", lambda *args, **kwargs: _resolved(page))

    with pytest.raises(ToolError) as exc:
        await runtime._page_for(_principal())
    assert exc.value.code == "external_browser.not_connected"
    assert page.close_calls == 1
    assert runtime._pages == {}


@pytest.mark.asyncio
async def test_disconnect_closes_stopped_managed_page(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.external_browser_runtime as runtime_module
    from app.external_browser_runtime import ExternalBrowserRuntime
    from sandbox_worker import external_browser

    runtime = ExternalBrowserRuntime()
    record = SimpleNamespace(connection_id="connection-a", state="connected", engine=None)
    callback = None

    class FakePage:
        state = "observing"
        close_calls = 0

        async def close(self):
            self.close_calls += 1

    page = FakePage()

    async def connect(*_args, **kwargs):
        nonlocal callback
        callback = kwargs["on_disconnect"]
        return page

    monkeypatch.setenv("PICO_API_PORT", "18765")
    monkeypatch.setattr(runtime_module.registry, "connection_for", lambda *_args, **_kwargs: record)
    monkeypatch.setattr(external_browser, "connect_external_browser", connect)

    await runtime._page_for(_principal())
    page.state = "stopped"
    await callback("disconnected")
    assert page.close_calls == 1
    assert runtime._pages == {}


@pytest.mark.asyncio
async def test_status_ignores_page_from_replaced_connection(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.external_browser_runtime as runtime_module
    from app.external_browser_runtime import ExternalBrowserRuntime, _ManagedPage

    runtime = ExternalBrowserRuntime()
    record = SimpleNamespace(connection_id="connection-new", state="connected")
    page = SimpleNamespace(state="acting", url="https://old.test/")
    runtime._pages[("school-a", "member-a")] = _ManagedPage(page, "connection-old", 0)
    monkeypatch.setattr(runtime_module.registry, "connection_for", lambda *_args, **_kwargs: record)

    result = await runtime.status(_principal())
    assert result == {"connected": True, "connection_id": "connection-new", "state": "observing", "url": ""}


async def _resolved(value):
    return value


def _principal():
    from types import SimpleNamespace

    return SimpleNamespace(school_id="school-a", membership_id="member-a", scopes=["ai:run"])

