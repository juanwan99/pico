"""S2-B2 sandbox sidecar: stronger isolate, human-in-loop, egress deny."""

from __future__ import annotations

import asyncio
import inspect
import multiprocessing
import os
import re
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
sys.path.insert(0, str(ROOT / "services" / "api"))

os.environ.setdefault("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")

import sandbox_worker.runtime as runtime_module
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.sandbox_s2 import PNG_MAGIC, RASTER_HEIGHT, RASTER_WIDTH, encode_rgb_png
from pico_orchestrator.sandbox_view import LOGIN_COPY, render_session_view_html
from pico_orchestrator.tools_builtin import build_default_gateway
from pico_orchestrator.web_guard import parse_public_http_url
from sandbox_worker.browser import ENGINE_NAME, VIEWPORT_HEIGHT, VIEWPORT_WIDTH
from sandbox_worker.ports import SANDBOX_DEFAULT_PORT, assert_listen_port
from sandbox_worker.runtime import HUMAN_LOGIN_COPY, RUNTIME


@dataclass
class P:
    school_id: str
    membership_id: str
    scopes: list[str]


class MemoryArtifactStore:
    def __init__(self, *, run_id: str | None = None) -> None:
        self.rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._run_id = run_id
        self._task_id = "task-s1"

    def _rows(self, principal: P) -> list[dict[str, Any]]:
        return self.rows.setdefault((principal.school_id, principal.membership_id), [])

    async def write(
        self,
        principal: P,
        *,
        title: str,
        content: str | bytes,
        kind: str,
    ) -> dict[str, Any]:
        import base64

        if isinstance(content, bytes):
            row = {
                "artifact_id": f"art-{sum(map(len, self.rows.values())) + 1}",
                "title": title,
                "content": None,
                "content_base64": base64.b64encode(content).decode("ascii"),
                "kind": kind,
                "run_id": self._run_id,
                "task_id": self._task_id,
                "size": len(content),
                "byte_size": len(content),
                "content_encoding": "base64",
            }
        else:
            body = content
            row = {
                "artifact_id": f"art-{sum(map(len, self.rows.values())) + 1}",
                "title": title,
                "content": body,
                "kind": kind,
                "run_id": self._run_id,
                "task_id": self._task_id,
                "size": len(body.encode("utf-8")),
                "byte_size": len(body.encode("utf-8")),
                "content_encoding": "utf8",
            }
        self._rows(principal).append(row)
        return {k: v for k, v in row.items() if k not in {"content", "content_base64"}}

    async def read(
        self,
        principal: P,
        *,
        artifact_id: str | None,
        title: str | None,
    ) -> dict[str, Any] | None:
        for row in reversed(self._rows(principal)):
            if artifact_id and row["artifact_id"] == artifact_id:
                return row
            if not artifact_id and title and row["title"] == title:
                return row
        return None

    async def list(self, principal: P, *, limit: int) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in row.items() if k not in {"content", "content_base64"}}
            for row in list(reversed(self._rows(principal)))[:limit]
        ]



def _png_wh(png: bytes) -> tuple[int, int]:
    return struct.unpack(">II", png[16:24])


def _viewport_png(tag: int) -> bytes:
    """Contract stand-in: desktop viewport, NOT the S2 720×400 HTML raster."""
    r = (40 + tag * 17) % 200
    g = (80 + tag * 9) % 200
    b = (120 + tag * 3) % 200
    rgb = bytes((r, g, b)) * (VIEWPORT_WIDTH * VIEWPORT_HEIGHT)
    return encode_rgb_png(
        VIEWPORT_WIDTH, VIEWPORT_HEIGHT, rgb, text_chunks={"b2": f"viewport-{tag}"}
    )


