"""AI hands on the B2 pane (#1207 · #1206 step 2): act by snapshot ref.

Upstream = Playwright aria snapshot (`aria_snapshot(mode="ai")`) + `aria-ref=` selector
+ `storage_state` for the teacher's saved login. Pico only wires the gateway tool →
sidecar → page. Humans keep password / captcha typing and payment; the AI may
click login and submit (owner 2026-10-11 09:17「简单、有效」).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
sys.path.insert(0, str(ROOT / "services" / "api"))

os.environ.setdefault("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")

from pico_orchestrator.gateway import ToolError
from pico_orchestrator.sandbox_s2 import encode_rgb_png
from pico_orchestrator.sandbox_session_event import (
    mask_url_query,
    public_tool_args,
    public_tool_result,
    sandbox_session_payload,
)
from pico_orchestrator.sandbox_sidecar import sidecar_json
from pico_orchestrator.tools_builtin import build_default_gateway
from pico_orchestrator.web_guard import parse_public_http_url
from sandbox_worker.browser import (
    HUMAN_REQUIRED_CODE,
    PNG_MAGIC,
    SECRET_MASK,
    SNAPSHOT_MAX_CHARS,
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
    is_handoff_control,
    mask_secret_values,
    mask_typed_box_values,
    read_login_state,
)
from sandbox_worker.runtime import CURRENT_SESSION, LOGIN_FILE, RUNTIME, SESSION_TTL_S

HANDS = (
    "sandbox_browser_snapshot",
    "sandbox_browser_navigate",
    "sandbox_browser_click",
    "sandbox_browser_type",
    "sandbox_browser_select_option",
    "sandbox_browser_press_key",
    "sandbox_browser_wait_for",
)


@dataclass
class P:
    school_id: str
    membership_id: str
    scopes: list[str]
    subject: str = "user"
    role: str = "teacher"


class MemoryArtifactStore:
    def __init__(self, *, run_id: str | None = None) -> None:
        self._run_id = run_id
        self._rows: list[dict[str, Any]] = []

    async def write(self, principal: P, *, title: str, content: bytes, kind: str = "file", **_: Any):
        row = {
            "artifact_id": f"art_{len(self._rows) + 1}",
            "title": title,
            "kind": kind,
            "run_id": self._run_id,
        }
        self._rows.append({**row, "content": content})
        return row

    async def read(self, principal: P, artifact_id: str, title: str | None = None):
        for row in self._rows:
            if row["artifact_id"] == artifact_id:
                raw = row["content"]
                if isinstance(raw, str):
                    return row
                return {**row, "content": None, "content_base64": base64.b64encode(raw).decode()}
        return None

    async def list(self, principal: P, *, limit: int):
        return self._rows[::-1][:limit]

    async def list_run_titles(
        self, principal: P, *, run_id: str, exclude_kinds: Collection[str] = ()
    ) -> dict[str, str]:
        titles: dict[str, str] = {}
        for row in reversed(self._rows):
            if row["run_id"] == run_id and row["kind"] not in exclude_kinds:
                titles.setdefault(row["title"], row["artifact_id"])
        return titles


def _png() -> bytes:
    rgb = bytes((200, 200, 200)) * (VIEWPORT_WIDTH * VIEWPORT_HEIGHT)
    return encode_rgb_png(VIEWPORT_WIDTH, VIEWPORT_HEIGHT, rgb)


class FakeFormPage:
    """Stand-in for PlaywrightPage with the BrowserHands surface.

    Refs: e1 name box · e2 password box · e3 captcha box · e4 pizza
    select · e5 login button · e6 next link · e7 submit button · e8 pay.
    """

    def __init__(self, url: str, login_state: dict[str, Any] | None = None) -> None:
        parse_public_http_url(url)
        self._url = url
        self.login_state = login_state
        self.logged_in = bool(login_state)
        self.fields: dict[str, str] = {"e1": "", "e2": "hunter2", "e3": ""}
        self.selected = "small"
        self.keys: list[str] = []
        self.waited: list[tuple[str, str, float]] = []
        self.closed = False
        self.dialogs: list[str] = []
        self.password_refs: list[str] = []
        self.second_tab = ""
        self.tab_calls: list[tuple[str, int]] = []
        self.hovered: list[str] = []
        self.uploaded: list[tuple[str, str, bytes]] = []
        self.page_files: list[tuple[str, str, bytes]] = []
        self.page_fn_calls: list[tuple[str, list[Any]]] = []
        self.rate_limited = False

    @property
    def url(self) -> str:
        return self._url

    async def title(self) -> str:
        return "Form"

    async def h1(self) -> str:
        return "报名"

    async def describe_inputs(self) -> dict[str, bool]:
        return {"has_text_input": True, "has_password_input": True}

    async def screenshot_png(self) -> bytes:
        return _png()

    async def click(self, x: int, y: int) -> None:
        _ = (x, y)

    async def type_text(self, text: str, *, password: bool) -> None:
        _ = (text, password)

    async def close(self) -> None:
        self.closed = True

    # ---- hands ----
    def _info(self, ref: str) -> dict[str, Any]:
        table = {
            "e1": {"tag": "INPUT", "type": "text", "name": "name"},
            "e2": {"tag": "INPUT", "type": "password", "name": "pwd"},
            "e3": {"tag": "INPUT", "type": "text", "name": "code", "placeholder": "请输入验证码"},
            "e4": {"tag": "SELECT", "type": "select-one"},
            "e5": {"tag": "BUTTON", "type": "submit", "text": "登录", "in_login_form": True},
            "e6": {"tag": "A", "text": "下一页"},
            "e7": {"tag": "INPUT", "type": "submit", "value": "提交报名"},
            "e8": {"tag": "BUTTON", "type": "button", "text": "立即支付"},
        }
        import re

        if not re.fullmatch(r"(?:f\d+)?e\d+", ref):
            raise ToolError("tool.invalid_arguments", "ref 必须是快照里的编号")
        if ref not in table:
            raise ToolError("sandbox.ref_stale", "这个编号在当前页面上找不到")
        return table[ref]

    async def snapshot(self) -> str:
        raw = (
            f'- textbox "姓名" [ref=e1]: {self.fields["e1"]}\n'
            f'- textbox "密码" [ref=e2]: {self.fields["e2"]}\n'
            f'- textbox "验证码" [ref=e3]: {self.fields["e3"]}\n'
            f'- combobox "披萨" [ref=e4]: {self.selected}\n'
            '- button "登录" [ref=e5]\n'
            '- link "下一页" [ref=e6]\n'
            '- button "提交报名" [ref=e7]\n'
        )
        return mask_secret_values(raw, [self.fields["e2"]])

    async def navigate(self, url: str) -> None:
        parse_public_http_url(url)
        self._url = url

    def take_dialogs(self) -> list[str]:
        out, self.dialogs = self.dialogs, []
        return out

    def take_password_refs(self) -> list[str]:
        out, self.password_refs = self.password_refs, []
        return out

    def _fill(self, ref: str, value: str) -> None:
        self.fields[ref] = value
        if self._info(ref)["type"] == "password":
            self.password_refs.append(ref)

    async def tabs(self, action: str, index: int) -> list[dict[str, Any]]:
        self.tab_calls.append((action, index))
        rows = [{"index": 0, "url": self._url, "title": "", "current": True}]
        if self.second_tab:
            rows.append({"index": 1, "url": self.second_tab, "title": "", "current": False})
        return rows

    async def fill_form(self, fields: list[dict[str, Any]]) -> None:
        for field in fields:
            self._info(field["ref"])
            self._fill(field["ref"], str(field["value"]))

    async def upload_files(self, ref: str, files: list[tuple[str, str, bytes]]) -> None:
        self._info(ref)
        self.uploaded.extend(files)

    async def page_file(self, files: list[tuple[str, str, bytes]]) -> dict[str, Any]:
        self.page_files.extend(files)
        return {"handle": "__picoFile", "count": len(files), "names": [n for n, _, _ in files]}

    async def page_fn(self, fn: str, args: list[Any]) -> Any:
        if self.rate_limited:
            raise ToolError("sandbox.rate_limited", "页上出现限流文案「IP访问量过大」，保存/查询/删除已停。不要连打。")
        known = {"saveField", "queryField", "deleteField", "app.saveMaterial"}
        if fn not in known:
            raise ToolError(
                "sandbox.fn_missing",
                f"这一页上没有函数 {fn}（主页面和 iframe 都找过了）。不要猜别的名字。",
            )
        self.page_fn_calls.append((fn, args))
        if fn == "queryField":
            return {"name": "成绩.xlsx", "count": 1}
        if fn == "deleteField":
            return {"name": "", "count": 0}
        return {"name": "成绩.xlsx", "count": 1}

    async def hover_ref(self, ref: str) -> None:
        self._info(ref)
        self.hovered.append(ref)

    async def navigate_back(self) -> None:
        self._url = self._url.rsplit("/", 1)[0]

    async def click_ref(self, ref: str, *, double: bool = False) -> None:
        info = self._info(ref)
        if double:
            self.keys.append("dblclick")
        step = is_handoff_control(info)
        if step:
            from sandbox_worker.browser import human_required

            raise human_required(step)
        if ref == "e6":
            self._url = self._url.rstrip("/") + "/page2"
        if ref == "e5":
            self.logged_in = True
        if ref == "e7":
            self._url = self._url.rstrip("/") + "/done"

    async def save_login(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        cookies = [{"name": "sid", "value": "teacher-session"}] if self.logged_in else []
        path.write_text(json.dumps({"cookies": cookies, "origins": []}), encoding="utf-8")

    async def type_ref(self, ref: str, text: str, *, submit: bool, slowly: bool = False) -> None:
        self._info(ref)
        self._fill(ref, text)
        if submit:
            self.keys.append("Enter")

    async def select_ref(self, ref: str, values: list[str]) -> None:
        self._info(ref)
        self.selected = values[0]

    async def press_key(self, key: str) -> None:
        self.keys.append(key)

    async def wait_for(self, *, text: str, text_gone: str, seconds: float) -> None:
        self.waited.append((text, text_gone, seconds))


@pytest.fixture
async def hands_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("PICO_SANDBOX_URL", "embedded")
    monkeypatch.setenv("PICO_SANDBOX_DISK", str(tmp_path / "disks"))
    pages: list[FakeFormPage] = []

    async def fake_open(url: str, *, login_state: Path | None = None) -> FakeFormPage:
        page = FakeFormPage(url, read_login_state(login_state))
        pages.append(page)
        return page

    monkeypatch.setattr(RUNTIME, "_open_browser", fake_open)
    RUNTIME._sessions.clear()
    yield RUNTIME, pages
    for sid in list(RUNTIME._sessions):
        await RUNTIME.destroy(sid)
    RUNTIME._sessions.clear()


def _gw():
    return build_default_gateway(MemoryArtifactStore(run_id="run-hands"))


# ---------------------------------------------------------------- latches


def test_handoff_latch_is_payment_only() -> None:
    assert is_handoff_control({"value": "立即支付"})
    assert is_handoff_control({"text": "去付款"})
    assert is_handoff_control({"text": "缴费"})
    assert is_handoff_control({"aria_label": "Pay now"})
    assert is_handoff_control({"text": "Checkout"})
    # Login and submit are the AI's to click (owner 2026-10-11 09:17).
    assert is_handoff_control({"text": "登录"}) is None
    assert is_handoff_control({"text": "Sign in"}) is None
    assert is_handoff_control({"text": "提交报名"}) is None
    assert is_handoff_control({"aria_label": "Submit"}) is None
    assert is_handoff_control({"type": "submit", "text": "登录"}) is None
    assert is_handoff_control({"text": "下一步"}) is None


def test_mask_secret_values_hides_password_text() -> None:
    raw = '- textbox "密码" [ref=e2]: hunter2\n- text: hunter2 appears again\n'
    out = mask_secret_values(raw, ["hunter2", ""])
    assert "hunter2" not in out
    assert out.count(SECRET_MASK) == 2
    assert mask_secret_values("plain", []) == "plain"


def test_typed_values_masked_on_box_lines_only() -> None:
    """pico#1320: a code the AI typed does not ride the snapshot into the ledger."""
    raw = (
        '- textbox "短信验证码" [ref=e5]: 677294\n- text: 订单号 677294\n'
        '- textbox "姓名" [ref=e6]: 李\n- textbox [ref=f1e3]: 你好，这是测试邮件\n'
        '- textbox "密码" [ref=e7]:\n  - text: "pw-from-chat"\n- text: pw-from-chat 在正文里\n'
    )
    out = mask_typed_box_values(raw, ["677294", "李", "你好，这是测试邮件", "pw-from-chat"])
    assert '  - text: "' + SECRET_MASK + '"' in out  # value on the box's child line
    assert "- text: pw-from-chat 在正文里" in out
    assert '- textbox "短信验证码" [ref=e5]: ' + SECRET_MASK in out
    assert "- text: 订单号 677294" in out  # page text untouched
    assert "[ref=e6]: 李" in out  # not code-like
    assert "[ref=f1e3]: 你好，这是测试邮件" in out  # mail body stays readable
    assert mask_typed_box_values(raw, []) == raw


