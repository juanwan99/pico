"""Map technical failures to short, user-visible Chinese messages.

Internal logs/events may keep raw detail; UI should prefer `user_message`.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from pico_orchestrator.teacher_text import teacher_safe
from pico_orchestrator.upstream import BUSY_TEXT

FILE_IN_RESULTS = "已经生成的文件还在结果里，可以直接打开。"

# pico#1331「我的接口」: a raw error from the teacher's own OpenAI-compatible
# endpoint is tagged with this prefix at the call site (provider.py / true_pi
# runtime). It never falls back to a school model and never goes through the
# generic school-branded copy below — the teacher is told it is *their*
# interface, with a short classified reason, no vendor/model names leaked.
PERSONAL_ENDPOINT_ERROR_TAG = "PICO_PERSONAL_ENDPOINT_ERROR::"


def personal_endpoint_reason(raw: str) -> str:
    low = (raw or "").lower()
    if "endpoint_config_incomplete" in low or "endpoint_key_undecryptable" in low:
        # The saved row itself is unusable (empty field / secret rotated) —
        # distinct from a live vendor error; point the teacher at the fix.
        return "密钥读不出来，请在『我的接口』里重新保存"
    if "401" in low or "unauthorized" in low or "invalid_api_key" in low or "invalid api key" in low or "incorrect api key" in low:
        return "密钥不对，请检查密钥是否填错或已过期"
    if (
        "402" in low
        or "insufficient" in low
        or "quota" in low
        or "余额" in raw
        or "balance" in low
    ):
        return "余额不足，请到服务商那边充值后再试"
    if "404" in low or "model_not_found" in low or "does not exist" in low or "not found" in low:
        return "填的名字不对，或这把密钥还没开通它，请确认一下"
    if "429" in low or "rate limit" in low or "too many requests" in low:
        return "请求太频繁了，请稍后再试"
    if "timeout" in low or "timed out" in low or "超时" in raw:
        return "等待太久没有回应，请稍后再试"
    if (
        "connect" in low
        or "connection" in low
        or "resolve" in low
        or "refused" in low
        or "dns" in low
        or "ssrf" in low
        or "web.denied" in low
        or "拒绝访问" in raw
    ):
        return "连不上这个地址，请检查接口地址是否填对"
    return "连不上或返回出错，请检查接口地址、密钥和填的名字"


def _with_deliverable_hint(msg: str, has_deliverable: bool) -> str:
    """When tools already landed, never leave the teacher with busy-only copy."""
    if not has_deliverable:
        return msg
    if "已经生成的文件" in msg:
        return msg
    return msg.rstrip("。") + "。" + FILE_IN_RESULTS


def spend_stop_teacher_text(
    *, millipoints: int, cap_millipoints: int, has_deliverable: bool = False
) -> str:
    """Teacher-facing pause when one run reaches its spend cap. Not an error chrome."""
    spent = max(0, int(millipoints or 0)) / 1000
    cap = max(0, int(cap_millipoints or 0)) / 1000
    msg = (
        f"这次任务已用掉约 {spent:.1f} 点，到了单次上限（{cap:.0f} 点），"
        "我先停在这里，不是系统报错。要接着做，直接说「继续」，或把剩下的部分分开说。"
    )
    if has_deliverable:
        msg += "已经做好的文件都在右侧「结果 / 产物」里。"
    return msg


def wall_stop_teacher_text(*, max_seconds: int, has_deliverable: bool = False) -> str:
    """Teacher-facing pause when Pico's run wall is hit. Not an error chrome."""
    sec = max(0, int(max_seconds or 0))
    if sec <= 0:
        span = "一段时间"
    elif sec >= 7200:
        hours = max(1, round(sec / 3600))
        span = f"约 {hours} 小时"
    else:
        minutes = max(1, round(sec / 60))
        span = f"约 {minutes} 分钟"
    msg = (
        f"这次已经跑了{span}，我先停在这里，不是系统报错。"
        "单次任务有时间上限，避免一直占着通道。"
        "要接着做，直接说「继续」，或把剩下的部分分开说。"
    )
    return _with_deliverable_hint(msg, has_deliverable)


