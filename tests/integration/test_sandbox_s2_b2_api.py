"""Integration: B2 view, cross-account deny, loopback 18765, S1 inspect still works."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.sandbox_view import LOGIN_COPY
from pico_orchestrator.web_guard import parse_public_http_url
from sandbox_worker.browser import VIEWPORT_HEIGHT, VIEWPORT_WIDTH
from sandbox_worker.runtime import RUNTIME, SESSION_TTL_S

PAGE = """<!DOCTYPE html>
<html><head><title>教案首页</title></head>
<body><h1>第一课</h1></body></html>
"""


class _FakePage:
    def __init__(self, url: str) -> None:
        parse_public_http_url(url)
        self._url = url
        self._title = "Example Domain"
        self._h1 = "Example Domain"
        self._n = 1

    @property
    def url(self) -> str:
        return self._url

    async def title(self) -> str:
        return self._title

    async def h1(self) -> str:
        return self._h1

    async def screenshot_png(self) -> bytes:
        from pico_orchestrator.sandbox_s2 import encode_rgb_png

        rgb = bytes((20 + self._n, 40, 80)) * (VIEWPORT_WIDTH * VIEWPORT_HEIGHT)
        return encode_rgb_png(VIEWPORT_WIDTH, VIEWPORT_HEIGHT, rgb)

    async def click(self, x: int, y: int) -> None:
        _ = (x, y)
        if "example.com" in self._url:
            self._url = "https://www.iana.org/help/example-domains"
            self._title = "Example Domains"
            self._h1 = "Example domains"
            self._n += 1

    async def type_text(self, text: str, *, password: bool) -> None:
        _ = (text, password)
        self._n += 1

    async def close(self) -> None:
        return None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database = tmp_path / "sandbox-s2.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_SANDBOX_ROOT", str(tmp_path / "sandbox-root"))
    monkeypatch.setenv("PICO_SANDBOX_URL", "embedded")

    async def fake_open(url: str, **_kw):
        return _FakePage(url)

    monkeypatch.setattr(RUNTIME, "_open_browser", fake_open)
    RUNTIME._sessions.clear()

    from app import db as dbmod
    from app.main import app
    from app.settings import get_settings

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    with TestClient(app) as test_client:
        yield test_client
    RUNTIME._sessions.clear()


def _headers(client: TestClient, membership_id: str, school_id: str = "school-a") -> dict[str, str]:
    response = client.post(
        "/v1/dev/token",
        json={"school_id": school_id, "membership_id": membership_id},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _invoke(client: TestClient, headers: dict[str, str], name: str, arguments: dict):
    return client.post(
        "/v1/tools/invoke",
        headers=headers,
        json={"name": name, "arguments": arguments},
    )


def test_b2_view_and_cross_account_and_loopback(client) -> None:
    owner = _headers(client, "member-a")
    outsider = _headers(client, "member-b")

    opened = _invoke(
        client, owner, "sandbox_browser_open", {"url": "https://example.com/"}
    )
    assert opened.status_code == 200, opened.text
    result = opened.json()["result"]
    session_id = result["session_id"]
    assert LOGIN_COPY in result["human_copy"]
    assert result["engine"] == "playwright-chromium"
    assert result["view_path"] == f"/v1/sandbox/sessions/{session_id}/view"

    view = client.get(f"/v1/sandbox/sessions/{session_id}/view", headers=owner)
    assert view.status_code == 200, view.text
    assert "text/html" in view.headers.get("content-type", "")
    assert LOGIN_COPY in view.text
    assert "不要在聊天里发送密码" not in view.text  # pico#1320: no longer warns off chat codes
    assert "Chromium" in view.text

    png = client.get(f"/v1/sandbox/sessions/{session_id}/screenshot", headers=owner)
    assert png.status_code == 200
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"
    import struct

    width, height = struct.unpack(">II", png.content[16:24])
    assert (width, height) == (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)
    assert (width, height) != (720, 400)

    assert (
        client.get(f"/v1/sandbox/sessions/{session_id}/view", headers=outsider).status_code
        == 403
    )
    assert (
        client.get(
            f"/v1/sandbox/sessions/{session_id}/screenshot", headers=outsider
        ).status_code
        == 403
    )

    meta = client.get(f"/v1/sandbox/sessions/{session_id}", headers=owner)
    assert meta.status_code == 200, meta.text
    assert meta.headers["cache-control"] == "no-store"
    body = meta.json()
    assert body["session_id"] == session_id
    assert "example.com" in body["url"]
    assert "password" not in body
    assert "secret" not in body

    assert (
        client.get(f"/v1/sandbox/sessions/{session_id}", headers=outsider).status_code
        == 403
    )
    assert body["alive"] is True

    typed = client.post(
        f"/v1/sandbox/sessions/{session_id}/input",
        headers={**owner, "Accept": "application/json"},
        json={"secret": "do-not-log-this-password", "click_x": 10, "click_y": 20},
    )
    assert typed.status_code == 200, typed.text
    assert "do-not-log-this-password" not in typed.text
    typed_body = typed.json()
    assert "iana.org" in typed_body["url"]
    assert "password" not in typed_body
    assert "secret" not in typed_body

    sess = RUNTIME.get(session_id)
    assert sess is not None
    assert "iana.org" in sess.url

    loopback = _invoke(
        client,
        owner,
        "sandbox_browser_open",
        {"url": "http://127.0.0.1:18765/health"},
    )
    assert loopback.status_code == 400
    assert loopback.json()["detail"]["code"] == "web.denied"

    admin = _invoke(
        client,
        owner,
        "sandbox_browser_open",
        {"url": "https://pico.aivia.asia/login"},
    )
    assert admin.status_code == 400
    assert admin.json()["detail"]["code"] == "web.denied"

    usage = client.get("/v1/usage/events", headers=owner, params={"kind": "sandbox"})
    assert usage.status_code == 200, usage.text
    events = usage.json()["events"]
    assert events
    for event in events:
        assert event["kind"] == "sandbox"
        assert event["billing"] is False
        extra = event.get("extra") or {}
        for banned in ("price", "currency", "cost", "charge", "amount", "billing"):
            assert banned not in extra
        assert extra.get("workspace_id") or extra.get("session_id") or extra.get(
            "artifact_id"
        )


def test_missing_session_only_changes_metadata_response(client) -> None:
    owner = _headers(client, "member-a")
    session_id = "sbox_missingmissingmissing"
    path = f"/v1/sandbox/sessions/{session_id}"
    for suffix in ("/view", "/screenshot", "/stream"):
        assert client.get(path + suffix, headers=owner).status_code == 404
    assert client.post(path + "/input", headers=owner, json={"key": "Tab"}).status_code == 404
    meta = client.get(path, headers=owner)
    assert meta.status_code == 200
    assert meta.headers["cache-control"] == "no-store"
    assert meta.json() == {"session_id": session_id, "alive": False}


def test_expired_files_session_is_gone_on_first_metadata_read(client) -> None:
    owner = _headers(client, "member-a")
    opened = client.post("/v1/sandbox/sessions", headers=owner, json={"kind": "files"})
    assert opened.status_code == 200, opened.text
    session_id = opened.json()["session_id"]
    session = RUNTIME.get(session_id)
    assert session is not None
    session.last_used = time.time() - SESSION_TTL_S - 1

    surface = session.focused().surface
    with patch.object(surface, "screenshot_png", wraps=surface.screenshot_png) as shot:
        meta = client.get(f"/v1/sandbox/sessions/{session_id}", headers=owner)
    assert meta.status_code == 200
    assert meta.json() == {"session_id": session_id, "alive": False}
    assert meta.headers["cache-control"] == "no-store"
    assert RUNTIME.get(session_id) is None
    shot.assert_not_awaited()


def test_current_session_returns_404_without_an_active_desk(client) -> None:
    owner = _headers(client, "member-a")
    other = _headers(client, "member-b")
    opened = client.post("/v1/sandbox/sessions", headers=owner, json={"kind": "files"})
    assert opened.status_code == 200, opened.text
    path = "/v1/sandbox/sessions/current"
    missing = client.get(path, headers=other)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "sandbox.session_not_found"
    assert client.get(path, headers=owner).json()["alive"] is True


@pytest.mark.parametrize("status", [400, 502])
def test_session_meta_sidecar_errors_are_not_expiry(client, monkeypatch, status) -> None:
    from pico_orchestrator.gateway import ToolError

    async def sidecar_error(*args, **kwargs):
        if status == 400:
            raise ToolError("sandbox.unavailable", "隔离沙箱暂不可用")

    monkeypatch.setattr("pico_orchestrator.sandbox_sidecar.sidecar_json", sidecar_error)
    response = client.get("/v1/sandbox/sessions/sbox_test", headers=_headers(client, "member-a"))
    assert response.status_code == status


def test_teacher_post_opens_same_sandbox_browser_handler(client) -> None:
    owner = _headers(client, "member-a")
    opened = client.post(
        "/v1/sandbox/sessions",
        headers=owner,
        json={"url": "https://example.com/"},
    )
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert str(body["session_id"]).startswith("sbox_")
    assert "example.com" in body["url"]
    assert "password" not in body
    png = client.get(f"/v1/sandbox/sessions/{body['session_id']}/screenshot", headers=owner)
    assert png.status_code == 200
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"

    denied = client.post(
        "/v1/sandbox/sessions",
        headers=owner,
        json={"url": "http://127.0.0.1:18765/health"},
    )
    assert denied.status_code == 400
    assert denied.json()["detail"]["code"] == "web.denied"


def test_s1_inspect_still_works_on_own_html(client) -> None:
    owner = _headers(client, "member-a")
    created = _invoke(
        client,
        owner,
        "generate_html_document",
        {"title": "lesson.html", "marker": "mk-s2", "body": PAGE},
    )
    assert created.status_code == 200, created.text
    artifact_id = created.json()["result"]["artifact_id"]
    seen = _invoke(client, owner, "sandbox_preview_inspect", {"artifact_id": artifact_id})
    assert seen.status_code == 200, seen.text
    payload = seen.json()["result"]
    assert payload["title"] == "教案首页"
    assert payload["h1"] == "第一课"
    shot = payload.get("screenshot") or payload.get("raster")
    assert shot and shot.get("mime") == "image/png"


def test_live_pane_stream_checks_owner_before_streaming(client) -> None:
    """#1215: the SSE route refuses other teachers and gone sessions up front."""
    owner = _headers(client, "member-a")
    outsider = _headers(client, "member-b")
    opened = _invoke(client, owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session_id = opened.json()["result"]["session_id"]
    assert client.get(f"/v1/sandbox/sessions/{session_id}/stream", headers=outsider).status_code == 403
    assert (
        client.get("/v1/sandbox/sessions/sbox_missingmissingmissing/stream", headers=owner).status_code
        == 404
    )


def test_pane_size_goes_through_api_to_the_browser_window(client, monkeypatch) -> None:
    """#1224: the pane posts its size on the input route; the page re-lays out."""
    sizes: list[tuple[int, int]] = []

    async def set_viewport(self, width: int, height: int):
        sizes.append((width, height))
        return width, height

    monkeypatch.setattr(_FakePage, "set_viewport", set_viewport, raising=False)
    owner = _headers(client, "member-a")
    opened = _invoke(client, owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session_id = opened.json()["result"]["session_id"]
    r = client.post(
        f"/v1/sandbox/sessions/{session_id}/input",
        headers={**owner, "Accept": "application/json"},
        json={"viewport_width": 480, "viewport_height": 620},
    )
    assert r.status_code == 200, r.text
    assert sizes == [(480, 620)]
    assert r.json()["clicked"] is False


def test_takeover_hold_refuses_ai_hands_until_handed_back(client, monkeypatch) -> None:
    """#1230: 接管 locks the page for the teacher; the AI's /act is refused; 交还 AI unlocks."""

    async def snapshot(self):
        return '- heading "Example Domain" [ref=e1]'

    async def tabs(self, action, index):
        return []

    monkeypatch.setattr(_FakePage, "snapshot", snapshot, raising=False)
    monkeypatch.setattr(_FakePage, "tabs", tabs, raising=False)
    monkeypatch.setattr(_FakePage, "take_dialogs", lambda self: [], raising=False)
    monkeypatch.setattr(_FakePage, "take_password_refs", lambda self: [], raising=False)
    owner = _headers(client, "member-a")
    outsider = _headers(client, "member-b")
    opened = _invoke(client, owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session_id = opened.json()["result"]["session_id"]

    acted = _invoke(client, owner, "sandbox_browser_snapshot", {"session_id": session_id})
    assert acted.status_code == 200, acted.text
    meta = client.get(f"/v1/sandbox/sessions/{session_id}", headers=owner).json()
    assert meta["ai_acting"] is True and meta["human_hold"] is False

    hold = f"/v1/sandbox/sessions/{session_id}/hold"
    assert client.post(hold, headers=outsider, json={"hold": True}).status_code == 403
    held = client.post(hold, headers=owner, json={"hold": True})
    assert held.status_code == 200, held.text
    assert held.json()["human_hold"] is True and held.json()["ai_acting"] is False

    refused = _invoke(client, owner, "sandbox_browser_snapshot", {"session_id": session_id})
    assert refused.status_code >= 400
    assert refused.json()["detail"]["code"] == "sandbox.human_took_over"
    # The teacher's own clicks still go through while held.
    clicked = client.post(
        f"/v1/sandbox/sessions/{session_id}/input",
        headers={**owner, "Accept": "application/json"},
        json={"click_x": 10, "click_y": 10},
    )
    assert clicked.status_code == 200 and clicked.json()["clicked"] is True

    back = client.post(hold, headers=owner, json={"hold": False})
    assert back.json()["human_hold"] is False
    assert _invoke(client, owner, "sandbox_browser_snapshot", {"session_id": session_id}).status_code == 200


def test_sidecar_hold_route_answers_409_on_act(client) -> None:
    """#1230: the sidecar's own HTTP surface — held page, /act answers 409."""
    from sandbox_worker.app import app as sidecar_app

    owner = _headers(client, "member-a")
    opened = _invoke(client, owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session_id = opened.json()["result"]["session_id"]
    who = {"school_id": "school-a", "membership_id": "member-a"}
    side = TestClient(sidecar_app)
    base = f"/v1/internal/sessions/{session_id}"
    assert side.post(base + "/hold", json={**who, "hold": True}).json()["human_hold"] is True
    refused = side.post(base + "/act", json={**who, "action": "snapshot"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "sandbox.human_took_over"
    other = side.post(base + "/hold", json={**who, "membership_id": "member-b", "hold": False})
    assert other.status_code == 403


def test_pane_drag_goes_press_move_release_to_the_page(client, monkeypatch) -> None:
    """#1236: a drag on the pane reaches the page as press → moves → release (slider checks)."""
    moves: list[tuple[str, int, int]] = []
    shots: list[int] = []

    async def drag(self, phase: str, x: int, y: int):
        moves.append((phase, x, y))

    real_shot = _FakePage.screenshot_png

    async def screenshot_png(self):
        shots.append(1)
        return await real_shot(self)

    monkeypatch.setattr(_FakePage, "drag", drag, raising=False)
    monkeypatch.setattr(_FakePage, "screenshot_png", screenshot_png)
    owner = _headers(client, "member-a")
    opened = _invoke(client, owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session_id = opened.json()["result"]["session_id"]
    path = f"/v1/sandbox/sessions/{session_id}/input"
    shots.clear()
    for phase, x in (("down", 100), ("move", 160), ("move", 220), ("up", 240)):
        r = client.post(
            path,
            headers={**owner, "Accept": "application/json"},
            json={"drag": phase, "click_x": x, "click_y": 300},
        )
        assert r.status_code == 200, r.text
    assert moves == [("down", 100, 300), ("move", 160, 300), ("move", 220, 300), ("up", 240, 300)]
    assert len(shots) == 1  # only the release re-syncs the page picture
    assert r.json()["clicked"] is False and r.json()["session_id"] == session_id
    bad = client.post(path, headers=owner, json={"drag": "fling", "click_x": 1, "click_y": 1})
    assert bad.status_code == 400
    outsider = _headers(client, "member-b")
    denied = client.post(path, headers=outsider, json={"drag": "down", "click_x": 1, "click_y": 1})
    assert denied.status_code >= 400 and moves[-1][0] == "up"


def test_direct_tool_invoke_returns_links(client, monkeypatch):
    import ipaddress

    import httpx

    async def fetch(client, url):
        return httpx.Response(200, html='<a href="/next">Next</a>')

    monkeypatch.setattr("pico_orchestrator.web_tools._fetch_once", fetch)
    monkeypatch.setattr(
        "pico_orchestrator.web_guard._resolve_ips", lambda host: [ipaddress.ip_address("93.184.216.34")]
    )
    headers = {**_headers(client, "member-a"), "X-Conversation-Id": "external"}
    response = _invoke(client, headers, "web_fetch", {"url": "https://example.com/"})
    assert response.status_code == 200
    assert response.json()["result"]["links"] == [{"title": "Next", "url": "https://example.com/next"}]
