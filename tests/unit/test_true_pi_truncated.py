"""pico#1604: a reply cut at the single-reply output limit is not a delivery.

Pi 0.84.4 never runs tool calls from a ``stopReason: length`` message
(pi-agent-core ``agent-loop.js`` fails them, the model re-issues them), so only a
text reply ends a run on ``length``. A cut short of the model's own max output is
compacted and retried once by Pi (pi-ai ``isRecoverableLength``; A3 #1602 waits for
it); at the model's own max Pi goes straight to ``agent_settled``. Before this card
that half reply landed as succeeded.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pico_orchestrator import user_errors as ue
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from test_fail_codes import fail_code_literals, unregistered

CODE = "output.truncated"
TEXT = "回复写到一半，到了单次长度上限，已写的部分保留在上面。要接着写，直接说「继续」；内容太长也可以分成几次要。"
HALF = "一、教学目标：理解光合作用的过程。二、教学过"
MAX_OUT = 32000  # The model's own max output: Pi does not retry a cut there.
ASKED = {"role": "user", "content": [{"type": "text", "text": "写一份长教案"}]}
NOT_RUN = (
    'Tool call "workspace_write_file" was not executed: the response hit the output token limit, '
    "so its arguments may be truncated. Re-issue the tool call with complete arguments."
)
RECOVERY_FAILED = "Truncated response recovery failed after one compact-and-retry attempt."


class Principal:
    school_id = "school-a"
    membership_id = "member-a"
    scopes = ("ai:run",)


def _said(text: str = "", stop: str = "stop", *, call: str = "", output: int = 300) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    if call:
        content.append({"type": "toolCall", "id": call, "name": "workspace_write_file",
                        "arguments": {"title": "a.md", "content": "第一部分"}})
    return {"role": "assistant", "content": content, "stopReason": stop,
            "usage": {"input": 1200, "output": output, "cacheRead": 0, "cacheWrite": 0}}


def _turn(msg: dict[str, Any], *tools: dict[str, Any]) -> list[dict[str, Any]]:
    # Pi order: the assistant message ends, then its tool calls run, then the turn ends.
    return [{"type": "turn_start"}, {"type": "message_end", "message": msg}, *tools,
            {"type": "turn_end", "message": msg}]


def _write(cid: str = "w1", *, refused: str = "") -> list[dict[str, Any]]:
    body = refused or '{"title":"a.md"}'
    return [
        {"type": "tool_execution_start", "toolName": "workspace_write_file", "toolCallId": cid,
         "args": {"title": "a.md", "content": "第一部分"}},
        {"type": "tool_execution_end", "toolName": "workspace_write_file", "toolCallId": cid,
         "isError": bool(refused), "result": {"content": [{"type": "text", "text": body}]}},
    ]


def _end(*said: dict[str, Any]) -> dict[str, Any]:
    return {"type": "agent_end", "willRetry": False, "messages": [ASKED, *said]}


START, SETTLED = {"type": "agent_start"}, {"type": "agent_settled"}


def _cut(text: str = HALF) -> list[dict[str, Any]]:
    """Cut at the model's own max: no retry, agent_settled follows agent_end."""
    cut = _said(text, "length", output=MAX_OUT)
    return [START, *_turn(cut), _end(cut), SETTLED]


def _compacted_retry() -> list[dict[str, Any]]:
    return [
        {"type": "compaction_start", "reason": "overflow"},
        {"type": "compaction_end", "reason": "overflow", "aborted": False, "willRetry": True,
         "result": {"summary": "老师要一份长教案。", "firstKeptEntryId": "e1", "tokensBefore": 120000}},
        START,
    ]


async def _run(scripted=None, *, transport: FakeTransport | None = None, min_artifacts: int = 0):
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    async def not_cancelled() -> bool:
        return False

    transport = transport or FakeTransport(scripted=scripted, assistant_text="")
    result = await run_true_pi_agent(
        prompt="写一份长教案", principal=Principal(), emit=emit, is_cancelled=not_cancelled,
        caps=RunCaps(min_artifacts=min_artifacts, max_seconds=20), transport=transport,
        run_id="tp-truncated",
    )
    return result, events, transport


def _failed_status(events) -> dict[str, Any]:
    (status,) = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    return status


def _prompts(transport: FakeTransport) -> int:
    return sum(1 for c in transport.sent if c.get("type") == "prompt")


def _no_truncated(events) -> bool:
    return not [p for _, p in events if p.get("code") == CODE]


async def test_reply_cut_at_the_limit_fails_and_keeps_the_half_text() -> None:
    result, events, transport = await _run(_cut())
    assert (result.status, result.code) == ("failed", CODE)
    assert result.error == "最后一条回复到了单次输出上限"
    assert result.final_text == HALF
    status = _failed_status(events)
    assert status["user_message"] == TEXT  # Nothing written: no file sentence.
    assert (status["retryable"], status["owner"]) == (False, "model_upstream")
    assert "succeeded" not in [p.get("status") for k, p in events if k == "run.status"]
    assert _prompts(transport) == 1  # The teacher says 继续; nothing goes on by itself.


