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


def _principal():
    from types import SimpleNamespace

    return SimpleNamespace(school_id="school-a", membership_id="member-a", scopes=["ai:run"])

