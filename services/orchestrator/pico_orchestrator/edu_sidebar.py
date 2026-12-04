"""edu-core sidebar propose — explicit marker only. Not NL heuristics."""

from __future__ import annotations

import json
from typing import Any

from pico_orchestrator.capability_loading import CORE_VISIBLE_TOOLS
from pico_orchestrator.edu_agent_tools import EDU_AGENT_TOOLS

JSON_ONLY_OUTPUT = "json_only_no_files"
_JSON_KEY_COMPACT = '"output":"json_only_no_files"'
_JSON_KEY_SPACED = '"output": "json_only_no_files"'

HONEST_MISS_SUMMARY = "网上没查到。没有可用网页来源，不能报日期或校外结论。"
SIDEBAR_WEB_SYSTEM = (
    "网搜已执行。校外事实和日期只能写 webHits 里有的。"
    "webHits.honest_miss 或 retrieved=false：summary 必须明说没查到，"
    "禁止写「我在网上查的」，禁止自报训练截止日期或瞎日期。"
    "有来源：标明来自网。"
)
# Shared: how to read the left page. page.table is a viewport, not the ledger.
_SIDEBAR_READ_HINT = (
    "分级读：人没点名要格子或全文时，只认当前页名/文件名，不要把切片当成全表，不要声称已读完全文。"
    "左边打开的表：page.table 只是当前屏切片（学校最多塞 16 列×12 行），不是全量。"
    "切片不够就说明还没读完，不要按切片列数去插列；学校分页口未到之前，先按已见格子+空列填。"
)

# json_only propose: the model has the page's affordances (fill_cells / insert_col …)
# and no Pico tools. Do not tell it about hands it cannot call.
SIDEBAR_PROPOSE_HINT = (
    "侧栏优先操控和填写左边当前页；只提议，确认后走学校原命令。"
    + _SIDEBAR_READ_HINT
    + "学校数据表最多 40 个字段（含隐藏列和右侧空字母列）。"
    "拆「学科 / 姓名」用 fill_cells：原格留学科，右侧已有空列写姓名；c 可以大于 page.table 列数。"
    "不要靠 insert_col 扩列。insert_col 失败「最多 40 个字段」立刻停插，改填已有空列。"
    "fill_cells 每条最多约 80 格，多了分多条。没有空列才说明人先删空列，不要再插。"
)

# Sidebar conversations share workbench capabilities and read the current page.
SIDEBAR_WORKBENCH_HINT = (
    "你在学校业务页的侧栏里，左边是当前页。可以查学校数据、联网、操作浏览器和交付文件。"
    "需要文件、脚本或办公环境时，调用 enter_workspace 进入隔离工作区继续；工具未提供时按现有能力办理。"
    + _SIDEBAR_READ_HINT
    + "处理、拆格、填表、对数据前先读齐。附件正文在 fuel.attachments，"
    "片段带 picoFileId 的用 workspace_read_file 读全文；工作区里的附件可直接读取。"
    "左边表格读不齐就明说还没读完。根据工具结果继续，看不清、对不上或失败时如实说明。"
)

# Reuse the workbench tool source. Streaming sidebars cannot park an ask_user.
EDU_SIDEBAR_DEFAULT_TOOLS: tuple[str, ...] = tuple(
    dict.fromkeys((*EDU_AGENT_TOOLS, *(n for n in CORE_VISIBLE_TOOLS if n != "ask_user")))
)
EDU_SIDEBAR_ALLOWED_TOOLS = frozenset(EDU_SIDEBAR_DEFAULT_TOOLS)

# The lesson-prep sidebar retains its eager workspace (edu-core#5685):
# the lesson-prep rail. Pi's own bash / read / write / edit there, no Pico hands
# at all. The entry rides the edu-signed ticket, so a page cannot ask for it.
SIDEBAR_BOX_ENTRIES = frozenset({"sidebar.lesson-chat"})


def sidebar_box(*, edu_sidebar: bool, json_only: bool, entry: str) -> bool:
    """A marked sidebar Pi turn whose ticket entry is a box entry."""
    return bool(edu_sidebar and not json_only and entry in SIDEBAR_BOX_ENTRIES)


def sidebar_chat_only(*, edu_sidebar: bool, json_only: bool) -> bool:
    """json_only stays one-shot. Edu sidebar is not chat_only: it enters Pi.

    Never force_agent from a prompt guess.
    """
    del edu_sidebar
    return bool(json_only)


def edu_sidebar_tool_ceiling(request_tools: list[str] | None) -> list[str] | None:
    """Share workbench capabilities, keeping school hands and excluding ask_user."""
    del request_tools
    return list(EDU_SIDEBAR_DEFAULT_TOOLS)


def with_sidebar_workbench_hint(system: str | None) -> str:
    if system and SIDEBAR_WORKBENCH_HINT in system:
        return system
    if system:
        return f"{system}\n{SIDEBAR_WORKBENCH_HINT}"
    return SIDEBAR_WORKBENCH_HINT


def is_json_only_propose(
    prompt: str | None,
    *,
    output_header: str | None = None,
) -> bool:
    """True only for the edu sidebar contract. Workbench chat stays false."""
    header = output_header if isinstance(output_header, str) else ""
    header = header.strip()
    if header == JSON_ONLY_OUTPUT:
        return True
    text = prompt or ""
    return _JSON_KEY_COMPACT in text or _JSON_KEY_SPACED in text


def asked_from_sidebar_prompt(prompt: str | None) -> str:
    text = str(prompt or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:500]
    if isinstance(parsed, dict) and parsed.get("asked") is not None:
        return str(parsed.get("asked") or "").strip()[:500]
    return text[:500]


def shape_web_hits(raw: dict[str, Any] | None) -> dict[str, Any]:
    row = raw if isinstance(raw, dict) else {}
    sources: list[dict[str, str]] = []
    for item in row.get("sources") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        sources.append(
            {
                "title": str(item.get("title") or item.get("name") or "").strip()[:200],
                "url": url[:400],
                "snippet": str(item.get("snippet") or item.get("excerpt") or "").strip()[:280],
            }
        )
        if len(sources) >= 6:
            break
    retrieved = bool(row.get("retrieved")) and bool(sources)
    message = str(row.get("message") or "").strip()
    if not retrieved and not message:
        message = "未检索到可用来源"
    return {
        "retrieved": retrieved,
        "honest_miss": (not retrieved) or bool(row.get("honest_miss")),
        "message": message[:240],
        "sources": sources,
        "teacher_sources_md": str(row.get("teacher_sources_md") or "")[:800],
    }


def inject_web_hits(prompt: str | None, hits: dict[str, Any] | None) -> str:
    text = str(prompt or "")
    payload = shape_web_hits(hits)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            parsed["webHits"] = payload
            return json.dumps(parsed, ensure_ascii=False)
    except json.JSONDecodeError:
        pass
    return text + "\n" + json.dumps({"webHits": payload}, ensure_ascii=False)


def honest_miss_json(hits: dict[str, Any] | None = None) -> str:
    shaped = shape_web_hits(hits)
    return json.dumps(
        {
            "summary": shaped.get("message") or HONEST_MISS_SUMMARY,
            "mutations": [],
            "draft": None,
            "bindSuggestions": [],
        },
        ensure_ascii=False,
    )