async def test_files_written_before_the_cut_stay_in_the_results() -> None:
    work, cut = _said("先写 a.md。", "toolUse", call="w1"), _said(HALF, "length", output=MAX_OUT)
    result, events, _ = await _run(
        [START, *_turn(work, *_write()), *_turn(cut), _end(work, cut), SETTLED]
    )
    assert (result.code, result.final_text) == (CODE, HALF)
    assert _failed_status(events)["user_message"] == TEXT + ue.FILE_IN_RESULTS
    (written,) = [p for k, p in events if k == "tool.result"]
    assert written["ok"] is True


async def test_tool_call_cut_mid_run_is_reissued_and_the_run_succeeds() -> None:
    """Pi fails the cut call without running it; the model sends it again and finishes."""
    cut, again = _said("先写 a.md", "length", call="w1", output=MAX_OUT), _said(stop="toolUse", call="w2")
    done = _said("a.md 写好了。")
    result, events, _ = await _run([
        START, *_turn(cut, *_write("w1", refused=NOT_RUN)), *_turn(again, *_write("w2")),
        *_turn(done), _end(cut, again, done), SETTLED,
    ])
    assert result.status == "succeeded", result.error
    assert result.final_text == "a.md 写好了。"
    assert _no_truncated(events)


async def test_cut_short_of_the_max_that_pi_retries_succeeds() -> None:
    cut, done = _said(HALF, "length", output=8000), _said("教案写好了。")
    result, events, transport = await _run(
        [START, *_turn(cut), _end(cut), *_compacted_retry(), *_turn(done), _end(done), SETTLED]
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "教案写好了。"
    assert _no_truncated(events) and _prompts(transport) == 1


async def test_pi_retry_cut_again_is_a3s_code_not_this_one() -> None:
    cut = _said(HALF, "length", output=8000)
    result, events, _ = await _run([
        START, *_turn(cut), _end(cut), *_compacted_retry(), *_turn(cut), _end(cut),
        {"type": "compaction_end", "reason": "overflow", "aborted": False, "willRetry": False,
         "errorMessage": RECOVERY_FAILED},
        SETTLED,
    ])
    assert (result.status, result.code) == ("failed", "context.compaction_failed")
    assert _no_truncated(events)


async def test_normal_stop_is_untouched() -> None:
    done = _said("教案写好了。")
    result, events, _ = await _run([START, *_turn(done), _end(done), SETTLED])
    assert (result.status, result.final_text) == ("succeeded", "教案写好了。")
    assert _no_truncated(events)


@pytest.mark.parametrize("stop", ["stop", "length"])
async def test_empty_reply_is_still_empty_response(stop: str) -> None:
    """Cut before a word was written: there is no half text to keep above."""
    empty = _said(stop=stop, output=MAX_OUT)
    result, events, _ = await _run([START, *_turn(empty), _end(empty), SETTLED])
    assert (result.status, result.code) == ("failed", "pi.empty_response")
    assert _no_truncated(events)


async def test_cut_with_a_missing_delivery_file_reports_the_cut() -> None:
    result, events, _ = await _run(_cut(), min_artifacts=1)
    assert result.code == CODE
    assert not [p for _, p in events if p.get("code") == "delivery.missing_artifact"]


async def test_cut_reply_claiming_files_buys_no_self_check_round(monkeypatch) -> None:
    """The pre-landing check would prompt the model once more: that is auto-continue."""
    from pico_orchestrator.true_pi import runner

    async def fake_list(_key: Any) -> dict[str, Any]:
        return {}

    async def fake_land(**_kw: Any) -> list[tuple[str, dict[str, Any]]]:
        return []

    monkeypatch.setattr(runner, "list_outputs", fake_list)
    monkeypatch.setattr(runner, "land_outputs", fake_land)
    done = _said("改好了。")
    transport = FakeTransport(
        scripted=_cut("已生成，文件已保存到 `/workspace/outputs/教案.docx`。二、教学过"),
        scripted_after_prompt=[[START, *_turn(done), _end(done), SETTLED]],
        bash_outputs=[json.dumps({"files": [], "names": []})],
        assistant_text="",
    )
    transport.runner = SimpleNamespace(key="ws-key")
    result, events, _ = await _run(transport=transport)
    assert result.code == CODE
    assert not [c for c in transport.sent if c.get("type") == "bash"]
    assert _prompts(transport) == 1
    assert not [p for k, p in events if k == "run.resume"]


def test_code_is_registered_model_side_and_not_retryable() -> None:
    entry = ue.FAIL_CODES[CODE]
    assert (entry.owner, entry.retryable, entry.text) == (ue.OWNER_MODEL, False, TEXT)
    assert ue.user_message_for_error("x", code=CODE) == TEXT
    assert ue.user_message_for_error("x", code=CODE, has_deliverable=True) == TEXT + ue.FILE_IN_RESULTS
    runtime = Path(ue.__file__).parent / "true_pi" / "runtime.py"
    written = fail_code_literals(runtime.read_text(encoding="utf-8"))
    assert CODE in written and not unregistered(written)