_WALL_TEXT = wall_stop_teacher_text(max_seconds=0)
_WAIT_TEXT = "等了太久没有回应，请再发一次。不是你的问题写错。"
_INPUT_TOO_LONG_TEXT = "输入过长。请缩短问题后重试；系统不会静默截断后继续执行。"
_ASK_TIMEOUT_TEXT = "超时未选，没有继续。请再发一次。"
_TOKEN_CAP_TEXT = "本次回答超出长度上限。可点「再跑一次」，或缩短问题后重试。"
_STREAM_CLOSED_TEXT = "执行中途断开，可能是服务维护或重启，请再试一次。"
_CANCELLED_TEXT = "云端任务已停止。需要结果时可点「重新运行」。"
# Tool timeout codes worded by their own branch in _map_error.
_OWN_TIMEOUT_CODES = ("diagram.timeout", "image.timeout", "office.timeout")
_SAME_STEP_TEXT = "Pico 卡在同一步、反复得到同样的结果，已停下。"
_EMPTY_REPLY_TEXT = "这次没有生成可见回复。请再试一次。"
_RUNTIME_ADMIN_TEXT = "Pico 这会儿用不了，请告诉学校管理员。"
_API_RESTART_TEXT = (
    "服务维护或重启导致本次任务中断。"
    "请点「重新运行」继续；刷新后侧栏与主区状态应一致。"
)
_STEP_LIMIT_TEXT = "步骤过多已停止。可点「再跑一次」继续，或把任务拆成更小步骤。"
_NO_PROGRESS_TEXT = (
    "深度模式长时间无有效进展，已自动熔断以避免空转。"
    "可点「再跑一次」，或改用 Pico 快速档重试。"
)
_AGENT_FAILED_TEXT = "智能体任务未正常完成，请重试。若持续失败请联系管理员。"
_AGENT_CRASH_TEXT = "智能体这次内部出错了，请再发一次。不是你的问题写错。"
_NO_START_TEXT = "这次没能开始执行，请再发一次。不是你的问题写错。"
_RUNNER_RESTART_TEXT = (
    "这次任务在服务重启时中断，没做完的步骤结果未知。可以点「重新运行」再做一次。"
)
_BOX_KILLED_TEXT = (
    "这次任务的执行环境被强制停止了（多半是占用内存太多），"
    "没做完的步骤结果未知。可以把任务拆小一点再试。"
)
_COMPACTION_FAILED_TEXT = (
    "上文太长，整理没成功，任务停在这里。可以把剩下的部分分开说。"
)
_TRUNCATED_TEXT = (
    "回复写到一半，到了单次长度上限，已写的部分保留在上面。"
    "要接着写，直接说「继续」；内容太长也可以分成几次要。"
)

OWNER_INFRA = "infra"
OWNER_MODEL = "model_upstream"
OWNER_TOOL = "tool"
OWNER_TEACHER = "teacher_cancel"
OWNER_LIMIT = "budget_limit"
OWNER_INPUT = "input"


class FailCode(NamedTuple):
    """Whose failure it is, whether retrying the same turn can help, and its copy.

    ``text`` None: the code carries another layer's own words (upstream, RPC,
    tool, runner); ``_map_error`` classifies those words.
    """

    owner: str
    retryable: bool
    text: str | None = None


