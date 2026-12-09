import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "user_errors",
    Path(__file__).resolve().parents[2]
    / "services/orchestrator/pico_orchestrator/user_errors.py",
)
_mod = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(_mod)
user_message_for_error = _mod.user_message_for_error
enrich_fail_payload = _mod.enrich_fail_payload


def test_no_key_message():
    msg = user_message_for_error("BLOCKED S1: no KIMI_API_KEY or DEEPSEEK_API_KEY")
    assert "管理员" in msg
    assert "BLOCKED" not in msg
    assert "KEY" not in msg


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("Kimi Agent timeout after 14400s", "timeout"),
        (None, "timeout"),
        ("Kimi Agent timeout after 14400s", None),
        ("true pi timeout", None),
        ("pi agent timeout", None),
    ],
)
def test_timeout(raw, code):
    msg = user_message_for_error(raw, code=code)
    assert "不是系统报错" in msg
    assert "继续" in msg
    assert "【错误】" not in msg
    assert "15 分钟" not in msg


def _assert_rpc_timeout_message(msg):
    for phrase in ("等了太久没有回应", "再发一次", "不是你的问题写错"):
        assert phrase in msg
    for phrase in ("时间上限", "跑了一段时间", "继续", "timeout", "prompt", "abort"):
        assert phrase not in msg.lower()


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("timeout waiting for response prompt", "true_pi.rpc_error"),
        ("RPC request timeout", "true_pi.rpc_error"),
        ("RPC request timed out", "true_pi.rpc_error"),
        ("timeout waiting for response prompt", None),
        ("timeout waiting for response abort", None),
        ("runner queue timed out", None),
    ],
)
def test_rpc_timeout_is_not_run_budget(raw, code):
    _assert_rpc_timeout_message(user_message_for_error(raw, code=code))


@pytest.mark.parametrize("has_deliverable", [False, True])
def test_enrich_rpc_timeout_preserves_deliverable_hint(has_deliverable):
    payload = enrich_fail_payload(
        {
            "status": "failed",
            "error": "timeout waiting for response prompt",
            "code": "true_pi.rpc_error",
        },
        has_deliverable=has_deliverable,
    )
    _assert_rpc_timeout_message(payload["user_message"])
    assert ("已经生成的文件还在结果里" in payload["user_message"]) is has_deliverable


@pytest.mark.parametrize("timeout_text", ["timeout", "timed out"])
@pytest.mark.parametrize(
    ("raw", "code", "expected"),
    [
        ("mermaid render", "diagram.timeout", "结构图超时。请稍后重试，不能假装画出结构图。"),
        ("image request", "image.timeout", "出图超时。请稍后重试，不能编造图片。"),
        ("office command", "office.timeout", "改文档超时。请换更小的文件或稍后再试。"),
    ],
)
def test_tool_timeout_keeps_specific_message(raw, code, expected, timeout_text):
    msg = user_message_for_error(f"{raw} {timeout_text}", code=code)
    assert msg == expected
    assert "时间上限" not in msg


@pytest.mark.parametrize("raw", ["request timeout", "request timed out"])
def test_generic_timeout_keeps_existing_run_budget_message(raw):
    assert user_message_for_error(raw) == _mod.wall_stop_teacher_text(max_seconds=0)


def test_personal_endpoint_timeout_keeps_own_interface_message():
    msg = user_message_for_error(_mod.PERSONAL_ENDPOINT_ERROR_TAG + "request timeout")
    assert msg == "你的接口出错了：等待太久没有回应，请稍后再试"
    assert "时间上限" not in msg


def test_http_524_keeps_wait_message():
    _assert_rpc_timeout_message(user_message_for_error("HTTP 524"))


def test_non_timeout_rpc_error_is_not_wait_message():
    msg = user_message_for_error("broken pipe", code="true_pi.rpc_error")
    assert "等了太久没有回应" not in msg
    assert msg == "未能完成：broken pipe"


@pytest.mark.parametrize("raw", [None, ""])
@pytest.mark.parametrize("code", [None, "true_pi.rpc_error"])
def test_empty_error_keeps_safe_message(raw, code):
    assert user_message_for_error(raw, code=code) == (
        "出了点问题，请重试。若持续失败，请联系管理员。"
    )


