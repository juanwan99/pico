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


class _FakeExternalPage:
    def __init__(self, url: str = "https://u:pw@portal.test/form?token=abc&secret=123") -> None:
        self.state = "observing"
        self.url = url
        self.close_calls = 0
        self.authorized_origins: list[str] = []
        self.typed: list[tuple[str, str]] = []

    def _require_acting(self) -> None:
        from pico_orchestrator.gateway import ToolError

        if self.state != "acting":
            raise ToolError("external_browser.not_acting", "当前未授控，不可操作页面")

    async def snapshot(self) -> str:
        return '<external_page origin="https://portal.test" trust="untrusted">\n- button "Go" [ref=e1]\n</external_page>'

    async def screenshot_png(self) -> bytes:
        return b"\x89PNG\r\n\x1a\nfake"

    async def click_ref(self, ref: str, *, double: bool = False) -> None:
        from pico_orchestrator.gateway import ToolError

        self._require_acting()
        if ref == "submit":
            self.state = "waiting_human"
            raise ToolError("external_browser.human_required", "高风险操作需人工确认")

    async def type_ref(self, ref: str, text: str, *, submit: bool = False, slowly: bool = False) -> None:
        from pico_orchestrator.gateway import ToolError

        self._require_acting()
        if ref == "pwd":
            raise ToolError("external_browser.password_forbidden", "禁止填写密码框")
        self.typed.append((ref, text))

    def begin_control(self) -> None:
        self.state = "acting"

    def release_control(self) -> None:
        self.state = "observing"

    def resume_after_human(self, *, acting: bool = True) -> None:
        self.state = "acting" if acting else "observing"

    def authorize_origin(self, origin: str) -> None:
        self.authorized_origins.append(origin)

    def stop(self, _reason: str = "stopped") -> None:
        self.state = "stopped"

    async def close(self) -> None:
        self.close_calls += 1


@pytest.fixture
def runtime_client(tmp_path, monkeypatch):
    from app import db
    from app import external_browser_runtime as runtime_module
    from app.main import app
    from app.settings import get_settings
    from fastapi.testclient import TestClient

    path = tmp_path / "external_browser.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_API_PORT", "18765")
    get_settings.cache_clear()
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    runtime_module.external_browser_runtime._pages.clear()
    runtime_module.external_browser_runtime._page_locks.clear()

    with TestClient(app) as client:
        yield client, path

    runtime_module.external_browser_runtime._pages.clear()
    runtime_module.external_browser_runtime._page_locks.clear()
    get_settings.cache_clear()


def _auth_headers(
    *,
    school_id: str = "school-a",
    membership_id: str = "member-a",
    scopes: list[str] | None = None,
    entry: str = "sidebar.browser",
    bill: str = "member",
) -> dict[str, str]:
    from app.auth import issue_test_token

    token = issue_test_token(
        school_id=school_id,
        membership_id=membership_id,
        scopes=scopes or ["ai:read", "ai:run", "ai:confirm"],
        entry=entry,
        bill=bill,
    )
    return {"Authorization": f"Bearer {token}"}


def test_http_session_control_and_tools_invoke_contract(runtime_client, monkeypatch) -> None:
    from types import SimpleNamespace

    from app import external_browser_runtime as runtime_module
    from sandbox_worker import external_browser

    client, _db_path = runtime_client
    headers_full = _auth_headers()
    headers_no_confirm = _auth_headers(scopes=["ai:read", "ai:run"])

    # Unconnected state
    monkeypatch.setattr(runtime_module.registry, "connection_for", lambda *_a, **_kw: None)
    res = client.get("/v1/browser-bridge/session", headers=headers_full)
    assert res.status_code == 200
    assert res.json() == {"connected": False, "state": "disconnected"}

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_snapshot", "arguments": {}},
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "external_browser.not_connected"

    # Control route requires ai:confirm
    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_no_confirm,
        json={"action": "begin_control"},
    )
    assert res.status_code == 403

    # Connected state
    record = SimpleNamespace(connection_id="conn-a1", state="connected", engine=None)
    pages: list[_FakeExternalPage] = []

    async def fake_connect(*_args, **_kwargs):
        page = _FakeExternalPage()
        pages.append(page)
        return page

    monkeypatch.setattr(
        runtime_module.registry,
        "connection_for",
        lambda s, m, kind="browser": record if (s, m, kind) == ("school-a", "member-a", "browser") else None,
    )
    monkeypatch.setattr(external_browser, "connect_external_browser", fake_connect)

    # Default observing allows snapshot & screenshot, refuses click & control tools
    res = client.get("/v1/browser-bridge/session", headers=headers_full)
    assert res.status_code == 200
    assert res.json()["connected"] is True
    assert res.json()["state"] == "observing"

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_snapshot", "arguments": {}},
    )
    assert res.status_code == 200
    assert res.json()["result"]["state"] == "observing"

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_screenshot", "arguments": {}},
    )
    assert res.status_code == 200
    assert res.json()["result"]["image_png_base64"]

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_click", "arguments": {"ref": "e1"}},
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "external_browser.not_acting"

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_begin_control", "arguments": {}},
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "tool.not_allowlisted"

    # Human grants control via HTTP route
    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "begin_control"},
    )
    assert res.status_code == 200
    assert res.json() == {"connected": True, "state": "acting"}

    # Password field is rejected; regular field succeeds
    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_type", "arguments": {"ref": "pwd", "text": "p@ss"}},
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "external_browser.password_forbidden"

    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_type", "arguments": {"ref": "e2", "text": "hello"}},
    )
    assert res.status_code == 200

    # High-risk click pauses in waiting_human until human resumes
    res = client.post(
        "/v1/tools/invoke",
        headers=headers_full,
        json={"name": "external_browser_click", "arguments": {"ref": "submit"}},
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "external_browser.human_required"

    res = client.get("/v1/browser-bridge/session", headers=headers_full)
    assert res.json()["state"] == "waiting_human"

    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "resume"},
    )
    assert res.status_code == 200
    assert res.json() == {"connected": True, "state": "acting"}

    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "authorize_origin", "origin": "https://sub.portal.test"},
    )
    assert res.status_code == 200
    assert pages[0].authorized_origins == ["https://sub.portal.test"]

    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "release_control"},
    )
    assert res.status_code == 200
    assert res.json() == {"connected": True, "state": "observing"}

    # Stop & close release managed page
    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "stop"},
    )
    assert res.status_code == 200
    assert res.json() == {"connected": False, "state": "stopped"}
    assert pages[0].close_calls == 1

    res = client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_full,
        json={"action": "close"},
    )
    assert res.status_code == 200
    assert res.json()["connected"] is False
    assert pages[1].close_calls == 1


