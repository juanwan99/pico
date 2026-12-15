"""Thin CDP adapter over the teacher's external Chromium (pico#1682)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from pico_orchestrator.gateway import ToolError
from playwright import async_api as _pw

from sandbox_worker import browser as _b
from sandbox_worker import external_browser_guard as _g

logger = logging.getLogger(__name__)
ControlState = Literal["observing", "acting", "waiting_human", "stopped"]
HUMAN_REQUIRED_CODE, SECRET_MASK, _EVAL_ERR = _b.HUMAN_REQUIRED_CODE, _b.SECRET_MASK, object()
_NAV: dict[str, Any] = {"wait_until": "domcontentloaded", "timeout": 30_000}
_INFO_KEYS = ("text", "value", "aria_label", "title", "label", "name")
_RISK_RE = re.compile(
    _b.HANDOFF_RE.pattern + "|"
    r"发送|群发|提交|递交|上报|发布|发表|删除|清空|注销|作废|授权|允许访问|绑定账号|"
    r"\b(?:send|submit|publish|delete|remove|destroy|authorize|grant|approve|consent)\b",
    re.IGNORECASE)
_WATCH_JS = (
    "(d)=>{const g=window;if(!g.__picoExtWatch){const s={seq:0,internal:0};const b=()=>{if(!s."
    "internal)s.seq+=1;};for(const e of['pointerdown','keydown','input','change'])document."
    "addEventListener(e,b,true);g.__picoExtWatch=s;}const s=g.__picoExtWatch;s.internal=d===null?"
    "0:Math.max(0,s.internal+d);return s.seq;}")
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
# Only the structural attribute after a role/name is exempt from password masking.
_ROW_REF = re.compile(
    r'(?m)^ *- [\w-]+(?: "(?:[^"\\\n]|\\.)*")?(?: \[[^\]\n]*\])*? '
    rf'(\[ref={_b.REF_RE.pattern}\])')
_FOCUS_JS = """() => {
  let e = document.activeElement;
  while (e?.shadowRoot?.activeElement) e = e.shadowRoot.activeElement;
  return e;
}"""
_ACTIVE_JS = (f"() => {{const e=({_FOCUS_JS})();"
              f"return e&&(self===top||document.hasFocus())?({_EL_JS})(e):null;}}")

def _eb(code: str, msg: str) -> ToolError:
    return ToolError(f"external_browser.{code}", msg)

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

class ExternalBrowserPage:
    """BrowserHands-compatible thin adapter over a connected external Chromium."""

    def __init__(self, browser: Any, *, playwright: Any = None,
                 on_disconnect: Callable[[str], Any] | None = None,
                 allow_upload: bool = False) -> None:
        self._browser, self._pw, self._on_disconnect = browser, playwright, on_disconnect
        self.allow_upload = bool(allow_upload)
        self.state: ControlState = "observing"
        self.stop_reason = self.pending_dialog = self._stamp = self._page = None
        self._disconnected, self._needs_reread, self._waiting_reason = False, False, ""
        self._dialogs, self._typed, self.refs, self.page_token = [], [], _b.RefBook(), 0
        self._target, self._pws, self._navigating = None, [], False
        self._ctxs, self._watched, self._nav = set(), set(), {}
        self._inflight, self._bg, self._interrupt = set(), set(), asyncio.Event()
        self._open_pages()
        self.page_token, self._last_url = 0, (str(self._page.url or "") if self._page else "")
        self._origins = _g.OriginScope(self._last_url)
        browser.on("disconnected", lambda *_: self.stop("disconnected", disconnected=True))

    @property
    def url(self) -> str:
        if self.state != "stopped" and self._page and not self._page.is_closed():
            self._last_url = str(self._page.url or "")
        return self._last_url

    def _watch(self, p: Any) -> Any:
        if p not in self._watched:
            self._watched.add(p)
            self._nav[p] = 0
            p.on("dialog", self._on_dialog)
            p.on("close", lambda _=p: self._on_close(p))
            p.on("framedetached", self._detached)
            p.on("framenavigated", lambda frame: self._navigated(p, frame))
        if not self._page or self._page.is_closed():
            self._page, self.page_token = p, self.page_token + 1
        return p
    def _open_pages(self) -> list[Any]:
        for c in getattr(self._browser, "contexts", None) or ():
            if c not in self._ctxs:
                self._ctxs.add(c)
                c.on("page", self._watch)  # Never auto-close teacher tabs > 8 (B16).
        return [self._watch(p) for c in self._ctxs
                for p in (getattr(c, "pages", None) or ()) if not p.is_closed()]
    def _detached(self, frame: Any) -> None:
        if frame is self._target and self.state == "acting":
            self._target = None
            if not self._navigating:
                self._wait_human("目标子框架已脱离，无法确认来源")
    def _navigated(self, page: Any, frame: Any) -> Awaitable[None] | None:
        if frame is page.main_frame:
            self._nav[page] += 1
        if page is not self._page or self.state != "acting":
            return
        origin = _g.origin_of(frame.url)
        if frame is not page.main_frame:
            if frame is not self._target:
                return
            if not origin or self._origins.is_allowed(origin):
                return self._check_navigation(frame)
        if not self._origins.is_allowed(origin):
            self._wait_human(f"页面来源变化：{origin or '未知'}")
    async def _check_navigation(self, frame: Any) -> None:
        epoch = self._interrupt
        try:
            origin = await asyncio.wait_for(frame.evaluate("self.origin"), 1.5)
        except (_pw.Error, TimeoutError):
            origin = ""
        if (epoch is self._interrupt and frame is self._target and self.state == "acting"
                and not self._origins.is_allowed(origin)):
            self._wait_human(f"子框架来源变化：{origin or '未知'}")
    def _on_close(self, p: Any) -> None:
        self._watched.discard(p)
        self._nav.pop(p, None)
        if p is self._page:
            self._target, self._page = None, rest[-1] if (rest := self._open_pages()) else None
            self._stamp, self._needs_reread, self.page_token = None, True, self.page_token + 1
    def _on_dialog(self, d: Any) -> None:
        # Leave modal dialog pending for the teacher: never accept() or dismiss() (B09).
        # The modal blocks inspection of passwords entered since the last snapshot.
        self.pending_dialog = note = f"{d.type}: 请在浏览器中查看并处理弹窗"
        self._dialogs.append(note)
        if self.state != "stopped":
            self._wait_human(f"页面弹窗（{note}）")

    def _guard(self, acting: bool = False) -> Any:
        if self.state == "stopped":
            c = "disconnected" if self._disconnected else "stopped"
            raise _eb(c, f"外部浏览器会话已停止（{self.stop_reason or c}）")
        if not acting:
            return None
        if self.state == "observing":
            raise _eb("control_required", "观察态不能动手，请先 begin_control()")
        if self.state == "waiting_human":
            raise _eb("waiting_human", f"正等待老师处理（{self._waiting_reason}）")
        if not self._page or self._page.is_closed():
            raise _eb("no_page", "当前浏览器没有可操作的网页标签")
        return self._page
    def _wait_human(self, step: str) -> ToolError:
        self._guard()
        self._interrupt.set()
        self._target = None
        self.state, self._waiting_reason, self._stamp, self._needs_reread = (
            "waiting_human", step, None, True)
        return ToolError(HUMAN_REQUIRED_CODE, f"这一步（{step}）需老师亲自处理，完成后再继续。")
    def _check_origin(self, url: str, *, source: str = "页面来源变化") -> str:
        self._guard()
        origin = _g.origin_of(url)
        if not origin:
            raise self._wait_human("无法确认页面来源")
        if not self._origins.is_allowed(origin):
            raise self._wait_human(f"{source}：{self._origins.current or '未知'} → {origin}")
        self._origins.current = origin
        return origin
    async def _child_frame(self, lookup: Awaitable[Any], owner: bool = False) -> Any:
        epoch, page = self._interrupt, self._page
        try:
            handle = await lookup
            try:
                frame = await (handle.owner_frame() if owner else handle.content_frame())
            finally:
                await handle.dispose()
            url = await frame.evaluate("self.origin")
        except Exception as exc:
            self._dispatch_gate(epoch, page)
            raise self._wait_human("无法确认子框架来源") from exc
        self._dispatch_gate(epoch, page, {"frame_url": url})
        self._target = frame
        return frame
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
    def authorize_origin(self, origin: str) -> str:
        self._guard()
        return self._origins.authorize(origin)
    def begin_control(self) -> None:
        self._guard()
        if self.state == "waiting_human":
            raise _eb("waiting_human", "等待老师处理中，请调用 resume_after_human()")
        self.state = "acting"
    def release_control(self) -> None:
        if self.state == "acting":
            self._interrupt.set()
            self.state, self._target = "observing", None
            self._interrupt = asyncio.Event()
    def resume_after_human(self, *, acting: bool = True) -> None:
        self._guard()
        self.pending_dialog, self._waiting_reason, self._stamp = None, "", None
        self._interrupt = asyncio.Event()
        self._needs_reread, self.state = True, ("acting" if acting else "observing")
    def stop(self, reason: str = "stopped", *, disconnected: bool = False) -> None:
        if self.state == "stopped":
            return
        self.state, self.stop_reason = "stopped", reason
        self._disconnected = disconnected or reason == "disconnected"
        self.pending_dialog, self._waiting_reason, self._stamp = None, "", None
        self._interrupt.set()
        for t in list(self._inflight):
            t.cancel()
        cb, self._on_disconnect = self._on_disconnect, None
        if cb and hasattr(res := cb(reason), "__await__"):
            self._bg.add(t := asyncio.get_running_loop().create_task(self._try(res, 30.0)))
            t.add_done_callback(self._bg.discard)
    async def close(self) -> None:
        """Disconnect CDP only — never close the teacher's tabs or context (B16)."""
        self.stop("closed")
        pw, self._pw = self._pw, None
        for obj, m in ((self._browser, "close"), (pw, "stop")):
            if obj is not None:
                await self._try(getattr(obj, m)(), 5.0)
        await asyncio.gather(*list(self._bg), return_exceptions=True)

    async def _try(self, coro: Awaitable[Any], timeout: float = 1.5, default: Any = None) -> Any:
        try:
            return await asyncio.wait_for(coro, timeout)
        except Exception:
            logger.debug("external best-effort call failed", exc_info=True)
            return default
    async def _verify_stamp(self, page: Any, req: bool, *, start=False) -> None:
        epoch, stamp = self._interrupt, self._stamp
        stale = self._needs_reread or (req and self._stamp is None)
        if start or (not stale and stamp is not None):
            seq = await self._try(page.evaluate(_WATCH_JS, int(start)), 1.5, _EVAL_ERR)
            cur = (page, str(page.url or ""), self._nav.get(page, 0), seq)
            stale = not isinstance(seq, int) or (stamp is not None and cur != stamp)
        self._dispatch_gate(epoch, page)
        if stale:
            self._stamp = None
            raise _eb("page_changed", "页面已变化或尚未读取，请先重读 snapshot()")
    def _dispatch_gate(self, epoch, page, info=None, *, opening=None):
        if self.state == "waiting_human":
            raise ToolError(HUMAN_REQUIRED_CODE, f"{self._waiting_reason}，请老师处理")
        current = self._guard(True)
        if epoch is not self._interrupt:
            raise _eb("control_required", "本次授控已结束，请重新操作")
        if page and page is not current:
            raise _eb("page_changed", "页面已变化，请先重读 snapshot()")
        self._check_origin(opening if opening and current.url == "about:blank" else current.url)
        if info and "frame_url" in info and not self._origins.is_allowed(
                origin := _g.origin_of(info["frame_url"])):
            raise self._wait_human(f"元素来源未授权或无法确认：{origin or '未知'}")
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
                   *, key="", control=None, opening=None) -> Any:
        epoch, started = self._interrupt, False
        async def dispatch():
            nonlocal started
            if page and opening is None:
                await self._verify_stamp(page, False, start=True)
            if self._target and epoch is self._interrupt:
                await self._check_navigation(self._target)
            self._dispatch_gate(epoch, page, opening=opening)
            if key:
                try:
                    info = (await control.evaluate(_EL_JS, timeout=2_000) if control else
                            await asyncio.wait_for(self._active_info(page.main_frame), 2.0))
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
            started, self._navigating = True, opening is not None
            return await coro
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
            self._navigating = False
            if page and opening is None and not page.is_closed():
                await self._try(page.evaluate(_WATCH_JS, -1), 1.0, 0)
        try:
            op.done() and not op.cancelled() and op.exception()
            if self._target and self.state == "acting" and epoch is self._interrupt:
                await self._check_navigation(self._target)
            self._dispatch_gate(epoch, page)
            return op.result()
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - never chain a raw Playwright call log
            values = [*self._pws, *self._typed, *(sec or ())]
            d = _b._mask_action_values(str(exc), values + [" ".join(v.split()) for v in values])
            raise _eb("action_failed", f"{err}：{d}" if err else d) from None
    async def _prepare_ref(self, ref: str) -> tuple[Any, Any, dict[str, Any]]:
        page, token = self._guard(True), (ref or "").strip()
        await self._verify_stamp(page, True)
        if not _b.REF_RE.fullmatch(token):
            raise ToolError("tool.invalid_arguments", "ref 必须是快照里的编号，例如 e8")
        loc = page.locator(f"aria-ref={token}")
        raw = await self._control(loc, self._interrupt, page, activate=False)
        if raw.get("tag") == "IFRAME" or token.startswith("f"):
            await self._child_frame(loc.element_handle(timeout=5_000), raw.get("tag") != "IFRAME")
        return page, loc, raw
    async def _sel(self, loc: Any, val: Any) -> None:
        vals = [str(v) for v in (val if isinstance(val, list) else [val])]
        try:
            await loc.select_option(vals, timeout=5_000)
        except _pw.Error as exc:
            logger.debug("select_option by value failed, retrying label: %s", exc)
            await loc.select_option(label=vals, timeout=5_000)
    async def _ptitle(self, p: Any, timeout: float = 1.5) -> str:
        blocked = not p or p.is_closed() or (p is self._page and self.pending_dialog)
        return "" if blocked else str(await self._try(p.title(), timeout, "") or "")

    def take_dialogs(self) -> list[str]:
        out, self._dialogs = self._dialogs, []
        return out
    async def title(self) -> str:
        self._guard()
        return await self._ptitle(self._page, 2.0)
    async def snapshot(self) -> str:
        self._guard()
        if not (page := self._page) or page.is_closed():
            return ""
        if self.pending_dialog:
            return f"（页面有未处理的弹窗「{self.pending_dialog}」，等待老师处理后再读取。）"
        origin = self._check_origin(str(page.url or ""), source="读取页面来源变化")
        async def passwords() -> list[str]:
            values = [v for f in page.frames
                      for v in await asyncio.wait_for(f.evaluate(_g.PASSWORD_VALUES_JS), 1.5)]
            normalized = (" ".join(v.split()) for v in (*self._pws, *values))
            self._pws = list(dict.fromkeys([*self._pws, *values, *normalized]))
            return values
        try:
            before = await passwords()
            text = str(await page.aria_snapshot(mode="ai", timeout=10_000) or "")
            after = await passwords()
        except (_pw.Error, RuntimeError, TimeoutError):
            self._guard()
            raise _eb("snapshot_failed", "未能生成外部页面快照") from None
        if origin != self._check_origin(page.url) or before != after:
            raise _eb("snapshot_failed", "页面已变化，已拒绝快照")
        parts, start = [], 0
        for match in _ROW_REF.finditer(text):
            parts.extend((_b._mask_action_values(text[start:match.start(1)], self._pws), match[1]))
            start = match.end()
        parts.append(_b._mask_action_values(text[start:], self._pws))
        text = _b.mask_typed_box_values("".join(parts), self._typed)
        text = _g.wrap_untrusted(origin, text, _b.SNAPSHOT_MAX_CHARS)
        seq = int(await self._try(page.evaluate(_WATCH_JS, None), 1.5, 0) or 0)
        self.refs.update(text, page=page)
        self._last_url, self._needs_reread = str(page.url or ""), False
        self._stamp = (page, self._last_url, self._nav.get(page, 0), seq)
        return text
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
        page, loc, info = await self._prepare_ref(ref)
        if step := high_risk_control(info):
            raise self._wait_human(step)
        click = loc.dblclick if double else loc.click
        await self._run(click(timeout=5_000), page, "点不到元素", control=loc)
    async def hover_ref(self, ref: str) -> None:
        page, loc, _ = await self._prepare_ref(ref)
        await self._run(loc.hover(timeout=5_000), page, "移不到元素上")
    async def select_ref(self, ref: str, values: list[str]) -> None:
        page, loc, _ = await self._prepare_ref(ref)
        await self._run(self._sel(loc, values), page, "下拉框选项选不进去")
    async def type_ref(self, ref: str, text: str, *, submit: bool, slowly: bool = False) -> None:
        page, loc, info = await self._prepare_ref(ref)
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
        await self._run(op, page, "无法输入文字", [text])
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
                page, loc, info = await self._prepare_ref(ref)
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
                await self._run(coro, page, "填写失败", sec, control=loc if chk else None)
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
        await self._run(page.keyboard.press(token), page, "按键失败", key=token)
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
        page, loc, info = await self._prepare_ref(ref)
        if step := high_risk_control(info):
            raise self._wait_human(step)
        tag = str(info.get("tag") or "").upper()
        kind = str(info.get("type") or "").lower()
        role = str(info.get("role") or "").lower()
        is_input = tag == "INPUT" and kind == "file"
        if is_input:
            op = loc.set_input_files(payload, timeout=5_000)
            await self._run(op, page, "传不上文件", control=loc)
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
        chooser = await self._run(_pick(), page, "选文件失败", control=loc)
        await self._run(chooser.set_files(payload, timeout=5_000), page, "传不上文件")
    async def screenshot_png(self) -> bytes:
        self._guard()
        page = self._page
        if not page or page.is_closed():
            raise _eb("no_page", "当前浏览器没有可操作的网页标签")
        if self.pending_dialog:
            raise ToolError(HUMAN_REQUIRED_CODE, f"页面弹窗（{self.pending_dialog}），交给老师。")
        origin = self._check_origin(page.url)
        boxes = await _g.collect_password_boxes(page)
        png = await _g.capture_png(page)
        if origin != self._check_origin(page.url) or boxes != await _g.collect_password_boxes(page):
            raise ToolError(_g.SCREENSHOT_FAILED, "页面已变化，已拒绝截图")
        return await asyncio.to_thread(_g.mask_password_boxes, png, *boxes)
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
