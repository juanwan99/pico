"""Thin CDP adapter over the teacher's external Chromium (pico#1682)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from pico_orchestrator.gateway import ToolError
from playwright import async_api as _pw

from sandbox_worker import browser as _b
from sandbox_worker import external_browser_guard as _g
from sandbox_worker.external_browser_session import (
    _WATCH_JS,
    HUMAN_REQUIRED_CODE,
    SECRET_MASK,
    ControlState,
    ExternalBrowserSession,
    _eb,
)

__all__ = [
    "HUMAN_REQUIRED_CODE", "SECRET_MASK", "ControlState", "ExternalBatchError",
    "ExternalBrowserPage", "connect_external_browser", "high_risk_control",
    "high_risk_submit", "validate_external_url",
]

logger = logging.getLogger(__name__)
_NAV: dict[str, Any] = {"wait_until": "domcontentloaded", "timeout": 30_000}
_INFO_KEYS = ("text", "value", "aria_label", "title", "label", "name")
_RISK_RE = re.compile(
    _b.HANDOFF_RE.pattern + "|"
    r"发送|群发|提交|递交|上报|发布|发表|删除|清空|注销|作废|授权|允许访问|绑定账号|"
    r"\b(?:send|submit|publish|delete|remove|destroy|authorize|grant|approve|consent)\b",
    re.IGNORECASE)
_EL_JS = (
    "(e)=>{const lo=v=>String(v||'').toLowerCase(),g=(n,k)=>lo(n.getAttribute?.(k)),q=(n,s)=>[..."
    "n.querySelectorAll(s)],t=lo(e.type)||g(e,'type'),r=g(e,'role'),f=e.form||e.closest?.('form'),"
    "label=n=>(n.ariaLabelledByElements||[]).map(l=>g(l,'aria-label')||l.textContent).join(' '),"
    "h=e.closest?.('button,a,[role=button],[role=link]')||e,ht=lo(h.tagName),ha=g(h,'type'),"
    "hp=lo(h.type)||ha,fields=f?[...f.elements]:[],ins=fields.filter(n=>n.matches('input,"
    "textarea,select')&&!/^(hidden|submit|button|image"
    "|reset)$/.test(lo(n.type))),v=ht==='input'&&/^(submit|button|image)$/.test(hp)?h.value||''"
    ":'',lb=e.labels?[...e.labels].map(l=>l.innerText).join(' '):'';return{tag:e.tagName||'',"
    "type:t,role:r,in_form:!!f,is_submit:ha==='submit'||(ht==='input'&&(hp==='submit'||hp==='image'"
    "&&!!h.form))||(ht==='button'&&!!h.form&&hp==='submit'),is_search_box:t==='search'||r==="
    "'searchbox',is_search_form:!!f&&(g(f,'role')==='search'||(g(f,'method')||'get')!=='post'&&ins."
    "length>0&&ins.every(n=>lo(n.type)==='search'||g(n,'role')==='searchbox')),form_text:f?["
    "...fields.filter(n=>n.matches('button,input[type=submit],input[type=button]')),"
    "...q(f.getRootNode(),'input[type=image]').filter(n=>n.form===f),...q(f,'[role=button]')]"
    ".map(s=>[label(s),s.innerText,s.value,s.title,s.alt,g(s,'aria-label'),"
    "...[...s.labels||[]].flatMap(l=>[l.textContent,g(l,'aria-label'),"
    "...q(l,'img[alt]').map(i=>i.alt)]),...q(s,'img[alt]').map(i=>i.alt)]"
    ".join(' ')).join(' '):'',"
    "label:label(h),text:[h.innerText,v,g(h,'aria-label'),g(e,'aria-label'),g(h,'title'),"
    "g(e,'title'),g(e,'name'),lb].filter(Boolean).join(' ').slice(0,200),"
    "inside_editable:!!e.isContentEditable&&!e.hasAttribute('contenteditable'),"
    "action:h.matches('button,[role=button],input[type=image]')?'button':"
    "h.matches('a,[role=link]')?'link':null,"
    "...(self===top&&self.origin===location.origin?{}:{frame_url:self.origin})};}")
_FOCUS_JS = """() => {
  let e = document.activeElement;
  while (e?.shadowRoot?.activeElement) e = e.shadowRoot.activeElement;
  return e;
}"""
_ACTIVE_JS = (f"() => {{const e=({_FOCUS_JS})();"
              f"return e&&(self===top||document.hasFocus())?({_EL_JS})(e):null;}}")


class ExternalBatchError(ToolError):
    """fill_form stopped on first failure or risk; reports the completed prefix."""
    def __init__(self, code: str, msg: str, *, completed_refs: list[str],
                 failed_index: int, failed_ref: str) -> None:
        super().__init__(code, msg)
        self.completed_refs, self.failed_index, self.failed_ref = (
            list(completed_refs), failed_index, failed_ref)

def validate_external_url(url: str) -> str:
    parts = urlsplit(raw := (url or "").strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise _eb("url_forbidden", f"只允许 http(s) 网页：{raw[:80]}")
    return raw
def high_risk_control(info: dict[str, Any]) -> str | None:
    t = " ".join(str(info.get(k) or "") for k in _INFO_KEYS).strip()
    if info.get("risk") or _RISK_RE.search(t):
        return "高风险操作"
    return "提交表单" if info.get("is_submit") and not info.get("is_search_form") else None
def high_risk_submit(info: dict[str, Any] | None) -> str | None:
    if not info:
        return None
    if high_risk_control(info) or _RISK_RE.search(info.get("form_text") or ""):
        return "高风险操作"
    search = info.get("is_search_box") or info.get("is_search_form")
    return "提交表单" if info.get("in_form") and not search else None


class ExternalBrowserPage(ExternalBrowserSession):
    """BrowserHands-compatible thin adapter over a connected external Chromium."""

    async def _active_info(self, frame: Any) -> dict[str, Any]:
        epoch, page = self._interrupt, self._page
        while True:
            info = await frame.evaluate(_ACTIVE_JS)
            self._dispatch_gate(epoch, page, info)
            if not info:
                raise self._wait_human("无法确认焦点控件来源")
            if role := info.get("action"):
                risky = frame.get_by_role(role, name=_RISK_RE)
                hit = await frame.locator(":focus").last.and_(risky).count()
                latest = await frame.evaluate(_ACTIVE_JS)
                self._dispatch_gate(epoch, page, latest)
                if info != latest:
                    raise self._wait_human("核验期间焦点控件已变化")
                info["risk"] = hit
            if info["tag"] != "IFRAME":
                return info
            frame = await self._child_frame(frame.evaluate_handle(_FOCUS_JS))
            self._target = (frame, self._nav[page])
    async def _control(self, loc, epoch, page, *, activate=True):
        try:
            raw = await loc.evaluate(_EL_JS, timeout=5_000)
            if activate and (role := raw.get("action")):
                raw["risk"] = await loc.and_(page.get_by_role(role, name=_RISK_RE)).count()
        except Exception as exc:
            self._dispatch_gate(epoch, page)
            raise _eb("ref_stale", "编号找不到，请重读 snapshot()") from exc
        self._dispatch_gate(epoch, page, raw)
        if activate and (step := high_risk_control(raw)):
            raise self._wait_human(step)
        return raw
    async def _run(self, coro: Any, page: Any = None, err: str = "", sec: Any = None,
                   *, key="", control=None, opening=None, frame=None) -> Any:
        epoch, started = self._interrupt, False
        async def dispatch():
            nonlocal started
            if page and opening is None:
                await self._verify_stamp(page, False, start=True)
            if opening is None and self._target and epoch is self._interrupt:
                await self._check_navigation(self._target)
            self._dispatch_gate(epoch, page, opening=opening)
            if key:
                try:
                    info = (await control.evaluate(_EL_JS, timeout=2_000) if control else
                            await asyncio.wait_for(self._active_info(frame), 2.0))
                except ToolError:
                    raise
                except Exception as exc:
                    self._dispatch_gate(epoch, page)
                    raise self._wait_human("无法确认焦点控件来源") from exc
                self._dispatch_gate(epoch, page, info)
                main = key.rsplit("+", 1)[-1].lower()
                if main in {"enter", "return", "numpadenter", "space", " "}:
                    risk = high_risk_control if main in {"space", " "} else high_risk_submit
                    if step := risk(info):
                        raise self._wait_human(step)
            elif control:
                await self._control(control, epoch, page)
            started = True
            return await coro
        # Navigation events must see this action's target as soon as it is in flight.
        previous, recheck = self._target, False
        if frame is not None:
            self._target = None if frame is page.main_frame else (frame, self._nav[page])
        self._navigating = opening is not None
        op, wake = asyncio.create_task(dispatch()), asyncio.create_task(epoch.wait())
        self._inflight.add(op)
        try:
            _, pending = await asyncio.wait((op, wake), return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await self._try(asyncio.gather(*pending, return_exceptions=True), 1.0)
        finally:
            self._inflight.discard(op)
            wake.cancel()
            op.cancel()
            if not started:
                coro.close()
                if (frame is not None and page is self._page and self.state == "acting"
                        and epoch is self._interrupt):
                    # Events for the restored target were not tracked while this one held it.
                    self._target = previous
                    if previous and previous[0].is_detached():
                        self._detached(previous[0])
                    recheck = bool(previous) and previous[1] != self._nav[page]
            self._navigating = False
            if page and opening is None and not page.is_closed():
                await self._try(page.evaluate(_WATCH_JS, -1), 1.0, 0)
        try:
            op.done() and not op.cancelled() and op.exception()
            if ((started or recheck) and opening is None and self._target
                    and self.state == "acting" and epoch is self._interrupt):
                await self._check_navigation(self._target)
            self._dispatch_gate(epoch, page)
            return op.result()
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - never chain a raw Playwright call log
            values = [*self._pws, *self._typed, *(sec or ())]
            d = _b._mask_action_values(str(exc), values + [" ".join(v.split()) for v in values])
            raise _eb("action_failed", f"{err}：{d}" if err else d) from None
    async def _prepare_ref(self, ref: str) -> tuple[Any, Any, dict[str, Any], Any]:
        page, token = self._guard(True), (ref or "").strip()
        await self._verify_stamp(page, True)
        if not _b.REF_RE.fullmatch(token):
            raise ToolError("tool.invalid_arguments", "ref 必须是快照里的编号，例如 e8")
        loc = page.locator(f"aria-ref={token}")
        raw = await self._control(loc, self._interrupt, page, activate=False)
        frame = page.main_frame
        if raw.get("tag") == "IFRAME" or token.startswith("f"):
            frame = await self._child_frame(
                loc.element_handle(timeout=5_000), raw.get("tag") != "IFRAME")
        return page, loc, raw, frame
    async def _sel(self, loc: Any, val: Any) -> None:
        vals = [str(v) for v in (val if isinstance(val, list) else [val])]
        try:
            await loc.select_option(vals, timeout=5_000)
        except _pw.Error as exc:
            logger.debug("select_option by value failed, retrying label: %s", exc)
            await loc.select_option(label=vals, timeout=5_000)

    async def tabs(self, action: str = "list", index: int = 0) -> list[dict[str, Any]]:
        self._guard()
        if (verb := (action or "list").strip().lower()) == "close":
            raise _eb("close_tab_forbidden", "外部浏览器禁止关闭老师标签页")
        if verb not in {"list", "select"}:
            raise ToolError("tool.invalid_arguments", "tabs 的 action 只支持 list / select")
        if verb == "select":
            self._guard(True)
            pages = self._open_pages()
            if not 0 <= (idx := int(index)) < len(pages):
                msg = f"没有第 {index} 个标签页（共 {len(pages)} 个）"
                raise ToolError("tool.invalid_arguments", msg)
            if (target := pages[idx]) is not self._page:
                self._check_origin(str(target.url or ""), source="切换标签来源变化")
                self._target, self._page, self._stamp, self._needs_reread = None, target, None, True
                self.page_token += 1
            await self._run(target.bring_to_front(), target, "切标签失败")
        return [{"index": i, "url": str(p.url or ""), "current": p is self._page,
                 "title": (await self._ptitle(p))[:120]} for i, p in enumerate(self._open_pages())]

    async def navigate(self, url: str) -> None:
        self._guard()
        target, page = validate_external_url(url), self._guard(True)
        self._check_origin(target, source="导航到未授权来源")
        await self._run(page.goto(target, **_NAV), page, "打开页面失败", opening=target)
        self._stamp = None
        self._last_url = validate_external_url(str(page.url or ""))
    async def navigate_back(self) -> None:
        page, before = self._guard(True), str(self._page.url or "")
        back = page.go_back(wait_until="commit", timeout=30_000)
        res = await self._run(back, page, "返回失败", opening="")
        if res is None and str(page.url or "") == before:
            raise _eb("action_failed", "这个标签页没有上一页")
        self._stamp = None
    async def click_ref(self, ref: str, *, double: bool = False) -> None:
        page, loc, info, frame = await self._prepare_ref(ref)
        if step := high_risk_control(info):
            raise self._wait_human(step)
        click = loc.dblclick if double else loc.click
        await self._run(click(timeout=5_000), page, "点不到元素", control=loc, frame=frame)
    async def hover_ref(self, ref: str) -> None:
        page, loc, _, frame = await self._prepare_ref(ref)
        await self._run(loc.hover(timeout=5_000), page, "移不到元素上", frame=frame)
    async def select_ref(self, ref: str, values: list[str]) -> None:
        page, loc, _, frame = await self._prepare_ref(ref)
        await self._run(self._sel(loc, values), page, "下拉框选项选不进去", frame=frame)
    async def type_ref(self, ref: str, text: str, *, submit: bool, slowly: bool = False) -> None:
        page, loc, info, frame = await self._prepare_ref(ref)
        if submit and (step := high_risk_submit(info)):
            raise self._wait_human(step)
        t = loc.locator(_b.EDIT_HOST_XPATH) if info.get("inside_editable") else loc
        (self._pws if info.get("type") == "password" else self._typed).append(text)
        epoch = self._interrupt
        async def type_chars():
            await t.focus(timeout=5_000)
            for char in text:
                try:
                    focused = f"e=>document.hasFocus()&&e===({_FOCUS_JS})()&&self.origin"
                    origin = await t.evaluate(focused, timeout=5_000)
                except _pw.Error:
                    self._dispatch_gate(epoch, page)
                    raise self._wait_human("无法确认输入控件来源") from None
                self._dispatch_gate(epoch, page, {"frame_url": origin})
                await page.keyboard.type(char)
        op = type_chars() if slowly else t.fill(text, timeout=5_000)
        await self._run(op, page, "无法输入文字", [text], frame=frame)
        if submit:
            await self._run(t.press("Enter", timeout=5_000), page, "无法输入文字", [text],
                            key="Enter", control=t)
    async def fill_form(self, fields: list[dict[str, Any]]) -> None:
        self._guard(True)
        if not fields or len(fields) > _b.FILL_FORM_MAX:
            raise ToolError("tool.invalid_arguments", f"fields 要 1–{_b.FILL_FORM_MAX} 格")
        done: list[str] = []
        for idx, f in enumerate(fields):
            ref, val = str(f.get("ref") or "").strip(), f.get("value")
            try:
                page, loc, info, frame = await self._prepare_ref(ref)
                tag, kind, role = (str(info.get(k) or "").lower() for k in ("tag", "type", "role"))
                if tag == "input" and kind == "file":
                    raise self._wait_human("上传文件")
                chk = kind in {"checkbox", "radio"} or role in _b.CHECK_ROLES
                if (chk or info.get("is_submit") or tag == "button" or kind in {"submit", "button"}
                        or role in {"button", "link"}) and (step := high_risk_control(info)):
                    raise self._wait_human(step)
                if chk:
                    coro, sec = loc.set_checked(_b.is_checked_value(val), timeout=5_000), None
                elif tag == "select":
                    coro, sec = self._sel(loc, val), None
                else:
                    txt = "" if val is None else str(val)
                    (self._pws if kind == "password" else self._typed).append(txt)
                    coro, sec = loc.fill(txt, timeout=5_000), [txt]
                await self._run(coro, page, "填写失败", sec,
                                control=loc if chk else None, frame=frame)
                done.append(ref)
            except ToolError as exc:
                msg = f"第 {idx + 1} 格（{ref}）停止，前 {len(done)} 格已完成：{exc.message}"
                raise ExternalBatchError(exc.code, msg, completed_refs=done,
                                         failed_index=idx, failed_ref=ref) from exc
    async def press_key(self, key: str) -> None:
        page, token = self._guard(True), key or ""
        if not token or len(token) > 32:
            raise ToolError("tool.invalid_arguments", "key 必须是按键名，例如 Enter / Tab")
        await self._verify_stamp(page, False)
        await self._run(page.keyboard.press(token), page, "按键失败",
                        key=token, frame=page.main_frame)
    async def wait_for(self, *, text: str = "", text_gone: str = "", seconds: float = 0.0) -> None:
        page, sec = self._guard(True), max(0.0, min(float(seconds or 0.0), _b.WAIT_MAX_S))
        ms = int((sec or _b.WAIT_MAX_S) * 1000)
        if not text and not text_gone:
            await self._run(asyncio.sleep(sec), err="等待超时")
        for s, st in ((text, "visible"), (text_gone, "hidden")):
            if s:
                wait = page.get_by_text(s).first.wait_for(state=st, timeout=ms)
                await self._run(wait, err="超时")
    async def upload_files(self, ref: str, files: list[tuple[str, str, bytes]]) -> None:
        self._guard(True)
        if not self.allow_upload:
            raise self._wait_human("上传本地文件")
        payload = _g.upload_payload(files)
        page, loc, info, frame = await self._prepare_ref(ref)
        if step := high_risk_control(info):
            raise self._wait_human(step)
        tag = str(info.get("tag") or "").upper()
        kind = str(info.get("type") or "").lower()
        role = str(info.get("role") or "").lower()
        is_input = tag == "INPUT" and kind == "file"
        if is_input:
            op = loc.set_input_files(payload, timeout=5_000)
            await self._run(op, page, "传不上文件", control=loc, frame=frame)
            return
        if tag not in {"BUTTON", "A"} and role not in {"button", "link"}:
            raise _eb("action_failed", "传不上：这个元素不是文件框，也不是选文件按钮")
        epoch = self._interrupt
        async def _pick() -> _pw.FileChooser:
            binding = await loc.evaluate_handle(_g.CHOOSER_JS, timeout=5_000)
            try:
                async with page.expect_file_chooser(timeout=5_000) as fc:
                    await self._control(loc, epoch, page)
                    await loc.click(timeout=5_000)
                chooser = await fc.value
                try:
                    field = chooser.element
                    origin = await field.evaluate("self.origin")
                    self._dispatch_gate(epoch, page, {"frame_url": origin})
                    if not await binding.evaluate("(b, e) => b.file === e", field):
                        self._dispatch_gate(epoch, page)
                        raise self._wait_human("无法确认文件框与所选按钮的关联")
                except (_pw.Error, RuntimeError):
                    self._dispatch_gate(epoch, page)
                    raise self._wait_human("无法确认文件框来源或关联") from None
                return chooser
            finally:
                await binding.evaluate("b => b.abort()")
                await binding.dispose()
        chooser = await self._run(_pick(), page, "选文件失败", control=loc, frame=frame)
        await self._run(chooser.set_files(payload, timeout=5_000), page, "传不上文件")

    async def page_file(self, files: list[tuple[str, str, bytes]]) -> dict[str, Any]:
        self._guard()
        raise _eb("tool_disabled", "外部浏览器模式下禁用 page_file")
    async def page_fn(self, fn: str, args: list[Any]) -> Any:
        self._guard()
        raise _eb("tool_disabled", "外部浏览器模式下禁用 page_fn")

async def connect_external_browser(
    cdp_url: str, *, headers: dict[str, str] | None = None, timeout_ms: int = 15_000,
    on_disconnect: Callable[[str], Any] | None = None,
    allow_upload: bool = False) -> ExternalBrowserPage:
    pw = await _pw.async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url, headers=headers, timeout=timeout_ms)
    except Exception as exc:
        await pw.stop()
        raise _eb("connect_failed", f"连不上外部浏览器：{exc}") from exc
    return ExternalBrowserPage(browser, playwright=pw, on_disconnect=on_disconnect,
                               allow_upload=allow_upload)