def test_cross_member_and_cross_school_isolation(runtime_client, monkeypatch) -> None:
    from types import SimpleNamespace

    from app import external_browser_runtime as runtime_module
    from sandbox_worker import external_browser

    client, _db_path = runtime_client
    record = SimpleNamespace(connection_id="conn-a1", state="connected", engine=None)
    page_a = _FakeExternalPage()

    monkeypatch.setattr(
        runtime_module.registry,
        "connection_for",
        lambda s, m, kind="browser": record if (s, m, kind) == ("school-a", "member-a", "browser") else None,
    )
    monkeypatch.setattr(external_browser, "connect_external_browser", lambda *_a, **_kw: _resolved(page_a))

    headers_a = _auth_headers(school_id="school-a", membership_id="member-a")
    headers_b = _auth_headers(school_id="school-a", membership_id="member-b")
    headers_c = _auth_headers(school_id="school-b", membership_id="member-a")

    assert client.post(
        "/v1/browser-bridge/session/control",
        headers=headers_a,
        json={"action": "begin_control"},
    ).status_code == 200
    assert page_a.state == "acting"

    for other_headers in (headers_b, headers_c):
        res = client.get("/v1/browser-bridge/session", headers=other_headers)
        assert res.status_code == 200
        assert res.json() == {"connected": False, "state": "disconnected"}

        for action in ("begin_control", "stop", "close"):
            ctrl = client.post(
                "/v1/browser-bridge/session/control",
                headers=other_headers,
                json={"action": action},
            )
            assert ctrl.status_code == 400
            assert ctrl.json()["detail"]["code"] == "external_browser.not_connected"

        inv = client.post(
            "/v1/tools/invoke",
            headers=other_headers,
            json={"name": "external_browser_snapshot", "arguments": {}},
        )
        assert inv.status_code == 400
        assert inv.json()["detail"]["code"] == "external_browser.not_connected"

    # Member A's session remains untouched
    assert page_a.state == "acting"
    assert page_a.close_calls == 0


def test_audit_log_redaction_and_usage_ledger_entry_bill(runtime_client, monkeypatch) -> None:
    import json
    import sqlite3
    from types import SimpleNamespace

    from app import external_browser_runtime as runtime_module
    from sandbox_worker import external_browser

    client, db_path = runtime_client
    record = SimpleNamespace(connection_id="conn-audit", state="connected", engine=None)
    page = _FakeExternalPage(url="https://u:pw@portal.test/form?token=abc&secret=123")

    monkeypatch.setattr(
        runtime_module.registry,
        "connection_for",
        lambda s, m, kind="browser": record if (s, m, kind) == ("school-a", "member-a", "browser") else None,
    )
    monkeypatch.setattr(external_browser, "connect_external_browser", lambda *_a, **_kw: _resolved(page))

    headers = _auth_headers(entry="sidebar.browser", bill="member")
    assert client.post(
        "/v1/browser-bridge/session/control",
        headers=headers,
        json={"action": "begin_control"},
    ).status_code == 200

    res = client.post(
        "/v1/tools/invoke",
        headers=headers,
        json={"name": "external_browser_type", "arguments": {"ref": "e2", "text": "my-secret-input"}},
    )
    assert res.status_code == 200

    with sqlite3.connect(db_path) as conn:
        audits = conn.execute(
            "SELECT action, subject_type, subject_id, detail_json FROM audit_log"
        ).fetchall()
        usages = conn.execute(
            "SELECT kind, source, extra_json FROM usage_events WHERE source='external_browser'"
        ).fetchall()

    actions = {row[0] for row in audits}
    assert "external_browser.control.begin_control" in actions
    assert "external_browser.type" in actions
    for action, subject_type, subject_id, detail_raw in audits:
        assert subject_type == "browser_bridge"
        assert subject_id == "conn-audit"
        for leak in ("u:pw", "token=abc", "secret=123", "my-secret-input"):
            assert leak not in detail_raw
        detail = json.loads(detail_raw)
        assert detail["source"] == "https://portal.test"
        assert detail["path"] == "/form"

    assert len(usages) == 1
    kind, source, extra_raw = usages[0]
    assert kind == "sandbox"
    assert source == "external_browser"
    extra = json.loads(extra_raw)
    assert extra["entry"] == "sidebar.browser"
    assert extra["bill_to"] == "member"
    assert extra["tool"] == "external_browser_type"
    assert extra["ok"] is True


async def _resolved(value):
    return value


def _principal():
    from types import SimpleNamespace

    return SimpleNamespace(school_id="school-a", membership_id="member-a", scopes=["ai:run"])