def test_public_tool_args_masks_typed_text_and_form_values() -> None:
    typed = {"ref": "e5", "text": "677294", "submit": True}
    out = public_tool_args("sandbox_browser_type", typed)
    assert out == {"ref": "e5", "text": "***", "submit": True}
    assert typed["text"] == "677294"  # the tool still gets the real value
    form = {"fields": [{"ref": "e2", "value": "13800138000"}, {"ref": "e3", "value": "hunter2"}]}
    masked = public_tool_args("sandbox_browser_fill_form", form)
    assert [f["value"] for f in masked["fields"]] == ["***", "***"]
    assert [f["ref"] for f in masked["fields"]] == ["e2", "e3"]
    assert form["fields"][1]["value"] == "hunter2"
    other = {"url": "https://example.com"}
    assert public_tool_args("sandbox_browser_open", other) is other
    assert public_tool_args("sandbox_browser_click", {"ref": "e1"}) == {"ref": "e1"}


def test_public_tool_args_masks_url_query_and_fragment() -> None:
    nav = {"session_id": "sbox_1", "url": "https://mail.example.com/login?token=abc123&u=t701#code=9"}
    out = public_tool_args("sandbox_browser_navigate", nav)
    assert out == {"session_id": "sbox_1", "url": "https://mail.example.com/login?***#***"}
    assert nav["url"].endswith("#code=9")  # the tool still gets the real URL
    opened = public_tool_args("sandbox_browser_open", {"url": "https://a.cn/x?sid=1"})
    assert opened["url"] == "https://a.cn/x?***"
    assert mask_url_query("https://a.cn/p/q") == "https://a.cn/p/q"
    assert mask_url_query("not a url") == "not a url"