@pytest.mark.parametrize(
    ("error_code", "reason"),
    [
        ("ERR_CONNECTION_REFUSED", "该公开页拒绝连接"),
        ("ERR_CONNECTION_TIMED_OUT", "打开公开页超时"),
    ],
)
def test_sandbox_network_error_preserves_teacher_safe_reason(error_code, reason):
    headline = f"页面打开失败（{error_code}，{reason}）"
    long_address = f"https://example.invalid/{'a' * 300}"
    msg = user_message_for_error(
        f"{headline}：地址 {long_address}", code="sandbox.fetch_failed",
    )
    assert msg.startswith(f"未能完成：{headline}")
    assert len(msg) <= 180
    assert "请检查网络" not in msg

    from pico_orchestrator.teacher_text import GENERIC_RETRY

    assert user_message_for_error(
        f"{headline}：地址 https://example.invalid/OPENAI_API_KEY", code="sandbox.fetch_failed",
    ) == GENERIC_RETRY


def test_wall_stop_copy():
    text = _mod.wall_stop_teacher_text(max_seconds=14400, has_deliverable=True)
    assert "约 4 小时" in text
    assert "不是系统报错" in text
    assert "已经生成的文件" in text


@pytest.mark.parametrize("raw", ["超时未选，没有继续。请再发一次。", "question timed out"])
def test_ask_timeout_is_not_run_budget(raw):
    msg = user_message_for_error(
        raw,
        code="ask.timeout",
    )
    assert "超时未选" in msg
    assert "15 分钟" not in msg
    assert "确认执行" not in msg
    assert "时间上限" not in msg


def test_max_steps_mentions_retry():
    msg = user_message_for_error("Kimi Agent reached the step limit", code="kimi.max_steps")
    assert "步骤" in msg
    assert "再跑一次" in msg


def test_enrich():
    p = enrich_fail_payload({"status": "failed", "reason": "token_cap", "code": "token_cap"})
    assert "user_message" in p
    assert "上限" in p["user_message"]

def test_sqlite_lock_not_leaked_to_user() -> None:
    msg = user_message_for_error("(sqlite3.OperationalError) database is locked")
    assert "sqlite" not in msg.lower()
    assert "OperationalError" not in msg
    assert "重试" in msg or "繁忙" in msg


def test_kimi_contract_and_runtime_errors_are_user_safe() -> None:
    msg = user_message_for_error("partial ToolCall", code="kimi.event_contract")
    assert "智能体" in msg
    assert "ToolCall" not in msg
    msg2 = user_message_for_error(
        "FileNotFoundError: /tmp/x/system.md", code="kimi.runtime_error"
    )
    assert "智能体" in msg2
    assert "FileNotFound" not in msg2


def test_capacity_and_emergency_messages_are_human() -> None:
    busy = user_message_for_error("chat capacity exceeded", code="concurrency_limit")
    assert "繁忙" in busy or "并发" in busy
    assert "traceback" not in busy.lower()
    rl = user_message_for_error("429 rate limit", code="rate_limit")
    assert "限流" in rl or "频繁" in rl
    noop = user_message_for_error(
        "PICO_LEGACY_AGENT_LOOP_EMERGENCY is no-op",
        code="runtime.emergency_noop",
    )
    assert "Pi" in noop or "编排" in noop or "Kimi" in noop or "过渡" in noop
    assert "run_agent_loop" not in noop


def test_api_restart_owner_lost_is_human_with_rerun_cta() -> None:
    msg = user_message_for_error(
        "run owner was lost during API restart", code="api.restart"
    )
    assert "重启" in msg or "维护" in msg
    assert "重新运行" in msg
    assert "owner was lost" not in msg.lower()
    cancelled = user_message_for_error("cancelled", code="cancelled")
    assert "云端" in cancelled or "停止" in cancelled
    assert "停止生成" not in cancelled  # not the input-bar screen-only copy


