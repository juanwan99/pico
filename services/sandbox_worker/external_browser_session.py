"""External Chromium session, page events and read-only observations."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pico_orchestrator.gateway import ToolError
from playwright import async_api as _pw

from sandbox_worker import browser as _b
from sandbox_worker import external_browser_guard as _g
from sandbox_worker.external_browser_js import FOCUS_JS

logger = logging.getLogger(__name__)
ControlState = Literal["observing", "acting", "waiting_human", "stopped"]
HUMAN_REQUIRED_CODE, SECRET_MASK, _EVAL_ERR = _b.HUMAN_REQUIRED_CODE, _b.SECRET_MASK, object()
_WATCH_JS = """(delta, focus) => {
  if (!window.__picoExtWatch) {
    const s = {seq: 0, internal: 0, pendingChange: new WeakSet()};
    s.watch = event => {
      const path = event.composedPath(), target = path[0];
      // Moving to the next field commits the previous input on blur.
      const commit = event.type === 'change' && s.pendingChange.delete(target);
      if (event.type === 'input') s.pendingChange.add(target);
      // Native radio navigation sends keydown to the old option and input to the new one.
      if (event.type === 'keydown' && target === s.field && event.key.startsWith('Arrow')
          && target.type === 'radio' && target.name) s.radio = target;
      const moved = event.type === 'input' && s.radio && target.type === 'radio'
        && target.name === s.radio.name && target.form === s.radio.form
        && target.getRootNode() === s.radio.getRootNode() && target.matches(':focus:checked');
      const own = target === s.field || (event.type === 'pointerdown' && path.includes(s.field));
      if (!s.internal || (!own && !commit && !moved)) s.seq++;
    };
    window.__picoExtWatch = s;
  }
  const s = window.__picoExtWatch;
  """ + _g._DEEP_JS + """
  const docs = (doc, out = []) => {
    out.push(doc);
    for (const frame of deep(doc, 'iframe,frame'))
      if (frame.contentDocument) docs(frame.contentDocument, out);
    return out;
  };
  const live = delta === null || delta >= 0 ? docs(document) : [];
  if (delta === null) {
    s.docs = new WeakSet(live);
    for (const doc of live) {
      if (doc.defaultView) doc.defaultView.__picoExtWatch = s;
      // A field edited before the snapshot can still fire change on blur.
      const field = focus(doc);
      if (field?.matches('input,textarea')) s.pendingChange.add(field);
      for (const type of ['pointerdown', 'keydown', 'input', 'change'])
        doc.addEventListener(type, s.watch, true);
    }
  }
  s.internal = delta === null ? 0 : Math.max(0, s.internal + delta);
  if (!s.internal) s.field = s.radio = null;
  if (delta >= 0 && (s.docs ? live.some(doc => !s.docs.has(doc)) : delta === 0)) return null;
  return s.seq;
}"""
_WATCH_SNAPSHOT_JS = f"() => ({_WATCH_JS})(null, {FOCUS_JS})"
# Only the structural attribute after a role/name is exempt from password masking.
_ROW_REF = re.compile(
    r'(?m)^ *- [\w-]+(?: "(?:[^"\\\n]|\\.)*")?(?: \[[^\]\n]*\])*? '
    rf'(\[ref={_b.REF_RE.pattern}\])')


def _eb(code: str, msg: str) -> ToolError:
    return ToolError(f"external_browser.{code}", msg)


class ExternalBrowserSession:
    """Track control and origin scope for a connected browser."""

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
        self._password_refs: list[str] = []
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
        if self._target and frame is self._target[0] and self.state == "acting":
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
            target = self._target
            if not target or frame is not target[0]:
                return
            # A snapshot refresh must not reset the main-frame history at selection.
            if (not self._inflight or self._navigating) and target[1] == self._nav[page]:
                return
            if not origin or self._origins.is_allowed(origin):
                return self._check_navigation(target)
        if not self._origins.is_allowed(origin):
            self._wait_human(f"页面来源变化：{origin or '未知'}")
    async def _check_navigation(self, target: tuple[Any, int]) -> None:
        frame, _ = target
        epoch = self._interrupt
        try:
            origin = await asyncio.wait_for(frame.evaluate("self.origin"), 1.5)
        except (_pw.Error, TimeoutError):
            origin = ""
        if (epoch is self._interrupt and target is self._target and self.state == "acting"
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
        return frame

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
            stale = seq is _EVAL_ERR or (
                stamp is not None and (not isinstance(seq, int) or cur != stamp)
            )
        self._dispatch_gate(epoch, page)
        if stale:
            self._stamp, self._needs_reread = None, True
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

    async def _ptitle(self, p: Any, timeout: float = 1.5) -> str:
        blocked = not p or p.is_closed() or (p is self._page and self.pending_dialog)
        return "" if blocked else str(await self._try(p.title(), timeout, "") or "")

    def take_dialogs(self) -> list[str]:
        out, self._dialogs = self._dialogs, []
        return out
    def take_password_refs(self) -> list[str]:
        out, self._password_refs = self._password_refs, []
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
        self._stamp, self._needs_reread = None, True
        try:
            seq = await asyncio.wait_for(page.evaluate(_WATCH_SNAPSHOT_JS), 1.5)
            stamp = (page, page.url, self._nav[page], seq)
            before = await passwords()
            text = str(await page.aria_snapshot(mode="ai", timeout=10_000) or "")
            after = await passwords()
            current = await asyncio.wait_for(page.evaluate(_WATCH_JS, 0), 1.5)
        except (_pw.Error, RuntimeError, TimeoutError):
            self._guard()
            raise _eb("snapshot_failed", "未能生成外部页面快照") from None
        if (origin != self._check_origin(page.url) or before != after or not isinstance(seq, int)
                or stamp != (self._page, page.url, self._nav[page], current)):
            raise _eb("snapshot_failed", "页面已变化，已拒绝快照")
        parts, start = [], 0
        for match in _ROW_REF.finditer(text):
            parts.extend((_b._mask_action_values(text[start:match.start(1)], self._pws), match[1]))
            start = match.end()
        parts.append(_b._mask_action_values(text[start:], self._pws))
        text = _b.mask_typed_box_values("".join(parts), self._typed)
        text = _g.wrap_untrusted(origin, text, _b.SNAPSHOT_MAX_CHARS)
        self.refs.update(text, page=page)
        self._last_url, self._needs_reread = str(page.url or ""), False
        self._stamp = stamp
        return text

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