# ---------------------------------------------------------------- gateway → runtime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("sandbox_browser_open", {"url": "https://example.com/"}),
        ("sandbox_browser_snapshot", {}),
        ("sandbox_browser_click", {"ref": "e5"}),
        ("sandbox_browser_screenshot", {}),
    ],
)
@pytest.mark.parametrize(
    ("metadata", "expects_fact"),
    [
        pytest.param({"kind": "browser", "has_password_input": False}, True, id="no-password"),
        pytest.param({"kind": "browser", "has_password_input": True}, False, id="has-password"),
        pytest.param({"kind": "office", "has_password_input": False}, False, id="office"),
        pytest.param({"has_password_input": False}, True, id="missing-kind"),
        pytest.param({"kind": "browser"}, False, id="missing-password-flag"),
    ],
)
async def test_browser_tool_result_password_fact(tool, args, metadata, expects_fact) -> None:
    owner = P("school-a", "member-a", ["ai:run"])
    sidecar_result = {
        "ok": True,
        "session_id": "sbox_test",
        "url": "https://example.com/",
        **metadata,
    }
    if tool == "sandbox_browser_open":
        sidecar_result["session_ttl_seconds"] = SESSION_TTL_S
    original_items = list(sidecar_result.items())
    with (
        patch(
            "pico_orchestrator.tools_builtin.sidecar_json",
            side_effect=lambda _method, path, **_: b"" if path.endswith("/png") else sidecar_result,
        ),
        patch("pico_orchestrator.tools_builtin.emit_sandbox_usage"),
    ):
        result = await _gw().invoke(owner, tool, args)

    expected = [("page_fact", "这一页没检测到密码框")] if expects_fact else []
    assert list(result.items()) == expected + original_items
    assert list(sidecar_result.items()) == original_items


@pytest.mark.asyncio
async def test_snapshot_uses_current_desk_and_masks_password(hands_runtime) -> None:
    runtime, _pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    assert opened["session_id"].startswith("sbox_")
    # No session_id → the caller's own desk ("current").
    out = await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert out["ok"] is True
    assert out["session_id"] == opened["session_id"]
    assert out["action"] == "snapshot"
    assert "session_ttl_seconds" not in out
    assert "[ref=e1]" in out["snapshot"]
    assert "hunter2" not in out["snapshot"]
    assert SECRET_MASK in out["snapshot"]
    # The ledger event still points the pane at the same session.
    payload = sandbox_session_payload(public_tool_result(out))
    assert payload and payload["session_id"] == opened["session_id"]
    banned = {"cookie", "cookies", "password", "passwd", "secret", "credential"}
    assert not (banned & {k.lower() for k in out})
    assert runtime.require_owner(CURRENT_SESSION, school_id="school-a", membership_id="member-a")
    # An sbox_ id from an earlier, closed sandbox still lands on the open desk (#1233).
    stale = await gw.invoke(
        owner, "sandbox_browser_snapshot", {"session_id": "sbox_aa2e67e9f09c877fa8ae4a37"}
    )
    assert stale["ok"] is True and stale["session_id"] == opened["session_id"]


@pytest.mark.asyncio
async def test_fill_select_click_act_on_page_and_return_fresh_snapshot(hands_runtime) -> None:
    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    typed = await gw.invoke(
        owner, "sandbox_browser_type", {"ref": "e1", "text": "张三", "element": "姓名"}
    )
    assert pages[0].fields["e1"] == "张三"
    assert '[ref=e1]: 张三' in typed["snapshot"]
    picked = await gw.invoke(
        owner, "sandbox_browser_select_option", {"ref": "e4", "values": ["medium"]}
    )
    assert pages[0].selected == "medium"
    assert "medium" in picked["snapshot"]
    clicked = await gw.invoke(owner, "sandbox_browser_click", {"ref": "e6"})
    assert clicked["url"].endswith("/page2")
    assert "session_ttl_seconds" not in clicked
    pressed = await gw.invoke(owner, "sandbox_browser_press_key", {"key": "Tab"})
    assert pages[0].keys == ["Tab"]
    assert pressed["action"] == "press_key"
    waited = await gw.invoke(owner, "sandbox_browser_wait_for", {"text": "完成", "time": 2})
    assert pages[0].waited == [("完成", "", 2.0)]
    assert waited["action"] == "wait_for"