def test_stream_terminated_english_is_human_with_rerun_cta() -> None:
    """LibreChat main bubble often surfaces this after process kill — never leave raw English."""
    for raw in (
        "terminated",
        "An error occurred while processing the request: terminated",
        "Something went wrong. Here's the specific error message we encountered: terminated",
    ):
        msg = user_message_for_error(raw)
        assert "维护" in msg or "重启" in msg
        assert "重新运行" in msg
        assert "terminated" not in msg.lower()
        assert "something went wrong" not in msg.lower()


def test_image_unconfigured_not_model_key() -> None:
    msg = user_message_for_error(
        "出图尚未接通。请管理员在主机写入 GEMINI_API_KEY"
        "（或 PICO_IMAGE_GATEWAY_URL + PICO_IMAGE_GATEWAY_KEY）后重试，不能编造图片。",
        code="image.unconfigured",
    )
    assert "不能编造" in msg
    assert "DEEPSEEK" not in msg
    assert "SILICONFLOW" not in msg


def test_image_provider_run_fail_not_blamed_on_missing_zhipu() -> None:
    """Live bug 2026-08-27: tool returned image.provider; run failed as
    tool.write_failed with already-humanized「这次没能出图」; enrich remapped
    that copy to「ZHIPU_API_KEY 尚未接通」because code was not image.*.
    """
    from pico_orchestrator.user_errors import enrich_fail_payload

    human = "这次没能出图。请稍后重试，不能编造图片。"
    # Direct remap with run-level code (what enrich_fail_payload does).
    msg = user_message_for_error(human, code="tool.write_failed")
    assert "ZHIPU" not in msg
    assert "尚未接通" not in msg
    assert "没能出图" in msg

    payload = enrich_fail_payload(
        {
            "status": "failed",
            "reason": human,
            "code": "tool.write_failed",
            "runtime": "pi-true",
        }
    )
    assert "ZHIPU" not in payload["user_message"]
    assert "尚未接通" not in payload["user_message"]
    assert "没能出图" in payload["user_message"]


def test_image_siliconflow_rejected_copy() -> None:
    msg = user_message_for_error(
        "出图提供商硅基流动已否决，不再调用。请使用 Gemini 或智谱出图，不能编造图片。",
        code="image.provider_rejected",
    )
    assert "没能出图" in msg
    assert "Gemini" not in msg and "智谱" not in msg and "硅基" not in msg
    assert "SILICONFLOW" not in msg


def test_new_api_quota_is_not_blamed_on_gateway_egress() -> None:
    raw = (
        '403: {"message":"预扣费额度失败, 用户剩余额度: ＄2.562234, 需要预扣费额度: ＄2.863500 '
        '(request id: 202609192333451284779928268d9d6jkRLE2UV)","type":"new_api_error",'
        '"param":"","code":"insufficient_user_quota"}'
    )
    msg = user_message_for_error(raw, code="true_pi.assistant_error")
    assert "额度" not in msg
    assert "管理员" in msg
    assert "不是你的问题" in msg
    assert "网关出网" not in msg
    assert "没连上上游" not in msg
    assert "insufficient_user_quota" not in msg
    assert "request id" not in msg.lower()


def test_new_api_relay_failure_is_not_blamed_on_teacher_or_first_byte() -> None:
    """Live 2026-09-11/12 (#985): New API → AIProxy through a host proxy reset every
    call. Ledger text was the raw 500 body; teachers saw「服务暂时出错」."""
    raw = (
        'OpenAI API error (500): {"message":"upstream error: do request failed '
        '(request id: 2026091208481675W6PHaGlr)","type":"new_api_error","param":"",'
        '"code":"do_request_failed"}'
    )
    msg = user_message_for_error(raw, code="true_pi.assistant_error")
    assert "中转" not in msg
    assert "再发一次" in msg
    assert "不是你的问题" in msg
    assert "首包" not in msg
    assert "do_request_failed" not in msg
    assert "request id" not in msg.lower()
    # Legacy provider path wraps the same body.
    wrapped = user_message_for_error(
        "模型调用失败：Error code: 500 - {'error': {'message': 'upstream error: do request "
        "failed (request id: x)', 'type': 'new_api_error', 'code': 'do_request_failed'}}"
    )
    assert "中转" not in wrapped
    assert "再发一次" in wrapped
    assert "Error code" not in wrapped


