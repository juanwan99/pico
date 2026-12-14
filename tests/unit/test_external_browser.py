"""Unit tests for ExternalBrowserPage (pico#1682: control states, risk, re-read, batch)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pico_orchestrator.gateway import ToolError
from sandbox_worker.browser import BrowserHands
from sandbox_worker.external_browser import (
    ExternalBrowserPage,
)


class FakeDialog:
    def __init__(self, dialog_type: str, message: str) -> None:
        self.type = dialog_type
        self.message = message
        self.accepted = False
        self.dismissed = False

    async def accept(self, *_args: Any, **_kwargs: Any) -> None:
        self.accepted = True

    async def dismiss(self) -> None:
        self.dismissed = True


class FakeLocator:
    def __init__(self, page: FakePage, ref: str) -> None:
        self.page = page
        self.ref = ref
        self.first = self

    async def evaluate(self, _script: str, **_kwargs: Any) -> dict[str, Any]:
        info = self.page.elements.get(self.ref)
        if info is None:
            raise RuntimeError(f"missing ref {self.ref}")
        return dict(info)

    async def click(self, **_kwargs: Any) -> None:
        self.page.actions.append(("click", self.ref))
        hook = self.page.click_hooks.get(self.ref)
        if hook is not None:
            await hook()

    async def dblclick(self, **_kwargs: Any) -> None:
        self.page.actions.append(("dblclick", self.ref))

    async def hover(self, **_kwargs: Any) -> None:
        self.page.actions.append(("hover", self.ref))

    async def fill(self, text: str, **_kwargs: Any) -> None:
        if self.ref in self.page.fail_refs:
            raise RuntimeError(f"cannot fill {self.ref}")
        self.page.actions.append(("fill", self.ref, text))
        self.page.values[self.ref] = text
        if self.page.internal_depth == 0:
            self.page.human_seq += 1
        hook = self.page.after_fill_hooks.get(self.ref)
        if hook is not None:
            hook()

    async def press_sequentially(self, text: str, **_kwargs: Any) -> None:
        await self.fill(text)

    async def press(self, key: str, **_kwargs: Any) -> None:
        self.page.actions.append(("press", self.ref, key))

    async def set_checked(self, checked: bool, **_kwargs: Any) -> None:
        self.page.actions.append(("check", self.ref, checked))
        self.page.values[self.ref] = checked

    async def select_option(self, values: Any = None, *, label: Any = None, **_kwargs: Any) -> None:
        chosen = label if label is not None else values
        self.page.actions.append(("select", self.ref, list(chosen)))
        self.page.values[self.ref] = list(chosen)

    async def set_input_files(self, files: Any, **_kwargs: Any) -> None:
        self.page.actions.append(("upload", self.ref, files))

    async def wait_for(self, **_kwargs: Any) -> None:
        await asyncio.sleep(10)

    def locator(self, _sub: str) -> FakeLocator:
        return self


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def press(self, key: str) -> None:
        self.page.actions.append(("key", key))


class FakeFrame:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    @property
    def url(self) -> str:
        return self.page.url

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        return await self.page.evaluate(script, arg)


class FakePage:
    def __init__(self, url: str = "http://intranet.test/form", title: str = "教务表单") -> None:
        self.url = url
        self._title = title
        self._closed = False
        self.closed_calls = 0
        self.brought_to_front = 0
        self.handlers: dict[str, list[Any]] = {}
        self.main_frame = FakeFrame(self)
        self.frames = [self.main_frame]
        self.keyboard = FakeKeyboard(self)
        self.snapshot_text = '- textbox "姓名" [ref=e1]\n- button "普通按钮" [ref=e2]'
        self.passwords: list[str] = []
        self.elements: dict[str, dict[str, Any]] = {
            "e1": {"tag": "INPUT", "type": "text", "text": "", "label": "姓名"},
            "e2": {"tag": "BUTTON", "type": "button", "text": "普通按钮"},
        }
        self.active_info: dict[str, Any] | None = None
        self.actions: list[tuple[Any, ...]] = []
        self.values: dict[str, Any] = {}
        self.fail_refs: set[str] = set()
        self.click_hooks: dict[str, Any] = {}
        self.after_fill_hooks: dict[str, Any] = {}
        self.human_seq = 0
        self.internal_depth = 0

    def is_closed(self) -> bool:
        return self._closed

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload: Any) -> None:
        for handler in list(self.handlers.get(event, [])):
            handler(payload)

    async def close(self) -> None:
        self.closed_calls += 1
        self._closed = True
        self.emit("close", self)

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def title(self) -> str:
        return self._title

    async def aria_snapshot(self, *, mode: str = "ai", timeout: int = 10_000) -> str:
        _ = (mode, timeout)
        return self.snapshot_text

    def locator(self, selector: str) -> FakeLocator:
        assert selector.startswith("aria-ref=")
        return FakeLocator(self, selector.removeprefix("aria-ref="))

    def get_by_text(self, _text: str) -> FakeLocator:
        return FakeLocator(self, "text")

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.emit("framenavigated", self.main_frame)

    async def go_back(self, **_kwargs: Any) -> object:
        self.url = "http://intranet.test/prev"
        self.emit("framenavigated", self.main_frame)
        return object()

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if "type=password" in script or 'type="password"' in script:
            return list(self.passwords)
        if "__picoExtWatch" in script:
            if arg is None:
                self.internal_depth = 0
            else:
                self.internal_depth = max(0, self.internal_depth + int(arg))
            return self.human_seq
        if "document.activeElement" in script:
            return dict(self.active_info) if self.active_info is not None else None
        raise AssertionError(f"unexpected evaluate script: {script[:80]}")


class FakeContext:
    def __init__(self, pages: list[FakePage] | None = None) -> None:
        self.pages = list(pages or [])
        self.closed_calls = 0
        self.storage_state_calls = 0
        self.handlers: dict[str, list[Any]] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def add_page(self, page: FakePage) -> None:
        self.pages.append(page)
        for handler in list(self.handlers.get("page", [])):
            handler(page)

    async def close(self) -> None:
        self.closed_calls += 1

    async def storage_state(self) -> dict[str, Any]:
        self.storage_state_calls += 1
        return {}


class FakeBrowser:
    def __init__(self, contexts: list[FakeContext] | None = None) -> None:
        self.contexts = list(contexts or [])
        self.close_calls = 0
        self.handlers: dict[str, list[Any]] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def emit_disconnected(self) -> None:
        for handler in list(self.handlers.get("disconnected", [])):
            handler(self)

    async def close(self) -> None:
        self.close_calls += 1
        self.emit_disconnected()


def _make_ext(
    pages: list[FakePage] | None = None, *, on_disconnect: Any = None
) -> tuple[ExternalBrowserPage, FakeBrowser, FakeContext, FakePage]:
    page = pages[0] if pages else FakePage()
    ctx = FakeContext(pages if pages is not None else [page])
    browser = FakeBrowser([ctx])
    ext = ExternalBrowserPage(browser, on_disconnect=on_disconnect)
    return ext, browser, ctx, page



@pytest.mark.asyncio
async def test_cdp_disconnect_marks_disconnected_and_fires_once() -> None:
    reasons: list[str] = []
    ext, browser, _ctx, _page = _make_ext(on_disconnect=reasons.append)
    ext.begin_control()
    browser.emit_disconnected()
    assert ext.state == "stopped"
    assert reasons == ["disconnected"]
    with pytest.raises(ToolError) as err:
        await ext.snapshot()
    assert err.value.code == "external_browser.disconnected"
    await ext.close()
    assert reasons == ["disconnected"]


@pytest.mark.asyncio

def test_implements_browser_hands_protocol() -> None:
    expected = {
        name for name, val in vars(BrowserHands).items()
        if not name.startswith("_") and callable(val)
    }
    for name in expected | {"title", "close"}:
        assert callable(getattr(ExternalBrowserPage, name, None)), f"missing {name}"
    assert hasattr(ExternalBrowserPage, "url")