@pytest.mark.asyncio
async def test_back_hover_tabs_and_dialog_note_reach_the_model(hands_runtime) -> None:
    """#1217: dialogs answered OK are reported; a second tab is listed."""
    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    await gw.invoke(owner, "sandbox_browser_click", {"ref": "e6"})
    back = await gw.invoke(owner, "sandbox_browser_navigate_back", {})
    assert back["url"] == "https://example.com"
    assert back["action"] == "navigate_back"
    assert "tabs" not in back  # one tab: no noise
    await gw.invoke(owner, "sandbox_browser_hover", {"ref": "e6"})
    assert pages[0].hovered == ["e6"]
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_hover", {})
    pages[0].dialogs.append("确定提交?")
    pages[0].second_tab = "https://example.com/b"
    clicked = await gw.invoke(owner, "sandbox_browser_click", {"ref": "e7", "double_click": True})
    assert pages[0].keys[-1] == "dblclick"
    assert clicked["dialogs"] == ["确定提交?"]
    assert "页面弹窗「确定提交?」，已点确定" in clicked["message"]
    assert [t["url"] for t in clicked["tabs"]][1] == "https://example.com/b"
    picked = await gw.invoke(owner, "sandbox_browser_tabs", {"action": "select", "index": 1})
    assert ("select", 1) in pages[0].tab_calls
    assert picked["action"] == "tabs"


@pytest.mark.asyncio
async def test_fill_form_and_upload_from_disk_and_ledger(hands_runtime) -> None:
    """#1219: one call fills the form, password / captcha named back; files come
    from the teacher's disk or the ledger, never the host."""
    from pico_orchestrator.sandbox_persist import write_owner_disk_file

    _, pages = hands_runtime
    store = MemoryArtifactStore(run_id="run-hands")
    gw = build_default_gateway(store)
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    filled = await gw.invoke(
        owner,
        "sandbox_browser_fill_form",
        {"fields": [
            {"ref": "e1", "value": "张三", "name": "姓名"},
            {"ref": "e2", "value": "pw"},
            {"ref": "e3", "value": "1234"},
        ]},
    )
    assert pages[0].fields["e1"] == "张三"
    # pico#1320: what the teacher gave in chat goes in, password and code too.
    assert pages[0].fields["e2"] == "pw"
    assert pages[0].fields["e3"] == "1234"
    assert "留给老师" not in filled["message"]
    assert filled["action"] == "fill_form"
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_fill_form", {"fields": []})

    write_owner_disk_file("school-a", "member-a", "成绩.xlsx", b"PK-xlsx")
    doc = await store.write(owner, title="申报书.docx", content=b"PK-docx")
    up = await gw.invoke(
        owner,
        "sandbox_browser_file_upload",
        {"ref": "e1", "filenames": ["../成绩.xlsx"], "artifact_ids": [doc["artifact_id"]]},
    )
    assert up["action"] == "file_upload"
    assert [(n, b) for n, _, b in pages[0].uploaded] == [
        ("成绩.xlsx", b"PK-xlsx"),
        ("申报书.docx", b"PK-docx"),
    ]
    assert pages[0].uploaded[0][1].startswith("application/")
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_file_upload", {"ref": "e1"})
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": ["没有.pdf"]})


@pytest.mark.asyncio
async def test_file_upload_resolves_latest_title_in_this_run(hands_runtime) -> None:
    _, pages = hands_runtime
    owner = P("school-a", "member-a", ["ai:run"])
    store = MemoryArtifactStore(run_id="run-hands")
    for i in range(6):
        await store.write(owner, title=f"other-{i}.png", content=b"another file")
    earlier = await store.write(owner, title="x.png", content=b"earlier")
    latest = await store.write(owner, title="x.png", content=b"current")
    store._run_id = "other-run"
    other = await store.write(owner, title="x.png", content=b"other")
    store._run_id = "run-hands"
    gw = build_default_gateway(store)
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})

    for name in ("/workspace/outputs/x.png", "outputs/x.png", "x.png"):
        await gw.invoke(owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": [name]})
    assert pages[0].uploaded == [("x.png", "image/png", b"current")] * 3

    with pytest.raises(ToolError) as exc:
        await gw.invoke(
            owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": ["missing.png"]}
        )
    assert exc.value.code == "sandbox.file_not_found"
    assert "x.png" in exc.value.message and latest["artifact_id"] in exc.value.message
    assert "artifact_ids" in exc.value.message
    assert earlier["artifact_id"] not in exc.value.message
    assert other["artifact_id"] not in exc.value.message
    assert exc.value.message.count("《") == 5


@pytest.mark.asyncio
async def test_file_upload_reads_outputs_from_busy_box_without_landing(
    hands_runtime, monkeypatch, tmp_path
) -> None:
    from pi_runner.app import Runner, build_control_app
    from pi_runner.policy import RunnerSettings
    from pi_runner.policy import WorkspaceKey as RunnerKey
    from pico_orchestrator.true_pi.runner import (
        ProxyEntry,
        WorkspaceKey,
        register_proxy,
        unregister_proxy,
    )

    _, pages = hands_runtime
    owner = P("school-a", "member-a", ["ai:run"])
    run_id = "run-hands"
    key = WorkspaceKey.for_run(
        school_id=owner.school_id,
        membership_id=owner.membership_id,
        conversation_id="conversation-a",
        run_id=run_id,
    )
    runner_key = RunnerKey.parse(key.school, key.member, key.conv)
    token = "r" * 32
    runner = Runner(RunnerSettings(token=token, workspace_root=tmp_path / "runner"))
    workspace = runner.prepare_workspace(runner_key, with_memory=False)
    runner.sessions[run_id] = SimpleNamespace(key=runner_key)
    runner_app = build_control_app(runner)
    client = httpx.AsyncClient
    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
    monkeypatch.setenv("PICO_RUNNER_TOKEN", token)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=runner_app), **kw)
    )
    store = MemoryArtifactStore(run_id=run_id)
    saved = await store.write(owner, title="x.png", content=b"ledger")
    gw = build_default_gateway(store)
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    html = b"<h1>Workspace output</h1>"
    (workspace / "outputs/卷面.html").write_bytes(html)
    (workspace / "outputs/x.png").write_bytes(b"workspace")
    register_proxy(ProxyEntry(run_id, "", "", "", "", "", workspace_key=key))
    try:
        for name in ("outputs/卷面.html", "/workspace/outputs/卷面.html", "卷面.html"):
            result = await gw.invoke(
                owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": [name]}
            )
            assert result["action"] == "file_upload"
        assert pages[0].uploaded == [("卷面.html", "text/html", html)] * 3
        assert await store.list_run_titles(owner, run_id=run_id) == {"x.png": saved["artifact_id"]}

        await gw.invoke(
            owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": ["x.png"]}
        )
        assert pages[0].uploaded[-1] == ("x.png", "image/png", b"ledger")
        with pytest.raises(ToolError) as exc:
            await gw.invoke(
                owner,
                "sandbox_browser_file_upload",
                {"ref": "e1", "filenames": ["outputs/不存在.html"]},
            )
        assert exc.value.code == "sandbox.file_not_found"
        assert "outputs/卷面.html" in exc.value.message
        assert f"《x.png》({saved['artifact_id']})" in exc.value.message
        assert "artifact_ids" in exc.value.message
    finally:
        unregister_proxy(run_id)


