"""T-AGENT-BODY-V1: Pi session tree, official plan-mode hang, compaction human."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.openai_compat import _sidebar_chat_only, _workbench_tool_step_line
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent, SubprocessTransport
from pico_orchestrator.true_pi.config import (
    PINNED_PI_PACKAGE,
    persist_session_dir,
    persist_session_file,
    plan_mode_extension_path,
    session_segment,
)
from pico_orchestrator.true_pi.events import (
    COMPACTION_END_HUMAN,
    COMPACTION_HUMAN,
    UI_WAIT_HUMAN,
    EventMapState,
    map_event,
)
from pico_orchestrator.true_pi.runtime import _compose_prompt, run_true_pi_agent


class Principal:
    def __init__(self, school_id: str = "school-a", membership_id: str = "member-a") -> None:
        self.school_id = school_id
        self.membership_id = membership_id
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


def test_session_dir_isolated_by_school_member_and_convo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PICO_TRUE_PI_SESSION_ROOT", str(tmp_path))
    a = persist_session_dir(school_id="school-a", membership_id="m-1", conversation_id="convo-1")
    b = persist_session_dir(school_id="school-b", membership_id="m-1", conversation_id="convo-1")
    c = persist_session_dir(school_id="school-a", membership_id="m-1", conversation_id="convo-2")
    # Same school, same page-keyed conversation id, different teacher → different tree.
    d = persist_session_dir(school_id="school-a", membership_id="m-2", conversation_id="convo-1")
    assert a is not None and b is not None and c is not None and d is not None
    assert a != b
    assert a != c
    assert a != d
    assert a.parent.name == session_segment("m-1")
    assert a.parent.parent.name == session_segment("school-a")
    assert persist_session_dir(school_id="", membership_id="m", conversation_id="c") is None
    assert persist_session_dir(school_id="s", membership_id="", conversation_id="c") is None
    assert persist_session_dir(school_id="s", membership_id="m", conversation_id=None) is None
    pinned = persist_session_file(school_id="school-a", membership_id="m-1", conversation_id="convo-1")
    assert pinned == a / "pico.jsonl"
    assert persist_session_file(school_id="", membership_id="m", conversation_id="c") is None


def test_session_segment_blocks_dotdot() -> None:
    seg = session_segment("../etc/passwd")
    assert ".." not in seg
    p = persist_session_dir(school_id="../etc", membership_id="../root", conversation_id="x")
    assert p is not None
    assert ".." not in p.parts


def test_official_plan_mode_is_vendored() -> None:
    path = plan_mode_extension_path()
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "pi-coding-agent@0.73.1" in text
    assert "PLAN_MODE_TOOLS" in text
    assert "workspace_write_file" in text
    assert "extractTodoItems" in text


def test_pinned_package_is_earendil_0844() -> None:
    assert PINNED_PI_PACKAGE == "@earendil-works/pi-coding-agent@0.84.4"


def test_spawn_thinking_on_maps_to_medium() -> None:
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        thinking=True,
    )
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "medium"


def test_spawn_thinking_off_stays_off() -> None:
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        thinking=False,
    )
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "off"


def test_spawn_thinking_off_with_level_off_stays_off() -> None:
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        thinking=False,
        thinking_level="off",
    )
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "off"


def test_spawn_thinking_official_level_passthrough() -> None:
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        thinking_level="high",
    )
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "high"


def test_spawn_workbench_tree_flags() -> None:
    extra = Path("/tmp/plan-mode/index.ts")
    session_file = Path("/tmp/tp-sess/pico.jsonl")
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        continue_session=True,
        session_file=session_file,
        plan_flag=True,
        extra_extensions=[extra],
    )
    cmd = t.spawn_command()
    assert "--session-dir" in cmd
    assert "--session" in cmd
    assert str(session_file) in cmd
    # Pinned --session, not most-recent --continue (empty sibling after compact).
    assert "--continue" not in cmd
    assert "--plan" in cmd
    assert "--no-extensions" in cmd
    assert "--no-context-files" in cmd
    assert cmd.count("-e") == 2
    assert str(extra) in cmd


def test_spawn_workbench_tree_does_not_force_plan() -> None:
    extra = Path("/tmp/plan-mode/index.ts")
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        continue_session=True,
        plan_flag=False,
        extra_extensions=[extra],
    )
    cmd = t.spawn_command()
    assert "--continue" in cmd
    assert "--plan" not in cmd
    assert str(extra) in cmd


def test_spawn_ephemeral_run_does_not_continue() -> None:
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
    )
    cmd = t.spawn_command()
    assert "--continue" not in cmd
    assert "--plan" not in cmd
    assert cmd.count("-e") == 1


def test_compose_prompt_skips_history_when_none() -> None:
    text = _compose_prompt(
        prompt="把第三段改短",
        skill="",
        min_arts=0,
        history=None,
        allowed_tools=["workspace_write_file"],
    )
    assert "Recent conversation" not in text
    assert text == "把第三段改短"


def test_compose_prompt_history_still_available_without_tree() -> None:
    """History stays in the Pi session tree, not the user prompt()."""
    text = _compose_prompt(
        prompt="写文件",
        skill="",
        min_arts=0,
        history=[{"role": "user", "content": "你好"}, {"role": "assistant", "content": "您好"}],
        allowed_tools=["workspace_write_file"],
    )
    assert text == "写文件"
    assert "Recent conversation" not in text
    assert "你好" not in text


def test_sidebar_enters_pi_unless_json_only() -> None:
    assert _sidebar_chat_only(edu_sidebar=True, json_only=False) is False
    assert _sidebar_chat_only(edu_sidebar=False, json_only=False) is False
    assert _sidebar_chat_only(edu_sidebar=True, json_only=True) is True
    assert _workbench_tool_step_line("generate_docx_document") == "正在写 Word"
    assert _workbench_tool_step_line("edit_docx_document") == "正在改 Word"
    assert _workbench_tool_step_line("generate_image") == "正在出图"
    assert _workbench_tool_step_line("workspace_list_files") == "正在列文件"
    assert _workbench_tool_step_line("unknown_tool") == "正在调工具"


@pytest.mark.asyncio
async def test_persist_session_prompt_is_current_user_only() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {
                "type": "message_end",
                "message": {"role": "assistant", "content": "已把第三段改短。"},
            },
            {"type": "agent_end", "willRetry": False},
        ],
        assistant_text="已把第三段改短。",
    )
    result = await run_true_pi_agent(
        prompt="把第三段改短",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=20),
        history=[
            {"role": "user", "content": "写一份三段教案提纲"},
            {"role": "assistant", "content": "第一段……第二段……第三段很长。"},
        ],
        transport=transport,
        conversation_id="convo-lesson",
        persist_pi_session=True,
    )
    assert result.status == "succeeded"
    prompt_cmd = next(item for item in transport.sent if item.get("type") == "prompt")
    message = str(prompt_cmd.get("message") or "")
    assert "把第三段改短" in message
    assert "Recent conversation" not in message
    assert "第一段" not in message


@pytest.mark.asyncio
async def test_compaction_end_emits_human_line() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    state = EventMapState()
    await map_event(RpcEvent({"type": "compaction_start", "reason": "threshold"}), emit=emit, state=state)
    done = {"type": "compaction_end", "reason": "threshold", "result": {"summary": "前情"}}
    await map_event(RpcEvent(done), emit=emit, state=state)
    kinds = [k for k, _ in events]
    assert "compaction.begin" in kinds
    assert "compaction.end" in kinds
    compact_payloads = [p for k, p in events if k.startswith("compaction.")]
    assert compact_payloads
    assert COMPACTION_HUMAN == "在整理上文"
    assert COMPACTION_END_HUMAN == "已压缩"
    by_kind = {k: p for k, p in events if k.startswith("compaction.")}
    assert by_kind["compaction.begin"]["text"] == COMPACTION_HUMAN
    assert by_kind["compaction.end"]["text"] == COMPACTION_END_HUMAN
    # Product bubble stays the current answer, not the process line.
    assert not any(k == "message.delta" for k, _ in events)


@pytest.mark.asyncio
async def test_compaction_failed_and_ui_prompt_are_process_not_bubble() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    state = EventMapState()
    # Pi 0.84.4 has no compaction_failed: a failed one is compaction_end without result.
    failed = {"type": "compaction_end", "reason": "threshold", "errorMessage": "Auto-compaction failed: x"}
    await map_event(RpcEvent(failed), emit=emit, state=state)
    await map_event(RpcEvent({"type": "compaction_failed", "reason": "error"}), emit=emit, state=state)
    await map_event(RpcEvent({"type": "ui_prompt_start", "method": "select"}), emit=emit, state=state)
    await map_event(RpcEvent({"type": "ui_prompt_end", "method": "select"}), emit=emit, state=state)
    by_kind = {k: p for k, p in events}
    assert [k for k, _ in events].count("compaction.failed") == 1
    assert by_kind["compaction.failed"]["text"] == "整理上文没成功，接着做"
    assert by_kind["compaction.failed"]["fatal"] is False
    assert by_kind["ui.prompt.begin"]["text"] == UI_WAIT_HUMAN
    assert by_kind["ui.prompt.begin"]["waiting"] is True
    assert by_kind["ui.prompt.end"]["waiting"] is False
    assert not any(k == "message.delta" for k, _ in events)


@pytest.mark.asyncio
async def test_plan_flag_waits_second_agent_end_before_landing() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": "Plan:\n1. Write outline\n2. Save file",
                },
            },
            {"type": "agent_end", "willRetry": False},
            {"type": "agent_settled"},
            {
                "type": "tool_execution_start",
                "toolName": "workspace_write_file",
                "toolCallId": "c1",
                "args": {"title": "教案.md", "content": "ok"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "workspace_write_file",
                "toolCallId": "c1",
                "isError": False,
                "result": {"content": [{"type": "text", "text": '{\"title\":\"教案.md\"}'}]},
            },
            {
                "type": "message_end",
                "message": {"role": "assistant", "content": "已写入教案.md"},
            },
            {"type": "agent_end", "willRetry": False},
        ],
        assistant_text="已写入教案.md",
    )
    transport.plan_flag = True
    transport.plan_agent_ends = 0
    result = await run_true_pi_agent(
        prompt="教案并落盘",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=20),
        transport=transport,
    )
    assert result.status == "succeeded"
    assert transport.plan_agent_ends >= 2


@pytest.mark.asyncio
async def test_plan_turn_overflow_retry_still_waits_for_execute() -> None:
    """pico#1602: the overflowed plan turn's agent_end is not the first plan end."""
    cut = {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "prompt is too long"}
    plan = {"role": "assistant", "content": "Plan:\n1. Write outline\n2. Save file", "stopReason": "stop"}
    done = {"role": "assistant", "content": "已写入教案.md", "stopReason": "stop"}
    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "message_end", "message": cut},
            {"type": "agent_end", "willRetry": False, "messages": [cut]},
            {"type": "compaction_start", "reason": "overflow"},
            {"type": "compaction_end", "reason": "overflow", "willRetry": True, "result": {"summary": "要写教案"}},
            {"type": "agent_start"},
            {"type": "message_end", "message": plan},
            {"type": "agent_end", "willRetry": False, "messages": [plan]},
            {"type": "agent_start"},
            {
                "type": "tool_execution_start",
                "toolName": "workspace_write_file",
                "toolCallId": "c1",
                "args": {"title": "教案.md", "content": "ok"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "workspace_write_file",
                "toolCallId": "c1",
                "isError": False,
                "result": {"content": [{"type": "text", "text": '{"title":"教案.md"}'}]},
            },
            {"type": "message_end", "message": done},
            {"type": "agent_end", "willRetry": False, "messages": [done]},
            {"type": "agent_settled"},
        ],
        assistant_text="",
    )
    transport.plan_flag = True
    transport.plan_agent_ends = 0

    async def emit(k: str, p: dict[str, Any]) -> None:
        del k, p

    result = await run_true_pi_agent(
        prompt="教案并落盘",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=20),
        transport=transport,
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "已写入教案.md"
    assert transport.plan_agent_ends == 2


@pytest.mark.asyncio
async def test_plan_widget_maps_to_progress() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    state = EventMapState()
    await map_event(
        RpcEvent(
            {
                "type": "extension_ui_request",
                "method": "setWidget",
                "widgetLines": ["☐ 写教案", "☐ 落盘"],
            }
        ),
        emit=emit,
        state=state,
    )
    progress = [p for k, p in events if k == "plan.progress"]
    assert progress
    assert "写教案" in progress[0]["text"]
