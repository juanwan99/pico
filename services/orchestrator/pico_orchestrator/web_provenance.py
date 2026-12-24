"""Only a teacher's words and successful web results can supply an AI navigation URL."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml

from pico_orchestrator.delivery_policy import (
    delivery_basis_of,
    legacy_teacher_prompt,
    teacher_urls,
    turn_input_files,
    turn_teacher_prompt,
)
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.sandbox_session_event import SANDBOX_BROWSER_TOOLS
from pico_orchestrator.usage_hook import UsageBind, current_usage_bind
from pico_orchestrator.web_guard import parse_public_http_url
from pico_orchestrator.workbench_progress import _result_dict, tool_result_failed

logger = logging.getLogger(__name__)
# Playwright emits plain or double-quoted YAML. A bounded snapshot can end mid-value.
_SNAPSHOT_LINK = re.compile(r'^ *- /url: ("(?:[^"\\\n]|\\.)*"|[^"\n].*)$', re.MULTILINE)


def page_link(base: str, href: str) -> str:
    """Resolve an HTML href or Playwright /url property against the page."""
    try:
        url = urljoin(base, href.strip())
        parts = urlsplit(url)
    except ValueError:
        logger.debug("Invalid page link", exc_info=True)
        return ""
    return url if parts.scheme in {"http", "https"} and parts.hostname else ""


Address = tuple[str, str, str, str]


def address_key(url: str) -> Address:
    parts = urlsplit(url)
    default_port = ":443" if parts.scheme == "https" else ":80"
    host = parts.netloc.lower().removesuffix(default_port)
    return parts.scheme, host, parts.path or "/", parts.query


def _matches(target: Address, urls: Iterable[str]) -> bool:
    for url in urls:
        try:
            source = address_key(url)
        except ValueError:
            logger.debug("Invalid source URL", exc_info=True)
            continue
        if target == source or (
            target[0] == "https" and source[0] == "http" and target[1:] == source[1:]
        ):
            return True
    return False


def _result_urls(name: str, result: dict[str, Any]) -> Iterator[str]:
    if tool_result_failed(result) or result.get("honest_miss") or result.get("retrieved") is False:
        return
    if name == "web_search":
        items = result.get("sources")
    elif name == "web_fetch":
        if isinstance(result.get("url"), str):
            yield result["url"]
        items = result.get("links")
    elif name in SANDBOX_BROWSER_TOOLS and name != "sandbox_document_open":
        page = result.get("url")
        if isinstance(page, str) and page and result.get("kind", "browser") == "browser":
            yield page
            for href in _SNAPSHOT_LINK.findall(result.get("snapshot") or ""):
                yield page_link(page, yaml.safe_load(href) if href.startswith('"') else href)
        return
    else:
        return
    for item in items or ():
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            yield item["url"]


async def _in_ledger(bind: UsageBind, target: Address) -> bool:
    from app.db import EventRow, RunRow, TaskRow, session_factory
    from sqlalchemy import select

    scope = (
        TaskRow.conversation_id == bind.conversation_id
        if bind.conversation_id
        else RunRow.id == bind.run_id
    )
    runs = (
        select(RunRow.id, RunRow.token_usage_json, RunRow.prompt, TaskRow.source)
        .join(TaskRow, RunRow.task_id == TaskRow.id)
        .where(
            TaskRow.school_id == bind.school_id,
            TaskRow.membership_id == bind.membership_id,
            scope,
        )
    )
    async with session_factory()() as session:
        rows = (await session.execute(runs)).all()
        legacy_sidebar = {}
        for run in rows:
            basis = delivery_basis_of(run)
            if basis is not None:
                urls = teacher_urls(basis["teacher_prompt"], basis["input_files"])
            elif run.source == "mobile":
                urls = teacher_urls(run.prompt)
            elif run.source == "sidebar":
                legacy_sidebar[run.id] = run.prompt
                continue
            elif run.source is None and (bind.conversation_id or turn_teacher_prompt.get() is None):
                urls = teacher_urls(legacy_teacher_prompt(run.prompt))
            else:
                continue
            if _matches(target, urls):
                return True
        events = await session.execute(
            select(EventRow.run_id, EventRow.type, EventRow.payload_json)
            .where(
                EventRow.run_id.in_([run.id for run in rows]),
                EventRow.type.in_(
                    (
                        "tool.result",
                        "search.sources",
                        "run.steer",
                        "ui.prompt.begin",
                        "ui.prompt.end",
                    )
                ) | ((EventRow.type == "message.final") & EventRow.run_id.in_(legacy_sidebar)),
            )
            .order_by(EventRow.run_id, EventRow.seq)
        )
        options = {}
        for run_id, kind, raw in events:
            payload = json.loads(raw)
            name = payload.get("tool")
            if kind == "message.final":
                # Same display prompt as the sidebar conversation history.
                if payload.get("prompt"):
                    legacy_sidebar[run_id] = payload["prompt"]
                continue
            if kind == "ui.prompt.begin":
                options[run_id] = payload.get("options") or []
                continue
            if kind == "ui.prompt.end" or (kind == "run.steer" and "ask_event_id" in payload):
                answer = payload.get("answer")
                if not answer or answer in options.get(run_id, ()):
                    continue
                urls = teacher_urls(answer)
            elif kind == "run.steer":
                urls = teacher_urls(payload.get("text") or "")
            elif kind == "search.sources" and name == "web_search" and payload.get("retrieved"):
                urls = _result_urls(name, payload)
            elif (
                kind == "tool.result"
                and payload.get("ok")
                and (name in {"web_search", "web_fetch"} or name in SANDBOX_BROWSER_TOOLS)
            ):
                urls = _result_urls(name, _result_dict(payload.get("result")))
            else:
                continue
            if _matches(target, urls):
                return True
        for prompt in legacy_sidebar.values():
            if _matches(target, teacher_urls(legacy_teacher_prompt(prompt))):
                return True
    return False


async def require_url_source(url: str) -> None:
    parse_public_http_url(url)
    bind = current_usage_bind()
    # Teacher clicks and direct tool invocations have no agent run.
    if not bind or not bind.run_id:
        return
    target = address_key(url)
    prompt = turn_teacher_prompt.get()
    if prompt and _matches(target, teacher_urls(prompt, turn_input_files.get())):
        return
    # Pi can issue the next calls before tool_execution_end reaches the ledger.
    for name, result in reversed(bind.tool_results or ()):
        if _matches(target, _result_urls(name, result)):
            return
    if await _in_ledger(bind, target):
        return
    raise ToolError(
        "web.no_source",
        "该网址不是老师提供的，也不在搜索结果或已读网页中，未打开。可先搜索，或请老师提供网址。",
    )