# pico#1595: every code a run can end with. tests/unit/test_fail_codes.py scans
# the modules that end a run and goes red on a code missing here.
FAIL_CODES: dict[str, FailCode] = {
    "cancelled": FailCode(OWNER_TEACHER, False, _CANCELLED_TEXT),
    "run.cancelled": FailCode(OWNER_TEACHER, False, _CANCELLED_TEXT),
    "ask.timeout": FailCode(OWNER_TEACHER, False, _ASK_TIMEOUT_TEXT),
    "timeout": FailCode(OWNER_LIMIT, False, _WALL_TEXT),
    "wall.stop": FailCode(OWNER_LIMIT, False, _WALL_TEXT),
    # Copy from spend_stop_teacher_text(), which needs the run's numbers.
    "spend.stop": FailCode(OWNER_LIMIT, False),
    "token_cap": FailCode(OWNER_LIMIT, False, _TOKEN_CAP_TEXT),
    "pi.max_steps": FailCode(OWNER_LIMIT, False, _STEP_LIMIT_TEXT),
    "kimi.max_steps": FailCode(OWNER_LIMIT, False, _STEP_LIMIT_TEXT),
    "pi.no_progress": FailCode(OWNER_LIMIT, False, _NO_PROGRESS_TEXT),
    "true_pi.no_progress": FailCode(OWNER_LIMIT, False, _SAME_STEP_TEXT),
    # Workspace size / file count / disk / box wall: the runner's own words.
    "runner.limit": FailCode(OWNER_LIMIT, False),
    "prompt_too_long": FailCode(OWNER_INPUT, False, _INPUT_TOO_LONG_TEXT),
    # pico#1602: Pi's overflow recovery failed, or a compaction summary came back empty.
    "context.compaction_failed": FailCode(OWNER_INPUT, False, _COMPACTION_FAILED_TEXT),
    "true_pi.assistant_error": FailCode(OWNER_MODEL, True),
    # pico#1604: the last reply hit the single-reply output limit; the teacher says 继续.
    "output.truncated": FailCode(OWNER_MODEL, False, _TRUNCATED_TEXT),
    "model.usage_limit": FailCode(OWNER_MODEL, False),
    # Missing key, or every model failed over on 429 / 5xx / no first token (the
    # reason says which). The failover case is the common one and passes on retry.
    "model.unconfigured": FailCode(OWNER_MODEL, True),
    # The relay itself refused this model's key (401): a retry gets the same answer.
    "model.unauthorized": FailCode(OWNER_MODEL, False),
    "pi.empty_response": FailCode(OWNER_MODEL, True, _EMPTY_REPLY_TEXT),
    "tool.write_failed": FailCode(OWNER_TOOL, True),
    "delivery.missing_artifact": FailCode(OWNER_TOOL, True),
    "delivery.self_check": FailCode(OWNER_TOOL, True),
    "true_pi.extension_error": FailCode(OWNER_TOOL, False),
    "api.restart": FailCode(OWNER_INFRA, True, _API_RESTART_TEXT),
    "runner.restart": FailCode(OWNER_INFRA, True, _RUNNER_RESTART_TEXT),
    "runner.box_killed": FailCode(OWNER_INFRA, False, _BOX_KILLED_TEXT),
    "runner.error": FailCode(OWNER_INFRA, True),
    "true_pi.stream_closed": FailCode(OWNER_INFRA, True, _STREAM_CLOSED_TEXT),
    "true_pi.no_events": FailCode(OWNER_INFRA, True, _NO_START_TEXT),
    "true_pi.rpc_error": FailCode(OWNER_INFRA, True),
    "true_pi.runtime_error": FailCode(OWNER_INFRA, False, _AGENT_CRASH_TEXT),
    "true_pi.binary_missing": FailCode(OWNER_INFRA, False),
    "pi.runtime_error": FailCode(OWNER_INFRA, False, _AGENT_FAILED_TEXT),
    "kimi.runtime_error": FailCode(OWNER_INFRA, False, _AGENT_FAILED_TEXT),
    "kimi.event_contract": FailCode(OWNER_INFRA, False, _AGENT_FAILED_TEXT),
    "kimi.missing_terminal": FailCode(OWNER_INFRA, True),
    "kimi.workdir_race": FailCode(OWNER_INFRA, True),
    "runtime.loop_removed": FailCode(OWNER_INFRA, False, _RUNTIME_ADMIN_TEXT),
    "runtime.pi_required": FailCode(OWNER_INFRA, False, _RUNTIME_ADMIN_TEXT),
    "runtime.not_allowlisted": FailCode(OWNER_INFRA, False, _RUNTIME_ADMIN_TEXT),
}


def cancelled_status(**extra: object) -> dict:
    """``run.status`` for a run the teacher stopped: its code and words, not retryable."""
    return enrich_fail_payload(
        {"status": "cancelled", "code": "cancelled", "user_message": _CANCELLED_TEXT, **extra}
    )


def is_input_too_long(raw: str | None) -> bool:
    """Words that mean the request was over the input limit (``prompt_too_long``)."""
    text = raw or ""
    low = text.lower()
    return "输入过长" in text or "too long" in low or "max_prompt" in low