@pytest.mark.asyncio
async def test_upload_title_query_reads_only_this_runs_owned_metadata() -> None:
    from app.artifact_store import LedgerArtifactStore
    from app.db import ArtifactRow, Base, TaskRow
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    owner = P("school-a", "member-a", ["ai:run"])
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine)
    store = LedgerArtifactStore(factory, conversation_id="convo-a")
    queries: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_select(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("SELECT"):
            queries.append(statement)

    def output(artifact_id: str, run_id: str, day: int) -> ArtifactRow:
        return ArtifactRow(
            id=artifact_id, run_id=run_id, title="x.png", inline="payload",
            created_at=datetime(2026, 11, day, tzinfo=UTC).replace(tzinfo=None),
        )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            session.add_all([
                TaskRow(
                    school_id=owner.school_id, membership_id=owner.membership_id,
                    conversation_id="convo-a", artifacts=[
                        output("older", "run-a", 1), output("newest", "run-a", 2),
                        output("other-run", "run-b", 3),
                    ],
                ),
                TaskRow(
                    school_id=owner.school_id, membership_id="other-member",
                    conversation_id="convo-a", artifacts=[output("other-tenant", "run-a", 4)],
                ),
                TaskRow(
                    school_id=owner.school_id, membership_id=owner.membership_id,
                    conversation_id="convo-b", artifacts=[output("other-convo", "run-a", 5)],
                ),
            ])

        assert await store.list_run_titles(owner, run_id="run-a") == {"x.png": "newest"}
        assert len(queries) == 1
        selected, _, conditions = queries[0].partition("\nFROM")
        assert selected.strip() == (
            "SELECT artifacts.id, artifacts.title, artifacts.run_id, artifacts.created_at"
        )
        assert "artifacts.run_id = " in conditions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_page_file_and_page_fn_from_disk(hands_runtime) -> None:
    """#1242: hang disk files, then call a dotted path; missing / rate-limit fail clearly."""
    from pico_orchestrator.sandbox_persist import write_owner_disk_file

    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    write_owner_disk_file("school-a", "member-a", "成绩.xlsx", b"PK-xlsx")
    hung = await gw.invoke(
        owner, "sandbox_browser_page_file", {"filenames": ["../成绩.xlsx"]}
    )
    assert hung["action"] == "page_file"
    assert hung["handle"] == "__picoFile"
    assert hung["names"] == ["成绩.xlsx"]
    assert [(n, b) for n, _, b in pages[0].page_files] == [("成绩.xlsx", b"PK-xlsx")]
    saved = await gw.invoke(
        owner,
        "sandbox_browser_page_fn",
        {"fn": "saveField", "args": ["proof", "__picoFile"]},
    )
    assert saved["action"] == "page_fn"
    assert saved["page_result"] == {"name": "成绩.xlsx", "count": 1}
    assert pages[0].page_fn_calls == [("saveField", ["proof", "__picoFile"])]
    with pytest.raises(ToolError) as missing:
        await gw.invoke(owner, "sandbox_browser_page_fn", {"fn": "hallSave_99"})
    assert missing.value.code == "sandbox.fn_missing"
    assert "hallSave_99" in missing.value.message
    assert "不要猜" in missing.value.message
    pages[0].rate_limited = True
    with pytest.raises(ToolError) as limited:
        await gw.invoke(owner, "sandbox_browser_page_fn", {"fn": "queryField", "args": ["proof"]})
    assert limited.value.code == "sandbox.rate_limited"
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_page_file", {})
    with pytest.raises(ToolError):
        await gw.invoke(owner, "sandbox_browser_page_fn", {})


@pytest.mark.asyncio
async def test_browser_reopen_keeps_ttl_when_teacher_switches_to_files(
    hands_runtime, monkeypatch
) -> None:
    runtime, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    desk = await runtime.open_files_desk(
        school_id=owner.school_id, membership_id=owner.membership_id, run_id=None
    )
    assert "session_ttl_seconds" not in desk
    first = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    assert first["session_id"] == desk["session_id"]
    assert first["session_ttl_seconds"] == SESSION_TTL_S
    session = runtime.get(first["session_id"])
    title = pages[0].title

    async def title_while_switching():
        await runtime.focus(session, kind="files")
        return await title()

    monkeypatch.setattr(pages[0], "title", title_while_switching)
    moved = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.org/form"})
    assert moved["kind"] == "files"
    assert moved["session_ttl_seconds"] == SESSION_TTL_S


@pytest.mark.asyncio
async def test_open_on_an_open_desk_goes_to_the_new_address(hands_runtime) -> None:
    """#1219 follow-up: the desk used to switch back to its old page and drop the URL."""
    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    first = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    again = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com"})
    assert again["session_id"] == first["session_id"]
    assert "切回" in again["message"]
    moved = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.org/form"})
    assert moved["session_id"] == first["session_id"]
    assert len(pages) == 1 and pages[0].url == "https://example.org/form"
    assert moved["url"] == "https://example.org/form"


@pytest.mark.asyncio
async def test_pay_stays_with_human_password_code_login_submit_are_ai(hands_runtime) -> None:
    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    with pytest.raises(ToolError) as exc:
        await gw.invoke(owner, "sandbox_browser_click", {"ref": "e8"})  # 立即支付
    assert exc.value.code == HUMAN_REQUIRED_CODE
    assert "自己" in exc.value.message
    # pico#1320 (owner 10-16): a password or code the teacher gave is typed.
    await gw.invoke(owner, "sandbox_browser_type", {"ref": "e2", "text": "pw"})
    await gw.invoke(owner, "sandbox_browser_type", {"ref": "e3", "text": "677294"})
    assert pages[0].fields["e2"] == "pw"
    assert pages[0].fields["e3"] == "677294"
    await gw.invoke(owner, "sandbox_browser_click", {"ref": "e5"})  # 登录
    assert pages[0].logged_in is True
    done = await gw.invoke(owner, "sandbox_browser_click", {"ref": "e7"})  # 提交报名
    assert done["url"].endswith("/done")


@pytest.mark.asyncio
async def test_login_is_kept_per_teacher_for_next_open(hands_runtime, tmp_path: Path) -> None:
    runtime, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    other = P("school-a", "member-b", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    assert pages[0].login_state is None
    await gw.invoke(owner, "sandbox_browser_click", {"ref": "e5"})
    saved = tmp_path / "disks" / "school-a" / "member-a" / LOGIN_FILE
    assert read_login_state(saved)["cookies"][0]["value"] == "teacher-session"
    # Hidden from the teacher's file list.
    meta = await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert LOGIN_FILE not in json.dumps(meta, ensure_ascii=False)
    # Sandbox expires → next open is already logged in.
    await runtime.destroy(opened["session_id"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    assert pages[1].logged_in is True
    # Another teacher starts clean.
    await gw.invoke(other, "sandbox_browser_open", {"url": "https://example.com/"})
    assert pages[2].login_state is None
    # Clearing the teacher disk drops the login too.
    from pico_orchestrator.sandbox_persist import clear_owner_disk

    clear_owner_disk("school-a", "member-a")
    assert not saved.exists()


@pytest.mark.asyncio
async def test_invented_session_id_means_the_open_sandbox(hands_runtime) -> None:
    """A later turn may say session_id="default"; the open page must not be lost."""
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    for sid in ("default", "current", "", "1"):
        out = await gw.invoke(owner, "sandbox_browser_snapshot", {"session_id": sid})
        assert out["session_id"] == opened["session_id"]
    shot = await gw.invoke(owner, "sandbox_browser_screenshot", {"session_id": "default"})
    assert shot["session_id"] == opened["session_id"]


def test_bridge_turns_null_args_into_an_object() -> None:
    """Gemini sends `null` for a no-arg call; Pi's schema check must not see it."""
    ts = (ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts").read_text(encoding="utf-8")
    assert "prepareArguments: (args: unknown) =>" in ts
    assert 'typeof args === "object" ? args : {}' in ts


@pytest.mark.asyncio
async def test_screenshot_gives_the_model_pixels_not_the_ledger(hands_runtime) -> None:
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    out = await gw.invoke(owner, "sandbox_browser_screenshot", {})
    assert out["session_id"] == opened["session_id"]
    assert base64.b64decode(out["image_png_base64"]).startswith(PNG_MAGIC)
    assert "image_png_base64" not in public_tool_result(out)


@pytest.mark.asyncio
async def test_navigate_denies_intranet_and_needs_open_session(hands_runtime) -> None:
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    with pytest.raises(ToolError) as exc:
        await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert exc.value.code == "sandbox.session_not_found"
    assert "sandbox_browser_open" in exc.value.message
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    for bad in ("http://127.0.0.1:18765/health", "http://169.254.169.254/latest/meta-data"):
        with pytest.raises(ToolError) as exc:
            await gw.invoke(owner, "sandbox_browser_navigate", {"url": bad})
        assert exc.value.code == "web.denied"
        assert "sandbox_preview_inspect" not in exc.value.message
    moved = await gw.invoke(owner, "sandbox_browser_navigate", {"url": "https://example.org/x"})
    assert moved["url"] == "https://example.org/x"
    with pytest.raises(ToolError) as exc:
        await gw.invoke(owner, "sandbox_browser_click", {"ref": "zzz"})
    assert exc.value.code == "tool.invalid_arguments"


@pytest.mark.asyncio
@pytest.mark.parametrize(("url", "suggests_preview"), [
    ("file:///workspace/outputs/index.html", True),
    ("/workspace/outputs/index.html", True),
    ("outputs/index.html", True),
    ("./index.html", True),
    ("www.example.com/login", False),
    ("zhidao.baidu.com/question/1.html", False),
])
async def test_browser_file_url_denial_points_to_preview(hands_runtime, url, suggests_preview) -> None:
    owner = P("school-a", "member-a", ["ai:run"])
    for tool in ("sandbox_browser_open", "sandbox_browser_navigate"):
        with pytest.raises(ToolError) as exc:
            await _gw().invoke(owner, tool, {"url": url})
        assert exc.value.code == "web.denied"
        assert ("sandbox_preview_inspect" in exc.value.message) == suggests_preview
    runtime, _ = hands_runtime
    assert not runtime._sessions


@pytest.fixture
def http_sidecar(hands_runtime, monkeypatch):
    from sandbox_worker.app import app

    client = httpx.AsyncClient
    monkeypatch.setenv("PICO_SANDBOX_URL", "http://sidecar")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=app), **kw)
    )
    return hands_runtime


@pytest.mark.asyncio
async def test_act_http_errors_report_the_sidecar_reason(http_sidecar) -> None:
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    with pytest.raises(ToolError) as exc:
        await gw.invoke(owner, "sandbox_browser_tabs", {"action": "list"})
    assert exc.value.code == "sandbox.session_not_found"
    assert "sandbox_browser_open" in exc.value.message
    assert "侧车未运行" not in exc.value.message

    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    listed = await gw.invoke(owner, "sandbox_browser_tabs", {"action": "list"})
    assert len(listed["tabs"]) == 1

    with pytest.raises(ToolError) as exc:
        await gw.invoke(
            owner, "sandbox_browser_file_upload", {"ref": "e1", "filenames": ["missing.png"]}
        )
    assert exc.value.code == "sandbox.file_not_found"
    assert "老师盘上没有这个文件" in exc.value.message

    identity = {"school_id": owner.school_id, "membership_id": owner.membership_id}
    path = "/v1/internal/sessions/current/act"
    with pytest.raises(ToolError) as exc:
        await sidecar_json("POST", path, json_body={**identity, "action": "unknown"})
    assert exc.value.code == "tool.invalid_arguments"
    assert exc.value.message == "未知动作 unknown"

    with pytest.raises(ToolError) as exc:
        await sidecar_json(
            "POST", path, json_body={**identity, "action": "tabs", "index": "secret"}
        )
    assert exc.value.code == "tool.invalid_arguments"
    assert "body.index" in exc.value.message
    assert "secret" not in exc.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [(httpx.ConnectError, "sandbox.unavailable"), (httpx.ReadTimeout, "sandbox.timeout")],
)
async def test_sidecar_distinguishes_connection_failure_from_read_timeout(
    monkeypatch, failure, code
) -> None:
    def fail(request):
        raise failure("network error", request=request)

    client = httpx.AsyncClient
    monkeypatch.setenv("PICO_SANDBOX_URL", "http://sidecar")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(fail), **kw)
    )
    with pytest.raises(ToolError) as exc:
        await sidecar_json("POST", "/v1/internal/sessions/current/act")
    assert exc.value.code == code
    assert ("侧车未运行" in exc.value.message) == (failure is httpx.ConnectError)


