import pytest
from pico_orchestrator import brain_ha
from pico_orchestrator.brain_ha import brain_candidates, should_failover


@pytest.fixture(autouse=True)
def _fresh_stalls(monkeypatch):
    monkeypatch.setattr(brain_ha, "_stall_times", {})


class _Res:
    def __init__(self, status: str, error: str = "", code: str = "") -> None:
        self.status = status
        self.error = error
        self.code = code


def test_candidates_primary_then_fallbacks(monkeypatch) -> None:
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6,gpt-5.6-sol")
    assert brain_candidates("gemini-3.8-flash", long_session=True)[:3] == [
        "gemini-3.8-flash",
        "grok-4.6",
        "gpt-5.6-sol",
    ]


def test_deepseek_is_the_first_backup_by_default(monkeypatch) -> None:
    """edu-core#3509 (owner 10-21): DeepSeek is the backup now, a primary later."""
    monkeypatch.delenv("PICO_BRAIN_FALLBACKS", raising=False)
    monkeypatch.setenv("PICO_LONG_SESSION_MODELS", "gpt-5.6-sol")
    assert brain_candidates("gemini-3.8-flash") == ["gemini-3.8-flash", "deepseek-flash", "grok-4.6"]
    assert brain_candidates("gemini-3.8-flash", long_session=True)[1] == "deepseek-flash"


def test_failover_only_on_channel_death() -> None:
    assert should_failover(_Res("failed", "Failed to get available channel for model x"))
    assert not should_failover(_Res("succeeded", "ok"))
    assert not should_failover(_Res("cancelled"))
    assert not should_failover(_Res("failed", "timeout after 10s", "timeout"))


def test_resume_note_and_prompt_name_no_model() -> None:
    from pico_orchestrator.teacher_text import leaks
    from pico_orchestrator.true_pi.runtime import resume_prompt, resume_teacher_note

    assert not leaks(resume_teacher_note(1))
    assert not leaks(resume_teacher_note(2, tool_hang=True))
    raw = 'OpenAI API error (400): {"message":"Invalid request."}'
    assert "OpenAI" not in resume_prompt(raw)


async def _drive(monkeypatch, attempts):
    """Run the live HA loop over scripted attempts: [(events, RunResult), ...]."""
    from types import SimpleNamespace

    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi import runtime

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6")
    seen: list[tuple[str, dict]] = []
    tried: list[str] = []
    script = list(attempts)

    async def fake_once(*, emit, caps, **_kw):
        tried.append(caps.backend_model)
        events, result = script.pop(0)
        for kind, payload in events:
            await emit(kind, payload)
            # A live event must reach the real emitter before the attempt ends.
            if kind == "tool.call":
                assert ("tool.call", payload) in seen
        return result

    async def emit(kind, payload):
        seen.append((kind, payload))

    async def never():
        return False

    monkeypatch.setattr(runtime, "_run_true_pi_once", fake_once)
    last = await runtime.run_true_pi_agent(
        prompt="x",
        principal=SimpleNamespace(school_id="s", membership_id="m"),
        emit=emit,
        is_cancelled=never,
        caps=RunCaps(backend_model="gemini-3.8-flash"),
    )
    return last, seen, tried


async def test_events_stream_live_once_model_answers(monkeypatch) -> None:
    from pico_orchestrator.run_types import RunResult

    ok = RunResult(status="succeeded", final_text="done")
    last, seen, tried = await _drive(
        monkeypatch,
        [([("run.status", {"status": "running"}), ("tool.call", {"tool": "bash"})], ok)],
    )
    assert last.status == "succeeded"
    assert tried == ["gemini-3.8-flash"]
    assert [k for k, _ in seen] == ["run.status", "tool.call"]


async def test_dead_channel_before_output_fails_over_quietly(monkeypatch) -> None:
    from pico_orchestrator.run_types import RunResult

    dead = RunResult(status="failed", final_text="", error="upstream error: do request failed")
    ok = RunResult(status="succeeded", final_text="done")
    last, seen, tried = await _drive(
        monkeypatch,
        [
            ([("run.status", {"status": "running"})], dead),
            ([("tool.call", {"tool": "bash"})], ok),
        ],
    )
    assert last.status == "succeeded"
    assert tried == ["gemini-3.8-flash", "grok-4.6"]
    kinds = [k for k, _ in seen]
    # The switch is invisible: no note, no model name, only the live work.
    assert kinds == ["tool.call"]


async def test_no_restart_after_teacher_saw_progress(monkeypatch) -> None:
    from pico_orchestrator.run_types import RunResult

    dead = RunResult(status="failed", final_text="", error="upstream error: do request failed")
    last, seen, tried = await _drive(
        monkeypatch,
        [([("tool.call", {"tool": "bash"}), ("run.status", {"status": "failed"})], dead)],
    )
    assert last.status == "failed"
    assert tried == ["gemini-3.8-flash"]
    assert [k for k, _ in seen] == ["tool.call", "run.status"]