def test_aiproxy_503_is_unavailable_not_524_first_byte() -> None:
    msg = user_message_for_error(
        'OpenAI API error (503): {"message":"AIProxy service is temporarily unavailable. '
        'Please try again later.","type":"api_error","param":"","code":"api_error"}'
    )
    assert "503" not in msg and "忙" in msg
    assert "首包" not in msg
    assert "不要关流" not in msg
    assert "temporarily unavailable" not in msg.lower()
    # A real 524 is a long wait, said plainly.
    msg524 = user_message_for_error("HTTP 524: AIProxy service is temporarily unavailable")
    assert "太久" in msg524
    assert "524" not in msg524


def test_upstream_overloaded_english_is_human() -> None:
    msg = user_message_for_error(
        "server_error: Our servers are currently overloaded. Please try again later.",
        code="true_pi.assistant_error",
    )
    assert "忙" in msg
    assert "overloaded" not in msg.lower()
    assert "server_error" not in msg.lower()
    assert not msg.startswith("未能完成")
    assert "结果里" not in msg


def test_overloaded_with_landed_file_points_at_results() -> None:
    msg = user_message_for_error(
        "server_error: Our servers are currently overloaded. Please try again later.",
        code="true_pi.assistant_error",
        has_deliverable=True,
    )
    assert "忙" in msg
    assert "结果里" in msg
    assert "overloaded" not in msg.lower()
    p = enrich_fail_payload(
        {
            "status": "failed",
            "reason": "server_error: overloaded",
            "code": "true_pi.assistant_error",
            "has_deliverable": True,
        }
    )
    assert "结果里" in p["user_message"]


def test_key_copy_names_no_plumbing() -> None:
    msg = user_message_for_error("401 unauthorized", code="model.unconfigured")
    assert "New API" not in msg
    assert "管理员" in msg
    assert "KIMI_API_KEY" not in msg
    assert "DEEPSEEK_API_KEY" not in msg


def test_shell_undefined_error_code_is_human() -> None:
    msg = user_message_for_error("Error Code undefined: undefined")
    assert "undefined" not in msg.lower()
    assert "重试" in msg


def test_upstream_403_english_is_not_dumped() -> None:
    msg = user_message_for_error(
        "An error occurred while processing the request: 403 status code (no body)"
    )
    assert "未能完成" not in msg
    assert "403" not in msg
    assert "An error occurred" not in msg
    assert "再发一次" in msg


def test_js_startswith_crash_is_not_dumped_to_teacher() -> None:
    raw = "Cannot read properties of undefined (reading 'startsWith')"
    msg = user_message_for_error(raw, code="true_pi.assistant_error")
    assert "未能完成" not in msg
    assert "startsWith" not in msg
    assert "undefined" not in msg.lower()
    assert "再发一次" in msg
    old = user_message_for_error("Cannot read property 'startsWith' of undefined")
    assert "startsWith" not in old
    assert not old.startswith("未能完成")


def test_enrich_restart_payload_sets_user_message() -> None:
    p = enrich_fail_payload(
        {
            "status": "failed",
            "error": "run owner was lost during API restart",
            "code": "api.restart",
        }
    )
    assert "user_message" in p
    assert "重新运行" in p["user_message"]
    assert "owner was lost" not in p["user_message"].lower()