class FakeChromiumPage:
    """In-process DOM stand-in for gateway/isolation tests.

    Production open uses Playwright Chromium (see sandbox_worker.browser).
    Click on example.com navigates — the old banner raster never changed URL.
    """

    def __init__(self, url: str) -> None:
        parse_public_http_url(url)
        self._url = url
        self._title = "Example Domain"
        self._h1 = "Example Domain"
        self._tag = 1
        self._typed = ""
        self.closed = False

    @property
    def url(self) -> str:
        return self._url

    async def title(self) -> str:
        return self._title

    async def h1(self) -> str:
        return self._h1

    async def screenshot_png(self) -> bytes:
        return _viewport_png(self._tag)

    async def click(self, x: int, y: int) -> None:
        _ = (x, y)
        if "example.com" in self._url:
            self._url = "https://www.iana.org/help/example-domains"
            self._title = "Example Domains"
            self._h1 = "Example domains"
            self._tag += 1

    async def type_text(self, text: str, *, password: bool) -> None:
        if not password:
            self._typed = text
            self._tag += 1
        else:
            self._tag += 1

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
async def embedded_runtime(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PICO_SANDBOX_URL", "embedded")

    async def fake_open(url: str, **_kw) -> FakeChromiumPage:
        return FakeChromiumPage(url)

    monkeypatch.setattr(RUNTIME, "_open_browser", fake_open)
    RUNTIME._sessions.clear()
    yield RUNTIME
    for sid in list(RUNTIME._sessions):
        await RUNTIME.destroy(sid)
    RUNTIME._sessions.clear()


@pytest.mark.asyncio
async def test_browser_open_public_page_and_view_copy(embedded_runtime) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(
        owner, "sandbox_browser_open", {"url": "https://example.com/"}
    )
    assert opened["ok"] is True
    assert opened["session_id"].startswith("sbox_")
    assert opened["title"] == "Example Domain"
    assert opened["engine"] == ENGINE_NAME
    assert HUMAN_LOGIN_COPY in opened["human_copy"]
    assert "可以直接在画面里操作" in opened["message"]
    assert opened["view_path"].startswith("/v1/sandbox/sessions/")
    shot = await gw.invoke(
        owner, "sandbox_browser_screenshot", {"session_id": opened["session_id"]}
    )
    assert shot["mime"] == "image/png"
    assert "session_ttl_seconds" not in shot
    sess = embedded_runtime.get(opened["session_id"])
    assert sess is not None
    assert sess.screenshot_png.startswith(PNG_MAGIC)
    width, height = _png_wh(sess.screenshot_png)
    assert (width, height) == (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)
    assert (width, height) != (RASTER_WIDTH, RASTER_HEIGHT)
    html = render_session_view_html(
        session_id=opened["session_id"],
        screenshot_path="/shot",
        page_url=opened["url"],
        workspace_id=opened["workspace_id"],
        input_path="/input",
    )
    assert LOGIN_COPY in html
    assert "可以直接在画面里操作" in html


@pytest.mark.parametrize("fields", [{}, {"session_ttl_seconds": 0}, {"session_ttl_seconds": -1}])
async def test_browser_open_rejects_missing_or_nonpositive_ttl(fields) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    with (
        patch(
            "pico_orchestrator.tools_builtin.sidecar_json",
            return_value={"ok": True, "session_id": "sbox_test", **fields},
        ),
        patch("pico_orchestrator.tools_builtin.emit_sandbox_usage") as emit,
        pytest.raises(ToolError) as exc,
    ):
        await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    assert exc.value.code == "sandbox.unavailable"
    emit.assert_awaited_once()
    assert emit.await_args.kwargs["ok"] is False
    assert emit.await_args.kwargs["extra"]["error_code"] == exc.value.code


def _check_browser_lifetime(ttl: int) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    url = "https://example.com/"
    with (
        patch.object(RUNTIME, "_open_browser", return_value=FakeChromiumPage(url)),
        patch("pico_orchestrator.tools_builtin.emit_sandbox_usage"),
    ):
        opened = asyncio.run(gw.invoke(owner, "sandbox_browser_open", {"url": url}))
    assert opened["session_ttl_seconds"] == ttl
    assert f"一轮结束后会话仍保留，闲置超过 {ttl} 秒后关闭" in opened["message"]


@pytest.mark.parametrize("ttl", [17, 41])
def test_browser_open_reports_configured_session_lifetime(ttl, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PICO_SANDBOX_TTL_S", str(ttl))
    monkeypatch.setenv("PICO_SANDBOX_URL", "embedded")
    monkeypatch.setenv("PICO_SANDBOX_DISK", str(tmp_path))
    # The worker reads its environment at import time.
    worker = multiprocessing.get_context("spawn").Process(target=_check_browser_lifetime, args=(ttl,))
    worker.start()
    worker.join()
    assert worker.exitcode == 0


@pytest.mark.asyncio
async def test_expired_browser_session_stays_closed_for_next_round(embedded_runtime) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session = embedded_runtime.get(opened["session_id"])
    assert session is not None
    session.last_used = time.time() - runtime_module.SESSION_TTL_S - 1

    await embedded_runtime._purge()

    assert embedded_runtime.get(opened["session_id"]) is None
    with pytest.raises(ToolError) as exc:
        await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert exc.value.code == "sandbox.session_not_found"


@pytest.mark.parametrize("member", ["member-a", "member-b"])
async def test_worker_metadata_purges_expired_desk_before_owner_lookup(
    embedded_runtime, monkeypatch, member
) -> None:
    import httpx
    from sandbox_worker.app import app

    monkeypatch.delenv("PICO_SANDBOX_TOKEN", raising=False)
    opened = await embedded_runtime.open_files_desk(
        school_id="school-a", membership_id="member-a", run_id=None
    )
    session = embedded_runtime.get(opened["session_id"])
    assert session is not None
    session.last_used = time.time() - runtime_module.SESSION_TTL_S - 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
    ) as client:
        response = await client.get(
            f"/v1/internal/sessions/{session.session_id}",
            params={"school_id": "school-a", "membership_id": member},
        )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "sandbox.session_not_found"
    assert embedded_runtime.get(session.session_id) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("1-登录成功", ["1-登录成功.png", "1-登录成功-2.png"]),
        ("1-登录成功.png", ["1-登录成功.png", "1-登录成功-2.png"]),
        ("1-/登录\\成功\x00\x1f", ["1-登录成功.png", "1-登录成功-2.png"]),
        ("长" * 128, ["长" * 124 + ".png", "长" * 122 + "-2.png"]),
    ],
)
async def test_browser_screenshot_can_name_artifacts_and_avoid_duplicates(
    embedded_runtime, name, expected, monkeypatch
) -> None:
    store = MemoryArtifactStore(run_id="run-b2")
    gw = build_default_gateway(store)
    owner = P("school-a", "member-a", ["ai:run"])

    async def chinese_page_title(self):
        return "登录 页面"

    monkeypatch.setattr(FakeChromiumPage, "title", chinese_page_title)
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    list_titles = AsyncMock(wraps=store.list)
    read = AsyncMock(side_effect=AssertionError("screenshot naming must only list metadata"))
    monkeypatch.setattr(store, "list", list_titles)
    monkeypatch.setattr(store, "read", read)
    for gateway, title in zip((gw, build_default_gateway(store)), expected, strict=True):
        result = await gateway.invoke(owner, "sandbox_browser_screenshot", {"name": name})
        assert result["screenshot"]["title"] == title
    # Two calls can pick names concurrently, including across gateway instances.
    write = store.write

    async def yield_before_write(principal, **kwargs):
        await asyncio.sleep(0)
        return await write(principal, **kwargs)

    monkeypatch.setattr(store, "write", yield_before_write)
    results = await asyncio.gather(
        gw.invoke(owner, "sandbox_browser_screenshot", {}),
        build_default_gateway(store).invoke(owner, "sandbox_browser_screenshot", {}),
    )
    assert [row["title"] for row in store.rows[("school-a", "member-a")]] == [
        *expected,
        "登录 页面-1.png",
        "登录 页面-2.png",
    ]
    assert {result["screenshot"]["title"] for result in results} == {
        "登录 页面-1.png", "登录 页面-2.png",
    }
    assert list_titles.await_count == 4
    read.assert_not_awaited()