@pytest.mark.asyncio
@pytest.mark.parametrize("click_fails", [False, True])
async def test_parallel_click_and_fill_keep_current_session(
    http_sidecar, monkeypatch, click_fails
) -> None:
    import sandbox_worker.runtime as runtime_mod

    runtime, pages = http_sidecar
    now = 100.0
    monkeypatch.setattr(runtime_mod, "time", SimpleNamespace(time=lambda: now))
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    sid = opened["session_id"]
    click_started = asyncio.Event()
    release_click = asyncio.Event()
    fill_purged = asyncio.Event()
    click_ref = pages[0].click_ref
    purge = runtime._purge

    async def paused_click(ref, *, double):
        click_started.set()
        await release_click.wait()
        if click_fails:
            raise ToolError("sandbox.action_failed", "点不到这个元素")
        await click_ref(ref, double=double)

    async def click():
        try:
            return await gw.invoke(owner, "sandbox_browser_click", {"ref": "e5"})
        except ToolError as exc:
            assert click_fails and exc.code == "sandbox.action_failed"
            return None

    async def observe_purge():
        await purge()
        fill_purged.set()

    monkeypatch.setattr(pages[0], "click_ref", paused_click)
    async with asyncio.TaskGroup() as group:
        clicked = group.create_task(click())
        await asyncio.wait_for(click_started.wait(), timeout=5)
        now += runtime_mod.SESSION_TTL_S + 1
        monkeypatch.setattr(runtime, "_purge", observe_purge)
        filled = group.create_task(
            gw.invoke(
                owner, "sandbox_browser_fill_form", {"fields": [{"ref": "e1", "value": "张三"}]}
            )
        )
        try:
            await asyncio.wait_for(fill_purged.wait(), timeout=5)
            assert runtime.get(sid) is not None
            assert pages[0].fields["e1"] == ""
        finally:
            release_click.set()
    assert filled.result()["session_id"] == sid
    if not click_fails:
        assert clicked.result()["session_id"] == sid
    assert pages[0].logged_in != click_fails and pages[0].fields["e1"] == "张三"
    assert not pages[0].closed