def test_true_pi_stream_closed_copy_distinguishes_deliverable_and_leaks_nothing() -> None:
    raw = "True Pi event stream closed before agent_end"
    msg_none = user_message_for_error(raw, code="true_pi.stream_closed", has_deliverable=False)
    assert "断开" in msg_none and "再试一次" in msg_none
    for forbidden in (
        "时间上限",
        "跑了一段时间",
        "已经生成的文件",
        "文件还在",
        "结果里",
        "Pico",
        "timeout",
        "21600",
    ):
        assert forbidden not in msg_none

    msg_saved = user_message_for_error(raw, code="true_pi.stream_closed", has_deliverable=True)
    assert "断开" in msg_saved
    assert "已经生成的文件" in msg_saved and "结果里" in msg_saved
    assert "时间上限" not in msg_saved and "跑了一段时间" not in msg_saved

    # Without explicit code, raw stream-closed text still maps honestly.
    assert user_message_for_error(raw, has_deliverable=False) == msg_none

    # Role / tenant / model / path tokens in raw error never leak or diverge across users.
    noisy_a = f"{raw} school-alpha member-101 gemini-3.8-flash /srv/work/out.docx"
    noisy_b = f"{raw} school-beta member-202 deepseek-chat /tmp/box/a.xlsx"
    assert user_message_for_error(noisy_a, code="true_pi.stream_closed") == msg_none
    assert user_message_for_error(noisy_b, code="true_pi.stream_closed") == msg_none
    for secret in ("school-", "member-", "gemini", "deepseek", "/srv", "/tmp"):
        assert secret not in msg_none

    p_no = enrich_fail_payload(
        {"status": "failed", "reason": raw, "code": "true_pi.stream_closed"},
        has_deliverable=False,
    )
    p_yes = enrich_fail_payload(
        {"status": "failed", "reason": raw, "code": "true_pi.stream_closed"},
        has_deliverable=True,
    )
    assert p_no["user_message"] == msg_none
    assert p_yes["user_message"] == msg_saved




# --- #1595: registered codes word by code, never by another code's guess ---------

is_wall_timeout_code = _mod.is_wall_timeout_code


@pytest.mark.parametrize(
    "code",
    [
        "true_pi.rpc_error",
        "true_pi.assistant_error",
        "tool.write_failed",
        "model.unconfigured",
        "true_pi.extension_error",
    ],
)
@pytest.mark.parametrize(
    "raw", ["Request timed out.", "tool call timeout", "true pi timeout after 21600s"]
)
def test_carrier_code_timeout_words_are_not_run_budget(code, raw):
    """#1578 for every code that carries another layer's words, not only rpc_error."""
    _assert_rpc_timeout_message(user_message_for_error(raw, code=code))


@pytest.mark.parametrize(
    ("code", "expected_part"),
    [
        ("true_pi.stream_closed", "执行中途断开"),
        ("api.restart", "服务维护或重启"),
        ("ask.timeout", "超时未选"),
        ("cancelled", "云端任务已停止"),
        ("true_pi.no_progress", "卡在同一步"),
        ("pi.empty_response", "没有生成可见回复"),
    ],
)
@pytest.mark.parametrize("raw", ["timeout after 21600s", "Request timed out.", "terminated"])
def test_fixed_code_copy_ignores_misleading_raw(code, expected_part, raw):
    msg = user_message_for_error(raw, code=code)
    assert expected_part in msg
    assert "时间上限" not in msg and "21600" not in msg


def test_model_unconfigured_still_points_at_admin_without_a_classified_reason():
    for raw in ("first token stall after 25s", "True Pi requires DEEPSEEK_API_KEY"):
        assert "管理员" in user_message_for_error(raw, code="model.unconfigured")


def test_wall_timeout_by_words_only_without_a_registered_code():
    assert is_wall_timeout_code("timeout")
    assert is_wall_timeout_code(None, "Kimi Agent timeout after 14400s")
    assert not is_wall_timeout_code("true_pi.rpc_error", "timeout after 21600s")
    assert not is_wall_timeout_code("true_pi.stream_closed", "true pi timeout")
    assert not is_wall_timeout_code("runner.restart", "pi agent timeout")


def test_carrier_code_does_not_borrow_restart_or_cancel_copy():
    cut = user_message_for_error("terminated", code="true_pi.assistant_error")
    assert "回复中途断了" in cut
    assert "重启" not in cut
    stopped = user_message_for_error("request cancelled", code="true_pi.assistant_error")
    assert "云端任务已停止" not in stopped


def test_uncoded_sources_still_guess_from_words():
    assert "云端任务已停止" in user_message_for_error("request cancelled")
    assert "执行中途断开" in user_message_for_error("event stream closed before agent_end")
    assert "超时未选" in user_message_for_error("超时未选")


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("True Pi produced no agent events", "true_pi.no_events"),
        ("True Pi error (KeyError)", "true_pi.runtime_error"),
    ],
)
def test_internal_failures_show_no_internal_words(raw, code):
    msg = user_message_for_error(raw, code=code)
    assert "Pi" not in msg and "Error" not in msg
    assert msg.endswith("不是你的问题写错。")