def is_wall_timeout_code(code: str | None, raw: str | None = None) -> bool:
    c = (code or "").lower()
    if c == "timeout":
        return True
    if c in FAIL_CODES:
        # Any other registered code already says what happened (#1578).
        return False
    low = (raw or "").lower()
    return "timeout after" in low or "true pi timeout" in low or "pi agent timeout" in low


def user_message_for_error(
    raw: str | None, *, code: str | None = None, has_deliverable: bool = False
) -> str:
    if raw and raw.startswith(PERSONAL_ENDPOINT_ERROR_TAG):
        # Never through teacher_safe(): the classified reason is already
        # vendor-free, and teacher_safe's generic leak list (「模型」…) would
        # otherwise swallow a legitimately specific personal-endpoint reason.
        return f"你的接口出错了：{personal_endpoint_reason(raw[len(PERSONAL_ENDPOINT_ERROR_TAG):])}"
    if is_wall_timeout_code(code, raw):
        # Prefer the pause copy. Budget in the reason if present.
        m = re.search(r"timeout after (\d+)s", (raw or ""), re.IGNORECASE)
        sec = int(m.group(1)) if m else 0
        return wall_stop_teacher_text(max_seconds=sec, has_deliverable=has_deliverable)
    return teacher_safe(_with_deliverable_hint(_map_error(raw, code=code), has_deliverable))


