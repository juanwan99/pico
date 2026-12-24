"""T-AGENT-FACE-V1: map Pi tool events to Chinese progress; fail in Chinese."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.openai_compat import _sidebar_chat_only, _workbench_tool_step_line
from pico_orchestrator.true_pi.client import RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.user_errors import user_message_for_error
from pico_orchestrator.workbench_progress import (
    failed_write_user_message,
    workbench_tool_step_line,
)


def test_progress_lines_are_chinese_no_percent() -> None:
    assert workbench_tool_step_line("generate_pptx_document") == "正在写 PPT"
    assert workbench_tool_step_line("generate_docx_document") == "正在写 Word"
    assert workbench_tool_step_line("edit_docx_document") == "正在改 Word"
    assert workbench_tool_step_line("generate_image") == "正在出图"
    assert workbench_tool_step_line("generate_diagram") == "正在画结构图"
    assert workbench_tool_step_line("mystery_tool") == "正在调工具"
    assert workbench_tool_step_line("") == ""
    assert "%" not in workbench_tool_step_line("generate_docx_document")
    assert _workbench_tool_step_line("generate_docx_document") == "正在写 Word"


def test_sidebar_enters_pi_unless_json_only() -> None:
    assert _sidebar_chat_only(edu_sidebar=True, json_only=False) is False
    assert _sidebar_chat_only(edu_sidebar=False, json_only=False) is False
    assert _sidebar_chat_only(edu_sidebar=True, json_only=True) is True


def test_missing_word_is_chinese() -> None:
    msg = user_message_for_error(
        "找不到这份文件。请先在工作台上传原件再改。",
        code="artifact.not_found",
    )
    assert "找不到" in msg
    assert "Artifact" not in msg
    assert "not found" not in msg.lower()


def test_failed_write_ignored_when_a_write_succeeded() -> None:
    assert (
        failed_write_user_message(
            [
                ("generate_diagram", {"error": "语法不对", "code": "diagram.parse"}),
                ("workspace_write_file", {"title": "notes.md"}),
            ]
        )
        is None
    )


@pytest.mark.asyncio
async def test_tool_call_emits_chinese_step_line() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    state = EventMapState()
    await map_event(
        RpcEvent(
            {
                "type": "tool_execution_start",
                "toolName": "generate_docx_document",
                "toolCallId": "c1",
                "args": {"title": "教案.docx"},
            }
        ),
        emit=emit,
        state=state,
    )
    calls = [p for k, p in events if k == "tool.call"]
    assert calls
    assert calls[0]["step_line"] == "正在写 Word：教案.docx"
    assert "%" not in calls[0]["step_line"]


@pytest.mark.asyncio
async def test_tool_call_event_masks_typed_code() -> None:
    """pico#1320: the live tool.call stream carries *** for what the AI types."""
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    await map_event(
        RpcEvent(
            {
                "type": "tool_execution_start",
                "toolName": "sandbox_browser_type",
                "toolCallId": "c1",
                "args": {"ref": "e5", "text": "677294"},
            }
        ),
        emit=emit,
        state=EventMapState(),
    )
    calls = [p for k, p in events if k == "tool.call"]
    assert calls[0]["arguments"] == {"ref": "e5", "text": "***"}