async def test_screenshot_numbering_queries_only_metadata_with_500_files(
    embedded_runtime,
) -> None:
    from app.artifact_store import LedgerArtifactStore, encode_artifact_payload
    from app.db import ArtifactRow, Base, TaskRow
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    owner = P("school-a", "member-a", ["ai:run"])
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = LedgerArtifactStore(factory, task_id="task-b2")
    png = _viewport_png(1)
    inline, encoding, size, digest = encode_artifact_payload(png)
    queries: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_artifact_select(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("SELECT") and "FROM artifacts" in statement:
            queries.append(statement)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            task = TaskRow(
                id="task-b2", school_id=owner.school_id, membership_id=owner.membership_id
            )
            task.artifacts = [
                ArtifactRow(
                    kind="image",
                    title=f"Example Domain-{n}.png",
                    inline=inline,
                    content_encoding=encoding,
                    byte_size=size if n == 1 else 0,
                    content_sha256=digest if n == 1 else "",
                )
                for n in range(1, 501)
            ]
            session.add(task)

        rows = await store.list(owner, limit=500)
        assert len(rows) == 500
        assert len(queries) == 1
        assert "artifacts.inline" not in queries[0]
        assert all("content" not in row and "content_base64" not in row for row in rows)
        by_title = {row["title"]: row for row in rows}
        current = by_title["Example Domain-1.png"]
        assert current["size"] == current["byte_size"] == size
        assert current["content_sha256"] == digest
        legacy = by_title["Example Domain-500.png"]
        assert legacy["size"] == legacy["byte_size"] == 0
        assert legacy["content_sha256"] == ""

        gateway = build_default_gateway(store)
        await gateway.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
        queries.clear()
        result = await gateway.invoke(owner, "sandbox_browser_screenshot", {})
        assert result["screenshot"]["title"] == "Example Domain-501.png"
        assert len(queries) == 1
        assert "artifacts.inline" not in queries[0]

        original = await store.read(owner, artifact_id=legacy["artifact_id"], title=None)
        assert original is not None
        assert original["content_base64"] == inline
        assert original["size"] == original["byte_size"] == size
        assert original["content_sha256"] == digest
    finally:
        await engine.dispose()


async def test_browser_screenshot_reports_artifact_write_failure(
    embedded_runtime, monkeypatch, caplog
) -> None:
    store = MemoryArtifactStore(run_id="run-b2")
    gw = build_default_gateway(store)
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    monkeypatch.setattr(store, "write", AsyncMock(side_effect=RuntimeError("ledger write failed")))
    result = await gw.invoke(owner, "sandbox_browser_screenshot", {"name": "登录"})
    assert result["image_png_base64"]
    assert result["note"] == "截图没存进老师文件。"
    assert "screenshot" not in result
    assert "ledger write failed" in caplog.text


@pytest.mark.asyncio
async def test_browser_open_denies_loopback_18765(embedded_runtime) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    with pytest.raises(ToolError) as denied:
        await gw.invoke(
            owner,
            "sandbox_browser_open",
            {"url": "http://127.0.0.1:18765/health"},
        )
    assert denied.value.code == "web.denied"


@pytest.mark.asyncio
async def test_browser_open_denies_intranet_and_metadata(embedded_runtime) -> None:
    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    for url in (
        "http://10.1.2.3/",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/",
        "https://pico.aivia.asia/login",
    ):
        with pytest.raises(ToolError) as denied:
            await gw.invoke(owner, "sandbox_browser_open", {"url": url})
        assert denied.value.code == "web.denied"


@pytest.mark.asyncio
async def test_browser_cross_account_denied(embedded_runtime) -> None:
    store = MemoryArtifactStore(run_id="run-b2")
    gw = build_default_gateway(store)
    owner = P("school-a", "member-a", ["ai:run"])
    outsider = P("school-a", "member-b", ["ai:run"])
    opened = await gw.invoke(
        owner, "sandbox_browser_open", {"url": "https://example.com/"}
    )
    with pytest.raises(ToolError) as denied:
        await gw.invoke(
            outsider,
            "sandbox_browser_screenshot",
            {"session_id": opened["session_id"]},
        )
    # AI tools always use the caller's own desk (#1233): the outsider has none.
    assert denied.value.code == "sandbox.session_not_found"


@pytest.mark.asyncio
async def test_password_input_not_echoed(embedded_runtime) -> None:
    owner_sess = await embedded_runtime.open_session(
        school_id="school-a",
        membership_id="member-a",
        run_id="run-b2",
        url="https://example.com/",
    )
    sess = embedded_runtime.require_owner(
        owner_sess["session_id"], school_id="school-a", membership_id="member-a"
    )
    out = await embedded_runtime.apply_input(
        sess, text="super-secret-pass", password=True, field="password"
    )
    blob = str(out)
    assert "super-secret-pass" not in blob
    assert out.get("password") is None
    assert "••••" not in str(out.get("message") or "") or "super-secret-pass" not in blob


@pytest.mark.asyncio
async def test_browser_usage_emit_kind_sandbox_no_money(embedded_runtime) -> None:
    captured: list[dict] = []

    async def fake_record(**kwargs):
        captured.append(kwargs)

    gw = build_default_gateway(MemoryArtifactStore(run_id="run-b2"))
    owner = P("school-a", "member-a", ["ai:run"])
    with patch("app.usage_ledger.record_usage_event", fake_record):
        await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    rows = [row for row in captured if row.get("kind") == "sandbox"]
    assert rows
    for row in rows:
        assert row.get("source") == "sandbox"
        extra = row.get("extra") or {}
        assert "duration_ms" in extra
        assert extra.get("workspace_id") or extra.get("session_id")
        joined = " ".join(extra.keys()).lower()
        for banned in ("price", "currency", "cost", "charge", "billing", "amount"):
            assert banned not in joined


def test_worker_refuses_product_ports() -> None:
    with pytest.raises(RuntimeError):
        assert_listen_port(8080)
    with pytest.raises(RuntimeError):
        assert_listen_port(18088)
    with pytest.raises(RuntimeError):
        assert_listen_port(18765)
    assert assert_listen_port(SANDBOX_DEFAULT_PORT) == 18767


def test_worker_source_does_not_bind_product_ports() -> None:
    import sandbox_worker.__main__ as mainmod
    import sandbox_worker.app as appmod
    import sandbox_worker.ports as portsmod

    src = inspect.getsource(mainmod) + inspect.getsource(appmod)
    assert "8080" not in src
    assert "18088" not in src
    # ports module names them only to refuse them
    assert "8080" in inspect.getsource(portsmod)
    assert "assert_listen_port" in inspect.getsource(portsmod)


def test_compose_sidecar_is_unprivileged_and_not_on_product_ports() -> None:
    for rel in (
        "docker-compose.host.yml",
        "docker-compose.yml",
        "docker-compose.product.yml",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "pico-sandbox:" in text
        block = _service_block(text, "pico-sandbox")
        assert "privileged: true" not in block
        assert "cap_drop:" in block
        assert "ALL" in block
        assert "no-new-privileges:true" in block
        assert 'user: "65532:65532"' in block
        assert not re.search(r'["\']8080:', block)
        assert not re.search(r'["\']18088:', block)
        assert "18767" in block
        assert "network_mode: host" not in block
        assert "/dev/shm" in block
        assert "PICO_SANDBOX_PROFILE_ROOT" in block
        assert "/tmp/pico-sandbox" in block
    host = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    assert "PICO_SANDBOX_URL: http://127.0.0.1:18767" in host
    libre = _service_block(host, "librechat")
    sandbox = _service_block(host, "pico-sandbox")
    assert sandbox != libre
    assert "18088" in libre  # product UI stays on LibreChat
    assert "18088" not in sandbox


def _service_block(text: str, name: str) -> str:
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.startswith(f"  {name}:"):
            start = i
            break
    if start is None:
        raise AssertionError(f"missing service {name}")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if (
            lines[j].startswith("  ")
            and not lines[j].startswith("    ")
            and lines[j].rstrip().endswith(":")
        ):
            end = j
            break
    return "\n".join(lines[start:end])


@pytest.mark.asyncio
async def test_click_navigates_changes_url_and_screenshot(embedded_runtime) -> None:
    opened = await embedded_runtime.open_session(
        school_id="school-a",
        membership_id="member-a",
        run_id="run-b2",
        url="https://example.com/",
    )
    sess = embedded_runtime.require_owner(
        opened["session_id"], school_id="school-a", membership_id="member-a"
    )
    before_url = sess.url
    before_png = sess.screenshot_png
    before_wh = _png_wh(before_png)
    out = await embedded_runtime.apply_input(sess, click_x=24, click_y=24)
    assert out["clicked"] is True
    assert "iana.org" in sess.url
    assert sess.url != before_url
    assert sess.title != "Example Domain"
    assert sess.screenshot_png != before_png
    assert _png_wh(sess.screenshot_png) == before_wh
    assert "已把点击/输入送进隔离浏览器" not in str(out.get("message") or "")
    assert "Chromium" in str(out.get("message") or "")


@pytest.mark.asyncio
async def test_visible_type_changes_screenshot_password_does_not_echo(
    embedded_runtime,
) -> None:
    opened = await embedded_runtime.open_session(
        school_id="school-a",
        membership_id="member-a",
        run_id="run-b2",
        url="https://example.com/",
    )
    sess = embedded_runtime.require_owner(
        opened["session_id"], school_id="school-a", membership_id="member-a"
    )
    before = sess.screenshot_png
    out = await embedded_runtime.apply_input(sess, text="hello-box")
    assert out["typed"] is True
    assert "hello-box" not in str(out.get("message") or "")
    assert sess.screenshot_png != before


def test_synthetic_banner_path_gone() -> None:
    """Old httpx + _screen_html + raster_html_to_png B2 path must not exist."""
    worker = ROOT / "services" / "sandbox_worker"
    blob = ""
    for path in worker.rglob("*.py"):
        blob += path.read_text(encoding="utf-8") + "\n"
    assert "pico-b2-banner" not in blob
    assert "_screen_html" not in blob
    assert "raster_html_to_png" not in blob
    assert "已把点击/输入送进隔离浏览器" not in blob
    assert "playwright" in blob.lower()
    assert "chromium" in blob.lower()
    runtime_src = (worker / "runtime.py").read_text(encoding="utf-8")
    assert "open_chromium" in runtime_src
    docs = (ROOT / "docs" / "SANDBOX-S2.md").read_text(encoding="utf-8")
    assert "当前默认用用户态抓取" not in docs
    assert "Playwright" in docs or "Chromium" in docs


def test_dockerfile_installs_chromium_not_host_chrome() -> None:
    df = (ROOT / "services" / "sandbox_worker" / "Dockerfile").read_text(encoding="utf-8")
    assert "playwright" in df.lower()
    assert "chromium" in df.lower()
    assert "8080" not in df
    assert "18088" not in df
    assert "PLAYWRIGHT_BROWSERS_PATH" in df
    assert "/tmp/pico-sandbox-profiles" in df
    assert "playwright install" in df.lower() or "chromium" in df.lower()


def test_sandbox_dockerfile_deps_stage_excludes_app_code_and_workspace_uses_it() -> None:
    """pico#1858: editing services/ must not change the image pi_workspace's
    Dockerfile FROMs — that image never reads /app/services (it is rm -rf'd
    there) but a whole-tree COPY ahead of it would bust the apt/pip/Node/Pi
    layers on every deploy. The deps stage must stay free of any such COPY,
    and pi_workspace (and docker-compose.host.yml's build args for it) must
    point at the deps stage's tag, not the final pico-sandbox image."""
    df = (ROOT / "services" / "sandbox_worker" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM [^\n]+ AS deps$", df, re.MULTILINE), "missing a `deps` build stage"
    deps_body, marker, final_body = df.partition("FROM deps AS final")
    assert marker, "final stage must FROM the `deps` stage by name"
    copy_services_re = re.compile(r"^COPY\s+(--\S+\s+)*services /app/services\s*$", re.MULTILINE)
    assert not copy_services_re.search(deps_body), "deps stage must not COPY the whole services/ tree"
    assert copy_services_re.search(final_body), "final stage must still ship app code via COPY services"

    ws_df = (ROOT / "services" / "pi_workspace" / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG BASE=pico-sandbox-deps:v13" in ws_df
    assert "ARG BASE=pico-sandbox:v13" not in ws_df

    host = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    assert "pico-sandbox-deps" in host
    deps_block = _service_block(host, "pico-sandbox-deps")
    assert "target: deps" in deps_block
    # A provenance attestation carries build timestamps: with it the tag's digest
    # changed on every ship and all of pi_workspace's RUN layers were rebuilt.
    assert re.search(r"^\s+provenance: false$", deps_block, re.MULTILINE), "deps image digest must be stable"
    assert "profiles:" in deps_block and "build-only" in deps_block
    ws_block = _service_block(host, "pi-workspace")
    assert "pico-sandbox-deps:v13" in ws_block


def test_s2_raster_of_banner_is_not_b2_viewport() -> None:
    """If B2 still re-rastered a subtitle banner, IHDR would be 720×400 — must fail."""
    from pico_orchestrator.sandbox_s2 import raster_html_to_png

    fake = raster_html_to_png(
        "<!DOCTYPE html><html><body>"
        "<div id='pico-b2-banner'>这是你的隔离浏览器，可以直接在画面里操作</div>"
        "<p>url: https://example.com/</p><h1>Example Domain</h1></body></html>"
    )
    assert fake.startswith(PNG_MAGIC)
    assert _png_wh(fake) == (RASTER_WIDTH, RASTER_HEIGHT)
    assert _png_wh(fake) != (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)


@pytest.mark.asyncio
async def test_chromium_click_and_type_act_on_dom() -> None:
    """Real Playwright page: click changes URL/title; type fills an input."""
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright
    from sandbox_worker.browser import CHROMIUM_ARGS

    try:
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(headless=True, args=list(CHROMIUM_ARGS))
    except Exception as exc:  # noqa: BLE001 — environment may lack browser bits
        pytest.skip(f"Chromium unavailable: {exc}")
    page = await browser.new_page(
        viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT}
    )
    try:
        await page.set_content(
            """<!DOCTYPE html>
            <html><head><title>Before</title></head>
            <body style="margin:0;font-family:sans-serif">
              <a id="go" href="#after"
                 style="display:block;width:160px;height:48px;line-height:48px">Go</a>
              <h1>Before</h1>
              <input id="box" style="width:200px;height:32px"/>
              <script>
                window.addEventListener('hashchange', () => {
                  document.title = 'After';
                  document.querySelector('h1').textContent = 'After';
                });
              </script>
            </body></html>"""
        )
        before = await page.screenshot(type="png")
        assert bytes(before).startswith(PNG_MAGIC)
        assert _png_wh(bytes(before)) == (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)
        box = await page.locator("#go").bounding_box()
        assert box is not None
        await page.mouse.click(box["x"] + 8, box["y"] + 8)
        await page.wait_for_function("document.title === 'After'")
        assert await page.title() == "After"
        assert "#after" in page.url
        after_click = await page.screenshot(type="png")
        assert bytes(after_click) != bytes(before)
        await page.locator("#box").click()
        await page.keyboard.type("visible-token")
        assert await page.locator("#box").input_value() == "visible-token"
        after_type = await page.screenshot(type="png")
        assert bytes(after_type) != bytes(after_click)
        assert "visible-token" not in str(after_type[:80])
    finally:
        await browser.close()
        await pw.stop()
