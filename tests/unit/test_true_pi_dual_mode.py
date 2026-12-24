"""F1/F2/F3 lock: true_pi dual-mode thinking + deep-lane circuit breaker.

T-DUAL-MODE-TRUE-PI-REVISE (#470) — never a global hardcoded thinking off.
Uses FakeTransport / spawn_command — no real pi binary required for CI.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import (
    FakeTransport,
    SubprocessTransport,
    true_pi_models_document,
    true_pi_windows_from_caps,
)
from pico_orchestrator.true_pi.runtime import run_true_pi_agent


@dataclass
class Principal:
    school_id: str = "school-a"
    membership_id: str = "member-a"
    scopes: list[str] | None = None


async def _not_cancelled() -> bool:
    return False


def test_spawn_command_fast_lane_thinking_off() -> None:
    """F1: pico-fast → --thinking off · model deepseek-v4-flash."""
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        model="deepseek-v4-flash",
        thinking=False,
    )
    cmd = t.spawn_command()
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "deepseek-v4-flash"
    assert "--thinking" in cmd
    assert cmd[cmd.index("--thinking") + 1] == "off"


def test_spawn_command_deep_lane_thinking_on() -> None:
    """F1: pico-deep → --thinking medium (0.84; 0.73 'on' is invalid)."""
    t = SubprocessTransport(
        session_dir=Path("/tmp/tp-sess"),
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r1",
        model="deepseek-reasoner",
        thinking=True,
    )
    cmd = t.spawn_command()
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "deepseek-reasoner"
    assert "--thinking" in cmd
    assert cmd[cmd.index("--thinking") + 1] == "medium"


def test_c1_true_pi_fast_context_128k_output_still_8k(tmp_path: Path) -> None:
    """C1: true_pi models.json contextWindow=128000 · maxTokens=8000 ≠ window."""
    caps = RunCaps(max_context=128_000, max_tokens=8_000, thinking_on=False)
    context, output = true_pi_windows_from_caps(caps)
    assert context == 128_000
    assert output == 8_000
    assert output != context
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-fast",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-fast",
        model="deepseek-v4-flash",
        thinking=False,
        max_context=context,
        max_tokens=output,
    )
    home = t.prepare_agent_home()
    raw = (home / "models.json").read_text(encoding="utf-8")
    assert "128000" in raw
    data = true_pi_models_document(
        provider="deepseek",
        model="deepseek-v4-flash",
        max_context=128_000,
        max_tokens=8_000,
    )
    overlay = data["providers"]["deepseek"]["modelOverrides"]["deepseek-v4-flash"]
    assert overlay["contextWindow"] == 128_000
    assert overlay["maxTokens"] == 8_000
    assert overlay["maxTokens"] != overlay["contextWindow"]
    written = json.loads(raw)
    assert (
        written["providers"]["deepseek"]["modelOverrides"]["deepseek-v4-flash"]["contextWindow"]
        == 128_000
    )
    assert (
        written["providers"]["deepseek"]["modelOverrides"]["deepseek-v4-flash"]["maxTokens"]
        == 8_000
    )
    cmd = t.spawn_command()
    assert "--thinking" in cmd
    assert cmd[cmd.index("--thinking") + 1] == "off"
    assert "--context" not in cmd


def test_c2_true_pi_deep_context_256k_output_still_32k(tmp_path: Path) -> None:
    """C2: true_pi models.json contextWindow=256000 · maxTokens=32000 ≠ window."""
    caps = RunCaps(max_context=256_000, max_tokens=32_000, thinking_on=True)
    context, output = true_pi_windows_from_caps(caps)
    assert context == 256_000
    assert output == 32_000
    assert output != context
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-deep",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-deep",
        model="deepseek-v4-flash",
        thinking=True,
        max_context=context,
        max_tokens=output,
    )
    raw = (t.prepare_agent_home() / "models.json").read_text(encoding="utf-8")
    assert "256000" in raw
    overlay = json.loads(raw)["providers"]["deepseek"]["modelOverrides"]["deepseek-v4-flash"]
    assert overlay["contextWindow"] == 256_000
    assert overlay["maxTokens"] == 32_000
    assert overlay["maxTokens"] != 256_000
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "medium"


def test_openai_responses_models_json_overlay(tmp_path: Path) -> None:
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-oai",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-oai",
        provider="openai",
        model="gpt-5.6-sol",
        thinking=True,
        max_context=128_000,
        max_tokens=8_000,
        base_url="https://superaichao.xin/openai",
        api="openai-responses",
        accept_image=True,
        thinking_level="medium",
    )
    home = t.prepare_agent_home()
    written = json.loads((home / "models.json").read_text(encoding="utf-8"))
    block = written["providers"]["openai"]
    assert block["baseUrl"] == "https://superaichao.xin/openai"
    assert block["api"] == "openai-responses"
    assert block["models"][0]["id"] == "gpt-5.6-sol"
    assert block["models"][0]["api"] == "openai-responses"
    assert block["models"][0]["thinkingLevelMap"]["medium"] == "medium"
    assert block["models"][0]["input"] == ["text", "image"]
    cmd = t.spawn_command()
    assert cmd[cmd.index("--provider") + 1] == "openai"
    assert cmd[cmd.index("--model") + 1] == "gpt-5.6-sol"
    assert cmd[cmd.index("--thinking") + 1] == "medium"


def test_gemini_models_json_uses_openai_completions_not_responses(tmp_path: Path) -> None:
    """Gemini overlay must pin chat/completions. Empty api used to inherit Pi's
    openai-responses default and crash (undefined.startsWith) on New API."""
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-gem",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-gem",
        provider="openai",
        model="gemini-3.8-flash",
        thinking=False,
        max_context=128_000,
        max_tokens=8_000,
        base_url="http://127.0.0.1:3000/v1",
        api="",
        accept_image=True,
    )
    written = json.loads((t.prepare_agent_home() / "models.json").read_text(encoding="utf-8"))
    block = written["providers"]["openai"]
    assert block["baseUrl"] == "http://127.0.0.1:3000/v1"
    assert block["api"] == "openai-completions"
    assert block["models"][0]["id"] == "gemini-3.8-flash"
    assert block["models"][0]["api"] == "openai-completions"
    assert block["models"][0]["api"] != "openai-responses"
    # pico#1320: both lanes think now — reasoning is always on and the gemini
    # thinkingLevelMap is always carried, fast and deep alike.
    assert block["models"][0]["reasoning"] is True
    assert block["models"][0]["thinkingLevelMap"]["off"] == "none"
    assert block["compat"]["thinkingFormat"] == "reasoning_effort"
    assert block["compat"]["supportsReasoningEffort"] is True
    assert "image" in block["models"][0]["input"]
    cmd = t.spawn_command()
    assert cmd[cmd.index("--thinking") + 1] == "off"


def test_gemini_deep_lane_keeps_reasoning_effort_map(tmp_path: Path) -> None:
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-gem-deep",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-gem-deep",
        provider="openai",
        model="gemini-3.8-flash",
        thinking=True,
        max_context=256_000,
        max_tokens=32_000,
        base_url="http://127.0.0.1:3000/v1",
        api="openai-completions",
        thinking_level="medium",
    )
    written = json.loads((t.prepare_agent_home() / "models.json").read_text(encoding="utf-8"))
    model = written["providers"]["openai"]["models"][0]
    assert model["reasoning"] is True
    assert model["thinkingLevelMap"]["off"] == "none"
    assert model["thinkingLevelMap"]["medium"] == "medium"
    assert t.spawn_command()[t.spawn_command().index("--thinking") + 1] == "medium"
    src = (
        Path(__file__).resolve().parents[2]
        / "services"
        / "orchestrator"
        / "pico_orchestrator"
        / "true_pi"
        / "runtime.py"
    ).read_text(encoding="utf-8")
    assert "openai-completions" in src
    assert "is_gemini_model" in src


def test_true_pi_runtime_source_passes_caps_windows() -> None:
    """runtime must feed caps.max_context into SubprocessTransport (not provider-only)."""
    src = (
        Path(__file__).resolve().parents[2]
        / "services"
        / "orchestrator"
        / "pico_orchestrator"
        / "true_pi"
        / "runtime.py"
    ).read_text(encoding="utf-8")
    assert "true_pi_windows_from_caps" in src
    assert "max_context=max_context" in src
    assert "prepare_agent_home()" in src
    assert "tool_server.start()" in src
    assert "max_tokens=max_out" in src
    assert "pi_api, pi_thinking_level = pi_wire(" in src
    assert '"high" if thinking_on else "low"' in src
    assert 'pi_thinking_level = "medium" if openai_brain else ""' not in src


def test_spawn_command_no_hardcoded_off_only_path() -> None:
    """F1 guard: spawn args must carry a per-instance thinking value."""
    for thinking in (True, False):
        t = SubprocessTransport(
            session_dir=Path("/tmp/tp-sess"),
            tool_url="http://127.0.0.1:1",
            tool_token="tok",
            run_id="r1",
            model="deepseek-v4-flash",
            thinking=thinking,
        )
        cmd = t.spawn_command()
        value = cmd[cmd.index("--thinking") + 1]
        assert value in {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
        assert value == ("medium" if thinking else "off")


@pytest.mark.asyncio
async def test_true_pi_deep_lane_breaker_bails_on_no_tool_progress() -> None:
    """F2: deep lane with zero tool success for ≥180s → pi.no_progress bailout."""

    # Scripted stream that never settles and never succeeds a tool: agent_start
    # then infinite turns without tool_execution_end success.
    scripted: list[dict[str, Any]] = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "turn_start"},
        {"type": "turn_start"},
    ]

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    transport = FakeTransport(scripted=scripted, assistant_text="")
    result = await run_true_pi_agent(
        prompt="深度空转任务",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(
            max_seconds=300,
            max_steps=48,
            thinking_on=True,
            no_progress_seconds=1,
        ),
        transport=transport,
        run_id="tp-breaker-deep",
    )
    assert result.status == "failed"
    assert "pi.no_progress" in (result.error or "") or "熔断" in (result.error or "")
    kinds = [k for k, _ in events]
    assert "circuit.breaker" in kinds
    failed = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    assert failed and failed[0].get("code") == "pi.no_progress"


@pytest.mark.asyncio
async def test_true_pi_fast_lane_never_trips_breaker() -> None:
    """F2: fast lane (thinking off) must not emit circuit.breaker."""

    scripted: list[dict[str, Any]] = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "turn_start"},
    ]

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    transport = FakeTransport(scripted=scripted, assistant_text="")
    result = await run_true_pi_agent(
        prompt="快速任务",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(
            max_seconds=1,
            max_steps=12,
            thinking_on=False,
            no_progress_seconds=1,
        ),
        transport=transport,
        run_id="tp-fast-no-breaker",
    )
    # Fast lane: no circuit.breaker event regardless of outcome (times out).
    kinds = [k for k, _ in events]
    assert "circuit.breaker" not in kinds
    assert result.status in {"failed", "succeeded"}


def test_pi_wire_responses_models_on_gemini_primary() -> None:
    """#1090: PICO_BRAIN_DEEP_MODEL / failover to gpt-5.6-sol under a Gemini brain got
    chat/completions; New API answers that in Responses shape Pi cannot parse."""
    from pico_orchestrator.true_pi.runtime import pi_wire

    wire = {"openai_brain": False, "openai_overlay": True}
    assert pi_wire("gpt-5.6-sol", thinking_on=True, **wire) == ("openai-responses", "high")
    assert pi_wire("grok-4.6", thinking_on=False, **wire) == ("openai-responses", "low")
    assert pi_wire("gemini-3.8-flash", thinking_on=True, **wire) == ("openai-completions", "high")
    assert pi_wire("gemini-3.8-flash", thinking_on=False, **wire) == ("openai-completions", "low")
    # GPT primary brain unchanged; DeepSeek direct unchanged.
    assert pi_wire("gpt-5.6-sol", thinking_on=False, openai_brain=True, openai_overlay=True) == (
        "openai-responses",
        "low",
    )
    assert pi_wire("deepseek-v4-flash", thinking_on=True, openai_brain=False, openai_overlay=False) == (
        "",
        "",
    )


def test_pi_wire_deepseek_backup_behind_new_api() -> None:
    """edu-core#3509: with no level Pi sent DeepSeek no reasoning_effort and it thought at its
    default (high) on the fast lane; on the openai provider it must ride chat/completions."""
    from pico_orchestrator.true_pi.client import true_pi_models_document
    from pico_orchestrator.true_pi.runtime import pi_wire

    wire = {"openai_brain": False, "openai_overlay": True}
    assert pi_wire("deepseek-flash", thinking_on=False, **wire) == ("openai-completions", "low")
    assert pi_wire("deepseek-flash", thinking_on=True, **wire) == ("openai-completions", "high")
    # A sidebar turn names medium (pico#1974); an explicit off still wins; GPT keeps its lane level.
    assert pi_wire("deepseek-flash", thinking_on=False, named_level="medium", **wire)[1] == "medium"
    assert pi_wire("deepseek-flash", thinking_on=False, thinking_override=False, named_level="medium", **wire)[1] == "off"
    assert pi_wire("gpt-6.2-sol", thinking_on=False, named_level="medium", **wire)[1] == "low"
    doc = true_pi_models_document(
        provider="openai",
        model="deepseek-flash",
        max_context=128000,
        max_tokens=8000,
        api="openai-completions",
    )
    entry = doc["providers"]["openai"]["models"][0]
    assert entry["input"] == ["text", "image"]
    # Pi's own DeepSeek compat: thinking.type + reasoning_content back on tool loops
    assert entry["compat"]["thinkingFormat"] == "deepseek"
    assert entry["compat"]["requiresReasoningContentOnAssistantMessages"] is True
    assert entry["compat"]["maxTokensField"] == "max_tokens"
    assert entry["thinkingLevelMap"]["low"] == "low" and entry["thinkingLevelMap"]["high"] == "high"


def test_pi_wire_gemini_backup_under_gpt_primary() -> None:
    """Live 10-14 14:26: GPT primary failed over to Gemini on Responses; Pi
    crashed on 'startsWith'. The backup rides its own wire."""
    from pico_orchestrator.true_pi.runtime import pi_wire

    wire = {"openai_brain": True, "openai_overlay": True}
    assert pi_wire("gemini-3.8-flash", thinking_on=False, **wire) == ("openai-completions", "low")
    assert pi_wire("grok-4.6", thinking_on=False, **wire) == ("openai-responses", "low")


@pytest.mark.parametrize("model", ["gpt-5.6-sol", "gemini-3.8-flash", "gemini-3.5-flash", "deepseek-flash"])
@pytest.mark.parametrize("entry", ["sidebar", "workbench", "sidebar_box"])
@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("effort", [None, "", "low", "medium", "high", "none", "off"])
@pytest.mark.asyncio
async def test_request_thinking_runtime_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    model: str, entry: str, deep: bool, effort: str | None,
) -> None:
    """#1619: real runtime construction, argv, models.json and Gemini proxy wire.

    Only the model process is fake; the runtime chooses the transport arguments.
    No keys or upstream calls. Each request starts with fresh caps.
    """
    from app.openai_compat import (
        ChatCompletionRequest,
        _caps_with_request_thinking,
        _caps_with_sidebar,
        _thinking_override,
    )
    from app.ws_proxy_router import gemini_thinking_body
    from pico_orchestrator.provider import ProviderConfig
    from pico_orchestrator.true_pi import runtime

    body = ChatCompletionRequest.model_validate({
        "messages": [], **({"reasoning_effort": effort} if effort is not None else {}),
    })
    caps = _caps_with_request_thinking(
        RunCaps(thinking_on=deep, backend_model=model, edu_sidebar=entry == "sidebar"),
        _thinking_override(body.reasoning_effort),
        body.reasoning_effort,
    )
    caps = _caps_with_sidebar(
        caps, edu_sidebar=entry != "workbench", box_turn=entry == "sidebar_box",
    )
    captured: list[SubprocessTransport] = []

    def make_transport(**kwargs: Any) -> FakeTransport:
        real = SubprocessTransport(**kwargs, binary="pi", ext=Path("/pico/tools.ts"))
        captured.append(real)
        fake = FakeTransport(scripted=[{"type": "agent_start"}, {"type": "agent_end"}],
                             assistant_text="正常回答")
        fake.prepare_agent_home = real.prepare_agent_home
        fake.sent_thinking_level = real.sent_thinking_level
        return fake

    cfg = ProviderConfig(name="deepseek", api_key="test-only",
                         base_url="http://127.0.0.1:3000/v1", model=model)
    monkeypatch.setattr(runtime, "resolve_provider", lambda: cfg)
    monkeypatch.setattr(runtime, "SubprocessTransport", make_transport)
    monkeypatch.setattr(runtime, "box_mode_for", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "persist_memory_dir", lambda **kw: None)
    monkeypatch.setattr(runtime, "want_plan_mode_extension", lambda **kw: False)

    receipts: list[Any] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        if kind == "run.model":
            receipts.append(payload["thinking_level"])

    result = await runtime._run_true_pi_once(
        prompt="普通请求", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=caps, session_dir=tmp_path, run_id="request-wire",
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "正常回答"
    transport, = captured
    thinking_on = (deep if effort in (None, "") else effort not in {"none", "off"})
    if entry == "sidebar":
        thinking_on = False
    level = "off" if effort in {"none", "off"} else "high" if thinking_on else "low"
    if effort in {"low", "medium", "high"} and not model.startswith("gpt"):
        level = effort  # edu-core#11560 / pico#1974: a named level is the model's level, the sidebar's too
    # Full argv snapshot: no field / GPT must remain byte-for-byte stable.
    assert transport.spawn_command() == [
        "pi", "--mode", "rpc", "--no-builtin-tools", "--no-context-files",
        "--no-extensions", "--session-dir", str(tmp_path), "--provider", "openai",
        "--model", model, "--thinking", level, "-e", "/pico/tools.ts",
    ]
    doc = json.loads((tmp_path / "pi-agent/models.json").read_text())
    block = doc["providers"]["openai"]
    model_entry = block["models"][0]
    if model.startswith("gpt"):
        assert block["api"] == "openai-responses"
        assert receipts == [model_entry["thinkingLevelMap"][level]] == [
            "none" if level == "off" else "medium"
        ]
    elif model.startswith("gemini"):
        assert block["api"] == "openai-completions"
        effort_wire = model_entry["thinkingLevelMap"][level]
        payload = json.dumps({"model": model, "reasoning_effort": effort_wire}).encode()
        upstream = json.loads(gemini_thinking_body("chat/completions", payload))
        assert receipts == [upstream["extra_body"]["google"]["thinking_config"]["thinking_level"]]
        minimal_supported = model.lower().startswith(("gemini-3.5-flash", "gemini-3-flash"))
        assert upstream == {
            "model": model, "reasoning_effort": "none" if level == "off" else level,
            "extra_body": {"google": {"thinking_config": {
                "thinking_level": ("minimal" if minimal_supported else "low") if level == "off" else level,
            }}},
        }
    else:
        # Pi's existing DeepSeek compat emits thinking.type=disabled for off;
        # off is deliberately absent from its enabled-level map.
        assert model_entry["compat"]["thinkingFormat"] == "deepseek"
        assert "off" not in model_entry["thinkingLevelMap"]
        # DeepSeek has no medium: it runs as high, and the receipt says so.
        assert receipts == ["high" if level == "medium" else level]
        assert model_entry["thinkingLevelMap"] == {
            "minimal": "low", "low": "low", "medium": "high",
            "high": "high", "xhigh": "max",
        }


def test_responses_only_off_changes() -> None:
    entry = true_pi_models_document(
        provider="openai", model="gpt-5.6-sol", max_context=128000, max_tokens=8000,
        api="openai-responses",
    )["providers"]["openai"]["models"][0]
    assert entry["thinkingLevelMap"] == {
        "off": "none", "minimal": "medium", "low": "medium", "medium": "medium",
        "high": "medium", "xhigh": "medium",
    }