@pytest.mark.asyncio
async def test_act_lock_timeout_returns_busy_without_running_the_action(
    http_sidecar, monkeypatch
) -> None:
    import sandbox_worker.runtime as runtime_mod

    runtime, pages = http_sidecar
    monkeypatch.setattr(runtime_mod, "ACT_LOCK_TIMEOUT_S", 0.01)
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    session = runtime.get(opened["session_id"])
    assert session is not None
    args = {"fields": [{"ref": "e1", "value": "没执行"}]}
    async with session.act_lock, asyncio.timeout(2):
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "http://sidecar/v1/internal/sessions/current/act",
                json={
                    **args,
                    "action": "fill_form",
                    "school_id": owner.school_id,
                    "membership_id": owner.membership_id,
                },
            )
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "browser.busy"
        with pytest.raises(ToolError) as exc:
            await gw.invoke(owner, "sandbox_browser_fill_form", args)
        assert exc.value.code == "browser.busy"
        assert exc.value.message == "上一个浏览器操作还没做完，稍后再试"

    listed = await gw.invoke(owner, "sandbox_browser_tabs", {"action": "list"})
    assert listed["session_id"] == session.session_id
    assert pages[0].fields["e1"] == ""


@pytest.mark.asyncio
async def test_other_tenant_cannot_act_on_my_desk(hands_runtime) -> None:
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    other = P("school-b", "member-b", ["ai:run"])
    opened = await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    with pytest.raises(ToolError) as exc:
        await gw.invoke(other, "sandbox_browser_click", {"ref": "e6", "session_id": opened["session_id"]})
    # The AI always acts on its own teacher's desk (#1233); another tenant's id is ignored.
    assert exc.value.code == "sandbox.session_not_found"
    with pytest.raises(ToolError) as exc:
        await gw.invoke(other, "sandbox_browser_snapshot", {})
    assert exc.value.code == "sandbox.session_not_found"


@pytest.mark.asyncio
async def test_hands_bill_as_sandbox_usage(hands_runtime) -> None:
    captured: list[dict] = []

    async def fake_record(**kwargs):
        captured.append(kwargs)

    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    with patch("app.usage_ledger.record_usage_event", fake_record):
        await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
        await gw.invoke(owner, "sandbox_browser_type", {"ref": "e1", "text": "secret-name"})
    rows = [r for r in captured if (r.get("extra") or {}).get("tool") == "sandbox_browser_type"]
    assert rows and rows[0].get("kind") == "sandbox"
    extra = rows[0]["extra"]
    assert extra["phase"] == "browser_type"
    assert "secret-name" not in str(extra)


# ---------------------------------------------------------------- real Chromium