def _map_error(raw: str | None, *, code: str | None = None) -> str:
    text = (raw or "").strip()
    low = text.lower()
    c = (code or "").lower()
    entry = FAIL_CODES.get(c)
    # "tool cancelled" is our tool server's own 409 for a tool open when the run
    # stopped, whatever stop code it carries (wall.stop, pi.no_progress, …).
    if low == "tool cancelled":
        return _CANCELLED_TEXT
    if entry is not None and entry.text is not None:
        return entry.text
    # A registered code without fixed copy carries another layer's words: classify
    # those, but never claim a cause only its own code may (run wall, stream cut,
    # restart, cancel, unanswered question). Guessing is for code-less sources.
    guess = entry is None

    if c == "sandbox.fetch_failed" and re.search(r"（ERR_[A-Z0-9_]+，", text):
        return f"未能完成：{text[:160]}"
    if is_input_too_long(text):
        return _INPUT_TOO_LONG_TEXT
    if guess and "超时未选" in text:
        return _ASK_TIMEOUT_TEXT
    if "unable to open database file" in low:
        return "服务繁忙，请稍后重试。"
    if "token cap" in low:
        return _TOKEN_CAP_TEXT
    # New API pre-hold / user quota. Live 2026-09-19: remaining ~$2.56, pre-hold
    # ~$2.86 mapped as generic new_api_error → teachers were told「网关出网」.
    if (
        "insufficient_user_quota" in low
        or "预扣费额度失败" in text
        or "剩余额度" in text
    ):
        return "Pico 这会儿用不了，请稍后再试；一直这样请告诉学校管理员。不是你的问题写错。"
    # New API relay could not reach its upstream (live 2026-09-11/12: the gateway
    # box inherited a host proxy that reset every call). Not the teacher's input,
    # not a first-byte timeout — say so, and point the admin at gateway egress.
    if (
        "do_request_failed" in low
        or "do request failed" in low
        or "new_api_error" in low
        or "upstream error" in low
    ):
        return "这次没连上，请再发一次。一直这样请告诉学校管理员，不是你的问题写错。"
    if (
        "524" in low
        or "等首包" in text
        # Any coded timeout but the tools whose own copy follows below: that layer
        # waited too long; the run's time cap is only its own code (#1595).
        or (c and c not in _OWN_TIMEOUT_CODES and ("timeout" in low or "timed out" in low))
        or (
            not c
            and ("timeout waiting for response" in low or "runner queue timed out" in low)
        )
    ):
        return _WAIT_TEXT
    # AIProxy 503 is「上游不可用」, not a first-byte timeout; do not tell the
    # teacher to keep the stream open.
    if (
        "temporarily unavailable" in low
        or "(503)" in low
        or "error code: 503" in low
        or "overloaded" in low
        or "server_error" in low
        or text.startswith(BUSY_TEXT)
    ):
        return f"{BUSY_TEXT}不是你的问题写错。"
    if (
        "stream_read_error" in low
        or "stream ended abnormally" in low
        or "soft_errors" in low
        or (
            c == "true_pi.assistant_error"
            and ("eof" in low or "bad_response" in low)
        )
        # The reply's HTTP stream was cut (undici "terminated"), not a restart here.
        or (not guess and "terminated" in low)
    ):
        return "回复中途断了。已经生成的文件还在，可以直接打开；需要的话再发一次。"
    if guess and "event stream closed before agent_end" in low:
        return _STREAM_CLOSED_TEXT
    if not c and ("timeout" in low or "timed out" in low):
        return _WALL_TEXT
    if guess and "cancelled" in low:
        # Distinct from input-bar「停止生成」(screen-only): this is ledger cancel.
        return _CANCELLED_TEXT
    if c.startswith("diagram.") or "结构图" in text:
        if c == "diagram.timeout" or "超时" in text:
            return "结构图超时。请稍后重试，不能假装画出结构图。"
        if c == "diagram.unsupported":
            return text or "这一档只支持 mermaid。D2 还没接，不能假装画出结构图。"
        if c == "diagram.parse":
            return text or "这段结构图语法不对，我没画出来。"
        return text or "这次没能画出结构图。请稍后重试，不能假装画出来。"
    # Image before generic「未配置」— never recommend SiliconFlow (owner rejected).
    # Run-level code is often tool.write_failed with already-humanized copy; do not
    # remap provider/runtime fails to ZHIPU_API_KEY unconfigured.
    if (
        c.startswith("image.")
        or "不能编造" in text
        or "出图" in text
        or "硅基" in text
    ):
        if c == "image.timeout" or "超时" in text:
            return "出图超时。请稍后重试，不能编造图片。"
        if c == "image.provider_rejected" or "硅基流动已否决" in text:
            return "这次没能出图。请稍后重试，不能编造图片。"
        if (
            c == "image.unconfigured"
            or "尚未接通" in text
            or ("zhipu_api_key" in low and ("未" in text or "写入" in text))
            or ("gemini_api_key" in low and ("未" in text or "写入" in text))
        ):
            return "出图还没开通，请告诉学校管理员。不能编造图片。"
        # image.provider / image.invalid / tool.write_failed with「没能出图」/ etc.
        return "这次没能出图。请稍后重试，不能编造图片。"
    if c in ("office.timeout", "artifact.not_ooxml", "artifact.not_binary", "artifact.not_found") or (
        "找不到" in text and ("文件" in text or "原件" in text or "word" in low or "ppt" in low)
    ):
        if c == "office.timeout":
            return "改文档超时。请换更小的文件或稍后再试。"
        return "找不到可改的 Word/PPT 原件。请先在工作台上传后再改。"
    if (
        "no kimi_api_key" in low or "尚未配置" in text or "kimi_api_key" in low
        or "no deepseek" in low
        or "deepseek_api_key" in low
        or "blocked s1" in low
        or "api key" in low
        or "authentication" in low
        or "unauthorized" in low
        or "401" in low
        or "model.unconfigured" in low
        or c in ("model.unconfigured", "model.unauthorized")
    ):
        return "Pico 这会儿用不了，请告诉学校管理员。不是你的问题写错。"
    if "rate limit" in low or "429" in low or c in ("rate_limit", "concurrency_limit"):
        if c == "concurrency_limit" or "concurrency" in low:
            return "当前对话繁忙（并发已满）。请稍后再试，或关闭其他进行中的任务。"
        return "请求太频繁了，请稍后再试。"
    if (
        c == "model.usage_limit"
        or "usage limit" in low
        or "insufficient_quota" in low
        or ("quota" in low and "exceed" in low)
    ):
        return "这会儿用的人多，请稍后再问，不要连点；不是你的问题写错。"
    if "empty model response" in low:
        return _EMPTY_REPLY_TEXT
    # Older runtime gates; no run writes these codes any more.
    if c in ("runtime.emergency_noop", "runtime.kimi_required"):
        return _RUNTIME_ADMIN_TEXT
    if "connect" in low or "connection" in low or "network" in low:
        return "这次没连上，请检查网络或稍后重试。"
    if guess and (
        "owner was lost" in low
        or "api restart" in low
        or "greenlet" in low
        # LibreChat stream death after process kill (main bubble often shows this)
        or "terminated" in low
        or "processing the request: terminated" in low
    ):
        return _API_RESTART_TEXT
    if c in ("kb.miss", "kb.not_found") or "honest_miss" in low or "未在已挂载" in text:
        return "未在已挂载材料中找到依据。请先生成或上传材料后再问，或换关键词。"
    if c.startswith("mcp.") or "mcp allowlist" in low or "mcp_bridge" in low:
        return "这个工具暂时用不了，请告诉学校管理员。"
    if "not found" in low:
        return "找不到对应的会话或运行记录。"
    if (
        "database is locked" in low
        or "operationalerror" in low
        or "sqlite3" in low
        or "disk i/o" in low
    ):
        return "服务繁忙，请稍后重试。若刚点了停止，请刷新查看是否已结束。"
    if "missing bearer" in low or "invalid token" in low or "expired" in low:
        return "登录已失效，请打开设置重新获取令牌。"
    if "cross_school" in low or "cross-school" in low or "tenant" in low:
        return "这是别的学校的内容，跨校不能看。"
    if (
        c == "max_steps"
        or "max_steps" in low
        or "max steps" in low
        or "step limit" in low
        or "too many steps" in low
        or "reached the step limit" in low
    ):
        return _STEP_LIMIT_TEXT
    if c in ("circuit_breaker", "circuit.breaker") or "熔断" in text:
        return _NO_PROGRESS_TEXT
    if "max_tokens" in low or "token cap" in low:
        return _TOKEN_CAP_TEXT
    if (
        "event_contract" in low
        or "kimi.runtime" in low
        or "pi.runtime" in low
        or "filenotfound" in low
        or ("no such file" in low and any(x in low for x in ("agent", "yaml", "system.md", "pico-kimi")))
    ):
        return _AGENT_FAILED_TEXT
    if not text or (low.startswith("error code") and "undefined" in low):
        # LibreChat shell leaks「Error Code undefined: undefined」when the body is empty.
        return "出了点问题，请重试。若持续失败，请联系管理员。"
    if (
        "cannot read properties of undefined" in low
        or "cannot read property" in low
        or "reading 'startswith'" in low
        or 'reading "startswith"' in low
    ):
        return _AGENT_CRASH_TEXT
    if "an error occurred while processing" in low or (
        "403" in low and "status code" in low
    ):
        return "这次没完成。请再发一次。"
    # Keep short; avoid dumping stack traces
    if "traceback" in low or len(text) > 180:
        return "服务暂时出错，请重试。详情已记入运行日志。"
    return teacher_safe(f"未能完成：{text[:160]}")


def enrich_fail_payload(payload: dict, *, has_deliverable: bool = False) -> dict:
    """Failed run.status / run.error payloads expose user_message; a registered code
    also adds retryable / owner from FAIL_CODES (pico#1595), on a cancelled
    run.status too."""
    from pico_orchestrator.redact import redact_tenant_text

    out = dict(payload)
    raw = out.get("reason") or out.get("error") or out.get("message")
    code = out.get("code") if isinstance(out.get("code"), str) else None
    has_file = has_deliverable or bool(out.get("has_deliverable"))
    failed = out.get("status") == "failed" or "error" in out or out.get("reason")
    if failed:
        msg = user_message_for_error(
            str(raw) if raw else None, code=code, has_deliverable=has_file
        )
        out.setdefault("user_message", redact_tenant_text(msg))
    if failed or out.get("status") == "cancelled":
        entry = FAIL_CODES.get(code or "")
        if entry is not None:
            out.setdefault("retryable", entry.retryable)
            out.setdefault("owner", entry.owner)
    if "user_message" in out:
        # Whoever set it, a teacher reads it: never a model or vendor name.
        out["user_message"] = teacher_safe(str(out["user_message"] or ""))
    return out