def test_down_model_goes_last_then_returns(monkeypatch) -> None:
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6,gpt-5.6-sol")
    now = [100.0]
    monkeypatch.setattr(brain_ha.time, "monotonic", lambda: now[0])
    brain_ha.mark_down("gemini-3.8-flash")
    assert brain_candidates("gemini-3.8-flash", long_session=True) == [
        "grok-4.6",
        "gpt-5.6-sol",
        "gemini-3.8-flash",
    ]
    now[0] += 301
    assert brain_candidates("gemini-3.8-flash")[0] == "gemini-3.8-flash"


async def test_third_stall_within_window_marks_only_that_model_down(monkeypatch) -> None:
    from types import SimpleNamespace

    from pico_orchestrator.run_types import RunResult

    now = [100.0]
    monkeypatch.setattr(brain_ha, "time", SimpleNamespace(monotonic=lambda: now[0]))
    primary = "gemini-3.8-flash"
    backup = "grok-4.6"
    stalled = RunResult(
        status="failed", final_text="", error="first token stall", code="model.unconfigured"
    )
    ok = RunResult(status="succeeded", final_text="done")
    attempts = [([], stalled), ([], ok)]

    await _drive(monkeypatch, attempts)
    now[0] += 30
    await _drive(monkeypatch, attempts)
    brain_ha.record_stall(backup)
    assert brain_candidates(primary, long_session=True) == [primary, backup]

    now[0] += 30
    last, _, tried = await _drive(monkeypatch, attempts)
    assert last.status == "succeeded"
    assert tried == [primary, backup]
    assert brain_ha.is_down(primary)
    assert brain_candidates(primary, long_session=True) == [backup, primary]

    now[0] += brain_ha.STALL_DOWN_S - 1
    assert brain_ha.is_down(primary)
    now[0] += 1
    assert brain_candidates(primary, long_session=True) == [primary, backup]


def test_stalls_expire_individually_in_rolling_window(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr(brain_ha.time, "monotonic", lambda: now[0])
    primary = "gemini-3.8-flash"

    brain_ha.record_stall(primary)
    now[0] += brain_ha.STALL_DOWN_S
    brain_ha.record_stall(primary)
    now[0] += brain_ha.STALL_DOWN_S / 2
    brain_ha.record_stall(primary)
    assert not brain_ha.is_down(primary)

    now[0] += brain_ha.STALL_DOWN_S / 2
    brain_ha.record_stall(primary)
    assert not brain_ha.is_down(primary)

    now[0] += 1
    brain_ha.record_stall(primary)
    assert brain_ha.is_down(primary)


def test_primary_model_failure_fails_over_by_code() -> None:
    odd = _Res("failed", "something new from the relay", "true_pi.assistant_error")
    assert should_failover(odd, first=True)
    assert not should_failover(odd)
    # Split out of true_pi.assistant_error by #1595: still the model call's own failure.
    for code in ("model.unauthorized", "prompt_too_long"):
        assert should_failover(_Res("failed", "x", code), first=True)
    # Runner / tool faults are not the model's: another model would not help.
    assert not should_failover(_Res("failed", "write failed", "tool.write_failed"), first=True)


async def test_suspended_key_fails_over_and_marks_down(monkeypatch) -> None:
    from pico_orchestrator.run_types import RunResult

    dead = RunResult(
        status="failed",
        final_text="",
        error='OpenAI API error (403): {"message":"API密钥已被暂停，请联系管理员","type":"permission_error"}',
        code="true_pi.assistant_error",
    )
    ok = RunResult(status="succeeded", final_text="done")
    last, seen, tried = await _drive(
        monkeypatch, [([], dead), ([("tool.call", {"tool": "bash"})], ok)]
    )
    assert last.status == "succeeded"
    assert tried == ["gemini-3.8-flash", "grok-4.6"]
    assert [k for k, _ in seen] == ["tool.call"]
    assert brain_ha.is_down("gemini-3.8-flash")


async def test_stalled_head_moves_on_and_only_head_has_a_deadline(monkeypatch) -> None:
    from types import SimpleNamespace

    from pico_orchestrator.run_types import RunCaps, RunResult
    from pico_orchestrator.true_pi import runtime

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6")
    monkeypatch.setenv("PICO_PI_STALL_SWITCH_S", "25")
    deadlines: list[float] = []
    tried: list[str] = []
    stalled = RunResult(
        status="failed",
        final_text="",
        error="first token stall after 25s",
        code="model.unconfigured",
    )
    ok = RunResult(status="succeeded", final_text="done")
    script = [stalled, ok]

    async def fake_once(*, emit, caps, stall_switch_s=0.0, **_kw):
        tried.append(caps.backend_model)
        deadlines.append(stall_switch_s)
        return script.pop(0)

    async def emit(kind, payload):
        return None

    async def never():
        return False

    monkeypatch.setattr(runtime, "_run_true_pi_once", fake_once)
    last = await runtime.run_true_pi_agent(
        prompt="x",
        principal=SimpleNamespace(school_id="s", membership_id="m"),
        emit=emit,
        is_cancelled=never,
        caps=RunCaps(backend_model="gemini-3.8-flash"),
    )
    assert last.status == "succeeded"
    assert tried == ["gemini-3.8-flash", "grok-4.6"]
    assert deadlines == [25.0, 0.0]
    assert not brain_ha.is_down("gemini-3.8-flash")
    assert brain_candidates("gemini-3.8-flash", long_session=True)[0] == "gemini-3.8-flash"