@pytest.mark.asyncio
async def test_real_chromium_snapshot_refs_fill_select_and_handoff() -> None:
    """Playwright `aria_snapshot(mode="ai")` + `aria-ref=` drive a real form."""
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright
    from sandbox_worker.browser import CHROMIUM_ARGS, PlaywrightPage

    try:
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(headless=True, args=list(CHROMIUM_ARGS))
    except Exception as exc:  # noqa: BLE001 — environment may lack browser bits
        pytest.skip(f"Chromium unavailable: {exc}")
    context = await browser.new_context(viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT})
    page = await context.new_page()
    try:
        await page.set_content(
            """<!DOCTYPE html><html><head><title>Form</title></head><body>
            <h1>报名</h1>
            <form onsubmit="return false">
              <label>姓名<input name="name"></label>
              <label>密码<input type="password" name="pwd" value="secret123"></label>
              <label>验证码<input name="code" placeholder="请输入验证码"></label>
              <label>披萨<select name="size"><option value="small">小</option>
                <option value="medium">中</option></select></label>
              <button type="button" id="next">下一步</button>
              <button type="submit">提交报名</button>
              <button type="button">立即支付</button>
              <a id="go" href="#after">帮助</a>
            </form>
            <script>
              document.getElementById('next').addEventListener('click', () => {
                document.querySelector('h1').textContent = '第二步';
              });
            </script></body></html>"""
        )
        hands = PlaywrightPage(context, page, Path("/tmp/pico-test-profile-unused"))
        snap = await hands.snapshot()
        assert "[ref=" in snap
        assert "secret123" not in snap
        assert SECRET_MASK in snap
        assert len(snap) <= SNAPSHOT_MAX_CHARS

        def ref_of(label: str) -> str:
            import re

            m = re.search(rf'"{label}" \[ref=([a-z0-9]+)\]', snap)
            assert m, snap
            return m.group(1)

        await hands.type_ref(ref_of("姓名"), "张三", submit=False)
        assert await page.locator("input[name=name]").input_value() == "张三"
        await hands.select_ref(ref_of("披萨"), ["中"])
        assert await page.locator("select").input_value() == "medium"
        await hands.click_ref(ref_of("下一步"))
        assert await hands.h1() == "第二步"
        # pico#1320: a password or code the teacher gave goes in like any value.
        await hands.type_ref(ref_of("密码"), "pw-from-chat", submit=False)
        await hands.type_ref(ref_of("验证码"), "677294", submit=False)
        assert hands.take_password_refs() == [ref_of("密码")]
        with pytest.raises(ToolError):
            await hands.fill_form(
                [{"ref": ref_of("密码"), "value": "pw-from-chat"}, {"ref": "e999", "value": "x"}]
            )
        assert hands.take_password_refs() == [ref_of("密码")]
        assert hands.take_password_refs() == []
        assert await page.locator("input[name=pwd]").input_value() == "pw-from-chat"
        assert await page.locator("input[name=code]").input_value() == "677294"
        typed_snap = await hands.snapshot()
        assert "677294" not in typed_snap and "pw-from-chat" not in typed_snap
        await hands.click_ref(ref_of("提交报名"))  # AI may submit (owner 09:17)
        with pytest.raises(ToolError) as exc:
            await hands.click_ref(ref_of("立即支付"))
        assert exc.value.code == HUMAN_REQUIRED_CODE
        await hands.click_ref(ref_of("帮助"))
        assert page.url.endswith("#after")
        await hands.wait_for(text="第二步", text_gone="", seconds=2)
        with pytest.raises(ToolError) as exc:
            await hands.wait_for(text="不存在的字", text_gone="", seconds=0.5)
        assert exc.value.code == "sandbox.action_failed"
        # Refs from a stale snapshot are a clean error, not a crash.
        with pytest.raises(ToolError) as exc:
            await hands.click_ref("e999")
        assert exc.value.code == "sandbox.ref_stale"
        # Saved login round-trips through Playwright storage_state.
        await context.add_cookies(
            [{"name": "sid", "value": "kept", "domain": "example.com", "path": "/"}]
        )
        saved = Path(tempfile.mkdtemp()) / LOGIN_FILE
        await hands.save_login(saved)
        again = await browser.new_context(storage_state=read_login_state(saved))
        try:
            cookies = await again.cookies("https://example.com/")
            assert any(c["name"] == "sid" and c["value"] == "kept" for c in cookies)
        finally:
            await again.close()
    finally:
        await context.close()
        await browser.close()
        await pw.stop()


def test_pi_declares_image_input_for_a_seeing_model() -> None:
    """Without this Pi drops the screenshot ("Current model does not support images")."""
    from pico_orchestrator.true_pi.client import true_pi_models_document
    from pico_orchestrator.true_pi.runtime import pi_accepts_image

    assert pi_accepts_image([], "gemini-3.8-flash") is True
    assert pi_accepts_image(None, "deepseek-v4-flash") is False
    assert pi_accepts_image([{"url": "x"}], "deepseek-v4-flash") is True
    doc = json.dumps(
        true_pi_models_document(
            provider="deepseek",
            model="gemini-3.8-flash",
            max_context=100_000,
            max_tokens=8_000,
            accept_image=pi_accepts_image([], "gemini-3.8-flash"),
        )
    )
    assert '"image"' in doc


@pytest.mark.asyncio
async def test_action_after_snapshot_returns_only_the_change(hands_runtime) -> None:
    """#1222: after a full snapshot, an action sends back only what changed."""
    _, pages = hands_runtime
    gw = _gw()
    owner = P("school-a", "member-a", ["ai:run"])
    await gw.invoke(owner, "sandbox_browser_open", {"url": "https://example.com/"})
    full = await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert full["snapshot_mode"] == "full"
    typed = await gw.invoke(owner, "sandbox_browser_type", {"ref": "e1", "text": "张三"})
    assert pages[0].fields["e1"] == "张三"  # stable e1 → Playwright e1
    assert typed["snapshot_mode"] == "delta"
    assert '[ref=e1]: 张三' in typed["snapshot"]
    assert "提交报名" not in typed["snapshot"]
    again = await gw.invoke(owner, "sandbox_browser_snapshot", {})
    assert again["snapshot_mode"] == "full" and "提交报名" in again["snapshot"]


async def test_saved_login_permissions_on_create_and_replace(tmp_path: Path) -> None:
    import stat

    from sandbox_worker.browser import PlaywrightPage

    state = {"cookies": [{"name": "session", "value": "saved"}], "origins": []}

    async def storage_state():
        return state

    page = SimpleNamespace(_context=SimpleNamespace(storage_state=storage_state))
    path = tmp_path / "login.json"
    for existing in (False, True):
        if existing:
            path.chmod(0o644)
            path.with_suffix(".tmp").write_text("old")
            path.with_suffix(".tmp").chmod(0o666)
        await PlaywrightPage.save_login(page, path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert json.loads(path.read_text()) == state
        assert not path.with_suffix(".tmp").exists()


def test_read_login_tightens_existing_file_without_changing_json(tmp_path: Path) -> None:
    import stat

    path = tmp_path / "login.json"
    assert read_login_state(None) is None
    assert read_login_state(path) is None
    state = {
        "cookies": [{"name": "session", "value": "saved"}],
        "origins": [{"origin": "https://example.edu"}],
    }
    path.write_text(json.dumps(state))
    path.chmod(0o644)
    assert read_login_state(path) == state
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
