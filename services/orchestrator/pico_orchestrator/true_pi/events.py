"""Map true-Pi RPC events → Pico ledger event kinds.

Honest mapping only — never invent success from silence.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pico_orchestrator.gateway import retired_tool_message
from pico_orchestrator.sandbox_session_event import (
    SANDBOX_BROWSER_TOOLS,
    public_tool_args,
    public_tool_result,
    sandbox_session_payload,
)
from pico_orchestrator.true_pi.client import RpcEvent
from pico_orchestrator.true_pi.config import RUNTIME_LABEL
from pico_orchestrator.true_pi.runner import (
    LOOK_MAX_PICTURES,
    LOOK_MAX_ROUNDS,
    bash_writes_file,
    look_read_call,
    visual_output_call,
)

# Pi's retry budget before #1135; non-overload errors before output keep it.
PRE_OUTPUT_RETRIES = 5
from pico_orchestrator.true_pi.thinking import thinking_from_message
from pico_orchestrator.user_errors import user_message_for_error
from pico_orchestrator.workbench_progress import (
    tool_result_failed,
    workbench_call_step_line,
    workbench_drafting_line,
)

EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]

COMPACTION_HUMAN = "在整理上文"
COMPACTION_END_HUMAN = "已压缩"
COMPACTION_FAIL_HUMAN = "整理上文没成功"
COMPACTION_SKIP_HUMAN = "整理上文没成功，接着做"
COMPACTION_ABORT_HUMAN = "整理上文被中断"
EMPTY_SUMMARY_ERROR = "Compaction summary is empty"
UI_WAIT_HUMAN = "在等你选"
EMPTY_RESPONSE_ERROR = "Pi agent received empty model response"
_PLAN_INTERNAL_CUSTOM = frozenset(
    {"plan-todo-list", "plan-complete", "plan-mode-execute", "plan-execution-context"}
)
# plan-mode's own tool that ticks a step: the teacher sees the list move, not the call.
PLAN_TICK_TOOL = "plan_step_done"


@dataclass
class EventMapState:
    step: int = 0
    tool_results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    final_parts: list[str] = field(default_factory=list)
    event_kinds: list[str] = field(default_factory=list)
    settled: bool = False
    started: bool = False
    tool_calls: int = 0
    tool_oks: int = 0
    token_usage: dict[str, Any] | None = None
    # Upstream Pi/OpenAI turn failure (stopReason=error / errorMessage).
    # Must not be painted as succeeded + empty bubble.
    provider_error: str | None = None
    # Only the latest assistant turn counts at settle; earlier tool preambles
    # cannot stand in for an empty final reply.
    last_assistant_empty: bool = False
    thinking_emitted: bool = False
    text_streamed: bool = False
    # Streamed tail that may be the start of a plan-mode [DONE:n]; teachers never see one.
    tick_held: str = ""
    # The box itself is going away (runner limit): a resume prompt has nowhere to go.
    no_resume: bool = False
    resumes: int = 0
    # After a same-session resume prompt: drop whatever the previous turn still
    # had queued (Pi 0.84 sends agent_end AND agent_settled; the consumer stops
    # at the first) until the new turn's agent_start. Prod run 2fb28c1a: the
    # stale agent_settled "settled" the resumed turn 0.5s in, blank success.
    awaiting_start: bool = False
    # Spend so far (#1104 IN3): per model call from the assistant message_end.
    # Pi ends a turn only after its tools ran, so turn_end would miss a call that
    # a stop mid-tool cut off (#1195). Separate from token_usage (agent_end).
    previous_usage: dict[str, Any] | None = None
    spent_usage: dict[str, Any] | None = None
    spent_calls: int = 0
    # A tool call Pico aborted for running too long; the resume prompt says so.
    tool_hung: str = ""
    # pico#1322: the tool Pi called the same way, with the same result, 3 times in a row.
    same_step: str = ""
    # Before any output, an upstream error that waiting will not fix: stop Pi's
    # retries and let brain-HA fail over to the next model.
    failover_error: str = ""
    # pico#1296: the model is making a file the teacher will look at, the
    # one-time "look before you answer" steer went out, and how many pictures
    # of its own work it opened.
    visual_output: bool = False
    look_steered: bool = False
    look_reads: int = 0
    # Hard cap (look-cap.ts mirror): rounds of looks, a write/edit since the last
    # look (the next look starts a new round), looks the box answered with text.
    look_rounds: int = 0
    look_changed: bool = True
    look_capped: int = 0
    look_cap_steered: bool = False
    # pico#1297: paths the model opened with read (attachments included).
    read_paths: list[str] = field(default_factory=list)
    # pico#1602: Pi may compact and retry an error / length turn after agent_end.
    awaiting_settled: bool = False
    # A compaction that cannot be gone on from (overflow recovery failed, empty summary).
    compaction_fatal: str = ""
    # pico#1604: stopReason of the latest assistant message ("length": cut at the output limit).
    last_stop: str = ""

    def look_call(self, tool: str, args: dict[str, Any]) -> None:
        """Count a look the way true_pi_bridge/look-cap.ts does (keep identical)."""
        if tool in {"write", "edit"} or (
            tool == "bash" and bash_writes_file(str(args.get("command") or ""))
        ):
            self.look_changed = True
            return
        if not look_read_call(tool, args):
            return
        new_round = self.look_changed
        if self.look_reads >= LOOK_MAX_PICTURES or (
            new_round and self.look_rounds >= LOOK_MAX_ROUNDS
        ):
            self.look_capped += 1
            return
        self.look_rounds += int(new_round)
        self.look_changed = False
        self.look_reads += 1

    @property
    def has_output(self) -> bool:
        """The model already did visible work this run (tools, text, or a message)."""
        return self.tool_calls > 0 or self.text_streamed or bool(self.final_parts)


def assistant_turn_error(blob: Any) -> str:
    """Return the upstream turn error, or empty if this blob is not a failed turn.

    Live 2026-08-29: gpt-5.6-sol + openai-responses landed
    ``stopReason=error`` / ``errorMessage=The usage limit has been reached``
    with ``content=[]``. Mapping that to succeeded+blank is fake green.
    """
    if not isinstance(blob, dict):
        return ""
    pieces: list[dict[str, Any]] = [blob]
    nested = blob.get("message")
    if isinstance(nested, dict):
        pieces.append(nested)
    for item in pieces:
        stop = str(item.get("stopReason") or "").strip().lower()
        raw_err = item.get("errorMessage")
        if raw_err is None:
            raw_err = item.get("error")
        if isinstance(raw_err, dict):
            err = str(raw_err.get("message") or raw_err.get("code") or "").strip()
        else:
            err = str(raw_err or "").strip()
        if stop in {"error", "aborted", "cancelled"}:
            return err or stop
        if err and stop not in {"stop", "end_turn", "tool_calls", "length"}:
            return err
    return ""


def _record_assistant_turn(state: EventMapState, *, msg: Any, raw: dict[str, Any]) -> None:
    """Capture provider errors and product text. Plan chrome stays out of final_parts."""
    if not isinstance(msg, dict):
        msg = {}
    role = str(msg.get("role") or raw.get("role") or "assistant")
    if role != "assistant":
        return
    state.last_stop = str(msg.get("stopReason") or "").lower()
    err = assistant_turn_error(msg) or assistant_turn_error(raw)
    if err:
        state.provider_error = err
    custom = str(msg.get("customType") or raw.get("customType") or "")
    text = _text_from_message(msg)
    if "content" in msg and custom not in _PLAN_INTERNAL_CUSTOM:
        content = msg["content"]
        tool_call = isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "toolCall" for block in content
        )
        state.last_assistant_empty = not text and not tool_call
    if text and custom not in _PLAN_INTERNAL_CUSTOM:
        from pico_orchestrator.human_package import is_plan_passphrase, strip_ansi, strip_plan_ticks

        cleaned = "".join(strip_plan_ticks(strip_ansi(text))).strip()
        if cleaned and not is_plan_passphrase(cleaned):
            state.final_parts.append(cleaned)


def _settle_assistant_turn(state: EventMapState) -> None:
    """An empty last turn is a provider failure only after Pi finishes retrying."""
    if state.last_assistant_empty and not state.provider_error:
        state.provider_error = EMPTY_RESPONSE_ERROR
    elif not state.last_assistant_empty and state.provider_error == EMPTY_RESPONSE_ERROR:
        state.provider_error = None


def _text_from_message(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts).strip()
    return ""


def plan_artifact_title(text: str) -> str:
    """Clickable ledger name. .md so the pane opens as text, not a download."""
    n = sum(1 for line in (text or "").splitlines() if "☐" in line or "☑" in line)
    if n <= 0:
        return "计划.md"
    return f"计划（{n} 步）.md"


async def maybe_write_plan_artifact(
    raw: dict[str, Any],
    *,
    artifact_store: Any | None,
    principal: Any | None,
) -> dict[str, Any] | None:
    """Persist official plan-todo-list as Artifact kind=plan. Not a prompt weld."""
    if artifact_store is None or principal is None:
        return None
    msg = raw.get("message") if isinstance(raw.get("message"), dict) else raw
    if not isinstance(msg, dict):
        return None
    custom = str(msg.get("customType") or raw.get("customType") or "")
    if custom != "plan-todo-list":
        return None
    text = _text_from_message(msg)
    if not text.strip():
        return None
    title = plan_artifact_title(text)
    try:
        return await artifact_store.write(
            principal, title=title, content=text.strip(), kind="plan"
        )
    except Exception:  # noqa: BLE001 — plan chrome must not fail the turn
        return None


def _result_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        # Extension may nest {"content":[{"type":"text","text":"{...json...}"}]}
        content = raw.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = str(block.get("text") or "")
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        return {"text": text}
        if "result" in raw and isinstance(raw["result"], dict):
            return raw["result"]
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {"text": raw}
    return {"value": raw}


async def map_event(
    event: RpcEvent,
    *,
    emit: EventEmitter,
    state: EventMapState,
    shadow: bool = False,
    artifact_store: Any | None = None,
    principal: Any | None = None,
) -> None:
    """Emit Pico ledger events for one Pi RPC event."""
    kind = event.type
    raw = event.raw
    if state.awaiting_start:
        if kind == "agent_start":
            state.awaiting_start = False
        # pico#1602: compaction passes. Pi may compact the session before the new
        # prompt's agent_start; an empty summary there must still stop the run.
        elif kind not in {"compaction_start", "compaction_end"}:
            return
    if PLAN_TICK_TOOL in {raw.get("toolName"), raw.get("tool")}:
        return
    tag = {"runtime": RUNTIME_LABEL}
    if shadow:
        tag["shadow"] = True

    from pico_orchestrator.usage_parse import add_usage, usage_blobs_from_rpc_event

    for blob in usage_blobs_from_rpc_event(kind, raw):
        state.token_usage = add_usage(state.token_usage, blob)

    if kind == "agent_start":
        state.started = True
        state.awaiting_settled = False
        state.event_kinds.append("run.status")
        await emit("run.status", {"status": "running", **tag})
        return

    if kind == "turn_start":
        state.step += 1
        state.event_kinds.append("agent.step")
        await emit("agent.step", {"step": state.step, "phase": "model", **tag})
        return

    if kind == "tool_execution_start":
        state.tool_calls += 1
        name = str(raw.get("toolName") or raw.get("tool") or "unknown")
        call_id = str(raw.get("toolCallId") or raw.get("callId") or f"tp-{state.tool_calls}")
        args = raw.get("args") or raw.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        state.event_kinds.append("tool.call")
        if visual_output_call(name, args):
            state.visual_output = True
        state.look_call(name, args)
        if name == "read":
            state.read_paths.append(str(args.get("path") or args.get("file_path") or ""))
        step = workbench_call_step_line(name, args)
        await emit(
            "tool.call",
            {
                "tool": name,
                "arguments": public_tool_args(name, args),
                "call_id": call_id,
                "step_line": step,
                **tag,
            },
        )
        return

    if kind == "tool_execution_end":
        name = str(raw.get("toolName") or raw.get("tool") or "unknown")
        call_id = str(raw.get("toolCallId") or raw.get("callId") or "")
        is_error = bool(raw.get("isError") or raw.get("error"))
        result = _result_dict(raw.get("result") if "result" in raw else raw.get("details"))
        if name in SANDBOX_BROWSER_TOOLS:
            result = public_tool_result(result)
        if is_error and "error" not in result:
            result = {**result, "error": str(raw.get("error") or "tool error")}
        failed = is_error or tool_result_failed(result)
        if not failed:
            state.tool_oks += 1
        else:
            result = dict(result)
            result.setdefault(
                "error",
                str(raw.get("error") or result.get("message") or "tool failed"),
            )
            if raw.get("code") and "code" not in result:
                result["code"] = raw.get("code")
        state.tool_results.append((name, result))
        state.event_kinds.append("tool.result")
        err_text = str(result.get("error") or "") if failed else ""
        err_code = result.get("code") if isinstance(result.get("code"), str) else None
        user_message = None
        if failed:
            user_message = retired_tool_message(name) or user_message_for_error(err_text, code=err_code)
        payload = {
            "tool": name,
            "ok": not failed,
            "result": json.dumps(result, ensure_ascii=False),
            "message": user_message or ("" if failed else "ok"),
            "call_id": call_id,
            **tag,
        }
        if failed:
            payload["user_message"] = user_message
            if err_code:
                payload["code"] = err_code
        await emit("tool.result", payload)
        if name in {"web_search", "web_fetch", "kb_search"}:
            sources = result.get("sources") if isinstance(result, dict) else None
            state.event_kinds.append("search.sources")
            await emit(
                "search.sources",
                {
                    "tool": name,
                    "retrieved": bool(isinstance(result, dict) and result.get("retrieved")),
                    "honest_miss": bool(
                        isinstance(result, dict) and result.get("honest_miss")
                    )
                    or (not sources),
                    "sources": sources if isinstance(sources, list) else [],
                    "message": str(result.get("message") or err_text),
                    **tag,
                },
            )
        if name in SANDBOX_BROWSER_TOOLS:
            session_ev = sandbox_session_payload(result)
            if session_ev:
                state.event_kinds.append("sandbox.session")
                await emit(
                    "sandbox.session",
                    {**session_ev, "tool": name, **tag},
                )
        return

    if kind == "toolcall_progress":
        # Throttled (client.py): a long tool call's arguments are still streaming.
        name = str(raw.get("tool") or "")
        chars = int(raw.get("chars") or 0)
        state.event_kinds.append("tool.drafting")
        await emit(
            "tool.drafting",
            {
                "tool": name,
                "chars": chars,
                "step_line": workbench_drafting_line(name, chars),
                **tag,
            },
        )
        return

    if kind == "thinking_delta":
        text = str(raw.get("delta") or raw.get("text") or "")
        if text:
            state.thinking_emitted = True
            state.event_kinds.append("thinking.delta")
            await emit("thinking.delta", {"text": text, **tag})
        return

    if kind == "text_delta":
        text = str(raw.get("delta") or raw.get("text") or "")
        if text:
            from pico_orchestrator.human_package import strip_plan_ticks

            text, state.tick_held = strip_plan_ticks(state.tick_held + text)
        if text:
            state.text_streamed = True
            state.event_kinds.append("message.stream")
            await emit("message.stream", {"text": text, **tag})
        return

    if kind in {"message_end", "message"}:
        if state.tick_held:  # the message ended on a plain "["
            await emit("message.stream", {"text": state.tick_held, **tag})
            state.tick_held = ""
        msg = raw.get("message") if isinstance(raw.get("message"), dict) else raw
        custom = ""
        if (
            kind == "message_end"
            and isinstance(msg, dict)
            and msg.get("role") == "assistant"
            and isinstance(msg.get("usage"), dict)
        ):
            state.spent_usage = add_usage(state.spent_usage, msg["usage"])
            state.spent_calls += 1
        if isinstance(msg, dict):
            custom = str(msg.get("customType") or raw.get("customType") or "")
            text = _text_from_message(msg)
            if custom in {"plan-todo-list", "plan-complete", "plan-mode-execute"} and text:
                state.event_kinds.append("plan.progress")
                await emit("plan.progress", {"text": text, "customType": custom, **tag})
                if custom == "plan-mode-execute":  # the work starts on its own line, below the plan
                    await emit("message.stream", {"text": "\n\n", **tag})
                if custom == "plan-todo-list":
                    await maybe_write_plan_artifact(
                        raw, artifact_store=artifact_store, principal=principal
                    )
            if not state.thinking_emitted:
                thought = thinking_from_message(msg)
                if thought:
                    state.thinking_emitted = True
                    state.event_kinds.append("thinking.delta")
                    await emit("thinking.delta", {"text": thought, **tag})
        _record_assistant_turn(
            state, msg=msg if isinstance(msg, dict) else {}, raw=raw
        )
        return

    if kind == "message_update":
        # Streaming deltas — do not accumulate monologue into final_parts.
        return

    if kind in {"compaction_start", "compaction_end"}:
        result = raw.get("result") if isinstance(raw.get("result"), dict) else {}
        reason = str(raw.get("reason") or "")
        error = str(raw.get("errorMessage") or "")
        fatal = False
        if kind == "compaction_start":
            phase, text = "begin", COMPACTION_HUMAN
        elif raw.get("aborted"):
            # Stopped mid-compaction: the stop path ends the run, not this event.
            phase, text = "failed", COMPACTION_ABORT_HUMAN
        elif error:
            # Pi 0.84.4 reports a failed compaction as compaction_end with no result.
            # Overflow after this run's error / length agent_end: Pi gives up on the
            # turn. Threshold, or Pi's check of the session's last turn before a
            # prompt (the prompt is sent anyway): the run goes on.
            fatal = reason == "overflow" and state.awaiting_settled
            phase, text = "failed", COMPACTION_FAIL_HUMAN if fatal else COMPACTION_SKIP_HUMAN
        elif "summary" in result and not str(result.get("summary") or "").strip():
            # Pi rejects only error / length summaries; an empty one replaces the past.
            phase, text, fatal = "failed", COMPACTION_FAIL_HUMAN, True
            reason, error = "empty_summary", EMPTY_SUMMARY_ERROR
        else:
            phase, text = "end", COMPACTION_END_HUMAN
        state.event_kinds.append(f"compaction.{phase}")
        payload = {**tag, "source": "true-pi", "text": text}
        if reason:
            payload["reason"] = reason
        if phase == "failed":
            payload["error"] = error[:200]
            payload["fatal"] = fatal
            if fatal:
                state.compaction_fatal = error
        details = result.get("details") if isinstance(result.get("details"), dict) else {}
        # Official Pi CompactionDetails (read/modified files). Pass through only.
        for key in ("readFiles", "modifiedFiles"):
            files = details.get(key)
            if isinstance(files, list):
                payload[key] = [str(item) for item in files[:40]]
        kept = result.get("firstKeptEntryId")
        if kept:
            payload["firstKeptEntryId"] = str(kept)
        if "willRetry" in raw:
            payload["will_retry"] = bool(raw.get("willRetry"))
        if phase == "end" and raw.get("willRetry"):
            # Overflow recovery: Pi dropped the failed turn and runs it again, so
            # nothing ended is waiting to land (a stream cut now is stream_closed).
            state.provider_error = None
            state.awaiting_settled = False
        await emit(f"compaction.{phase}", payload)
        # Process strip / timeline already show 在整理上文 / 已压缩. Do not write
        # it into message.delta — that becomes the product bubble and looks like amnesia.
        return

    if kind in {"ui_prompt_start", "ui_prompt_end"}:
        waiting = kind.endswith("start")
        phase = "begin" if waiting else "end"
        state.event_kinds.append(f"ui.prompt.{phase}")
        prompt_text = str(
            raw.get("message") or raw.get("prompt") or raw.get("text") or ""
        ).strip()[:400]
        if waiting:
            text = prompt_text or UI_WAIT_HUMAN
        else:
            text = prompt_text or "已选"
        payload = {
            **tag,
            "source": "true-pi",
            "waiting": waiting,
            "text": text,
        }
        for key in ("method", "promptId", "prompt_id"):
            if raw.get(key):
                payload[key] = str(raw.get(key))[:80]
        options = raw.get("options") or raw.get("choices")
        if isinstance(options, list):
            payload["options"] = [str(item).strip()[:80] for item in options if str(item).strip()][:6]
        await emit(f"ui.prompt.{phase}", payload)
        return

    if kind == "extension_ui_request":
        method = str(raw.get("method") or "")
        text = ""
        if method == "notify":
            text = str(raw.get("message") or "")[:400]
        elif method == "setStatus":
            text = str(raw.get("statusText") or "")[:200]
        elif method == "setWidget":
            lines = raw.get("widgetLines") or []
            if isinstance(lines, list):
                text = "\n".join(str(x) for x in lines[:30])[:3000]
        if text.strip():
            from pico_orchestrator.human_package import strip_ansi

            state.event_kinds.append("plan.progress")
            await emit(
                "plan.progress",
                {"text": strip_ansi(text.strip()), "method": method, **tag},
            )
        return

    if kind == "auto_retry_start":
        # Pi's own retry (overloaded / 5xx / 429). Ledger shows the wait.
        err = str(raw.get("errorMessage") or "")
        state.event_kinds.append("model.retry")
        await emit(
            "model.retry",
            {
                "attempt": raw.get("attempt"),
                "max_retries": raw.get("maxAttempts"),
                "delay_ms": raw.get("delayMs"),
                "error": err[:300],
                **tag,
            },
        )
        from pico_orchestrator.brain_ha import is_model_dead, is_upstream_overloaded

        # Only an overload gets Pi's long budget before output; anything else
        # fails over after the old 5 tries, a dead channel or key at once.
        attempt = int(raw.get("attempt") or 0)
        if not state.has_output and (
            is_model_dead(err)
            or (attempt > PRE_OUTPUT_RETRIES and not is_upstream_overloaded(err))
        ):
            state.failover_error = err
        return

    if kind == "agent_end":
        # pi 0.84 still emits agent_end when one low-level run completes.
        # willRetry=true means auto-retry follows — do not settle yet.
        will_retry = bool(raw.get("willRetry"))
        packed = raw.get("messages")
        stop = ""
        if isinstance(packed, list):
            for item in packed:
                if isinstance(item, dict):
                    _record_assistant_turn(state, msg=item, raw=item)
                    if item.get("role") == "assistant":
                        stop = str(item.get("stopReason") or "").lower()
                    if not state.thinking_emitted:
                        thought = thinking_from_message(item)
                        if thought:
                            state.thinking_emitted = True
                            state.event_kinds.append("thinking.delta")
                            await emit("thinking.delta", {"text": thought, **tag})
        err = assistant_turn_error(raw)
        if err:
            state.provider_error = err
        if raw.get("runnerCode"):
            state.no_resume = True
        if will_retry:
            # Pi retries this error itself; only a failure after the retry counts.
            state.provider_error = None
        state.event_kinds.append("agent.end")
        await emit("agent.end", {"will_retry": will_retry, **tag})
        if not will_retry:
            _settle_assistant_turn(state)
            if stop in {"error", "length"} and not raw.get("runnerCode"):
                # Pi reads the same last assistant message: it may compact and retry
                # it (overflow recovery), then agent_settled says it is done.
                # A runnerCode end is Pico's own, sent once the box is stopped.
                state.awaiting_settled = True
                return
            state.event_kinds.append("agent.settled")
            await emit("agent.settled", {"source": "agent_end", **tag})
            state.settled = True
        return

    if kind == "agent_settled":
        # Newer pi versions may emit agent_settled after retries/compactions.
        state.awaiting_settled = False
        _settle_assistant_turn(state)
        state.event_kinds.append("agent.settled")
        await emit("agent.settled", {"source": "agent_settled", **tag})
        state.settled = True
        return

    if kind == "turn_end":
        # Not terminal alone (multi-turn tools), but useful progress.
        state.event_kinds.append("turn.end")
        msg = raw.get("message") or {}
        # Record this segment’s cumulative token usage (#1171).
        spent = {"usage": dict(state.spent_usage)} if state.spent_usage else {}
        await emit("agent.step", {"phase": "turn_end", "step": state.step, **spent, **tag})
        _record_assistant_turn(
            state, msg=msg if isinstance(msg, dict) else {}, raw=raw
        )
        return

    if kind == "extension_error":
        state.event_kinds.append("run.error")
        raw_err = str(raw.get("error") or raw.get("message") or "extension error")
        await emit(
            "run.error",
            {
                "code": "true_pi.extension_error",
                "error": raw_err,
                "user_message": user_message_for_error(
                    raw_err, code="true_pi.extension_error"
                ),
                **tag,
            },
        )
        return

    # Unknown event types: ignore (do not invent status).
    # 0.84 may emit ui_prompt_start/end; side-bar honesty is T-PROCESS-VISIBLE #810.
