"""pico#1379: marking model switch preflights on the marking token, layers school > default > env."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("grading_model", ROOT / "scripts" / "grading-model.py")
gm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gm)

ENV = {"PICO_OCR_MODEL": "gemini-3.8-flash", "DEEPSEEK_MODEL": "deepseek-flash"}


def test_effective_layers_school_over_default_over_env() -> None:
    assert gm.effective({}, "g26", ENV) == {
        "ocr": "gemini-3.8-flash",
        "score": "deepseek-flash",
        "verify": "deepseek-flash",
        "rubric": "gemini-3.8-flash",
    }
    data = {
        "default": {"score": "grok-x", "verify": "gpt-6.2-sol"},
        "schools": {"g26": {"score": "gemini-3.8-flash", "verify": "gemini-3.8-flash"}},
    }
    assert gm.effective(data, "g26", ENV)["score"] == "gemini-3.8-flash"
    assert gm.effective(data, "g26", ENV)["verify"] == "gemini-3.8-flash"
    assert gm.effective(data, "fengxi", ENV)["score"] == "grok-x"
    assert gm.effective(data, "fengxi", ENV)["verify"] == "gpt-6.2-sol"
    assert gm.effective(data, None, ENV)["ocr"] == "gemini-3.8-flash"


def test_rubric_effective_falls_back_to_ocr_env() -> None:
    env = {**ENV, "PICO_RUBRIC_MODEL": "gemini-rubric-env"}
    assert gm.effective({}, "g26", env)["rubric"] == "gemini-rubric-env"
    assert gm.effective({}, None, env)["rubric"] == "gemini-rubric-env"
    data = {"schools": {"g26": {"ocr": "gemini-school-ocr"}}}
    assert gm.effective(data, "g26", env)["rubric"] == "gemini-school-ocr"
    env["PICO_RUBRIC_MODEL"] = ""
    env.pop("PICO_OCR_MODEL")
    assert gm.effective({}, "g26", env)["rubric"] == "deepseek-flash"


def test_write_drops_retired_score2(monkeypatch) -> None:
    """edu-core#5598: marking scores once; a left-over score2 key goes with the next write."""
    monkeypatch.setattr(gm, "API", "custom-api")
    sent = {}
    monkeypatch.setattr(gm.subprocess, "run", lambda *a, **k: sent.update(k))
    gm.write_config({"default": {"score": "gemini-3.8-flash", "score2": "deepseek-flash"},
                     "schools": {"g26": {"score2": "x", "ocr": "y"}}})
    assert gm.json.loads(sent["input"]) == {"default": {"score": "gemini-3.8-flash"}, "schools": {"g26": {"ocr": "y"}}}


def _fake(results: dict[tuple[str, str], bool]):
    def probe(base, key, model, content, want):
        kind = "text" if isinstance(content, str) else "image"
        return {"ok": results[(model, kind)], "s": 0, "err": "", "reply": ""}

    return probe


def test_score_model_must_answer_text_and_read_images(monkeypatch) -> None:
    monkeypatch.setattr(gm.bs, "relay_probe", _fake({("m", "text"): True, ("m", "image"): False}))
    assert gm.preflight("b", "k", {"score": "m"}, frozenset()) is False
    monkeypatch.setattr(gm.bs, "relay_probe", _fake({("m", "text"): True, ("m", "image"): True}))
    assert gm.preflight("b", "k", {"score": "m"}, frozenset()) is True


def test_rubric_model_must_answer_text_and_read_images(monkeypatch) -> None:
    monkeypatch.setattr(
        gm.bs, "relay_probe", _fake({("m", "text"): True, ("m", "image"): False})
    )
    assert gm.preflight("b", "k", {"rubric": "m"}, frozenset()) is False
    monkeypatch.setattr(
        gm.bs, "relay_probe", _fake({("m", "text"): True, ("m", "image"): True})
    )
    assert gm.preflight("b", "k", {"rubric": "m"}, frozenset()) is True


def test_ocr_model_needs_images_only_and_long_session_models_are_refused(monkeypatch) -> None:
    monkeypatch.setattr(gm.bs, "relay_probe", _fake({("o", "image"): True}))
    assert gm.preflight("b", "k", {"ocr": "o"}, frozenset()) is True
    assert gm.preflight("b", "k", {"ocr": "gpt-5.6-sol"}, frozenset({"gpt-5.6-sol"})) is False


def test_verify_responses_model_preflights_via_responses_probe(monkeypatch) -> None:
    seen = []

    def fake_responses(base, key, model, content, want):
        seen.append((model, isinstance(content, list), want))
        return {"ok": True, "s": 0.2, "err": "", "reply": '{"text":"42"}'}

    monkeypatch.setattr(gm, "responses_probe", fake_responses)
    assert gm.preflight("b", "k", {"verify": "gpt-6.2-sol"}, frozenset()) is True
    assert seen == [("gpt-6.2-sol", True, gm.bs.IMAGE_WANT)]


def test_responses_probe_rejects_failed_stream_after_partial_text(monkeypatch) -> None:
    lines = [
        b'data: {"type":"response.output_text.delta","delta":"42"}\n',
        b'data: {"type":"response.failed","response":{"error":{"message":"upstream cut"}}}\n',
    ]

    class _FakeResp:
        def __enter__(self):
            return iter(lines)

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gm.urllib.request, "urlopen", lambda *a, **k: _FakeResp())
    out = gm.responses_probe("http://127.0.0.1:3000/v1", "k", "gpt-6.2-sol", "hi", "42")
    assert out["ok"] is False
    assert "response.failed" in out["err"]


def test_apply_update_rereads_under_lock_without_clobbering(monkeypatch, tmp_path) -> None:
    state = {"default": {"ocr": "gpt-6.1-terra", "score": "gpt-6.1-terra"}}
    monkeypatch.setattr(gm, "LOCK", tmp_path / "grading.lock")
    monkeypatch.setattr(gm, "read_config", lambda: json.loads(json.dumps(state)))

    def fake_write(data):
        state.clear()
        state.update(json.loads(json.dumps(data)))

    monkeypatch.setattr(gm, "write_config", fake_write)
    gm.apply_update(cmd="set", school="", changes={"verify": "gpt-6.2-sol"}, env=ENV)
    gm.apply_update(cmd="set", school="", changes={"score": "gemini-3.8-flash"}, env=ENV)
    assert state["default"]["verify"] == "gpt-6.2-sol"
    assert state["default"]["score"] == "gemini-3.8-flash"


@pytest.mark.parametrize("names", ["pico-pico-api-26\n", "pico-pico-api-26\npico-pico-api-27\n"])
@pytest.mark.parametrize("exists", [False, True])
def test_config_discovers_api_and_distinguishes_missing_file(monkeypatch, tmp_path, names, exists):
    monkeypatch.setattr(gm, "API", "")
    config = tmp_path / "grading-models.json"
    data = {"default": {"score": "m"}}
    if exists:
        config.write_text(json.dumps(data))
    monkeypatch.setattr(gm, "CONFIG", str(config))
    calls = []
    run = subprocess.run

    def docker(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["check"] is True
        if cmd[:2] == ["docker", "ps"]:
            assert cmd == [
                "docker", "ps", "--filter", "label=com.docker.compose.project=pico",
                "--filter", "label=com.docker.compose.service=pico-api",
                "--filter", "status=running", "--format", "{{.Names}}",
            ]
            return subprocess.CompletedProcess(cmd, 0, names)
        container = cmd[3] if cmd[2] == "-i" else cmd[2]
        assert container == "pico-pico-api-26"
        return run(cmd[4:] if cmd[2] == "-i" else cmd[3:], **kwargs)

    monkeypatch.setattr(gm.subprocess, "run", docker)
    assert gm.read_config() == (data if exists else {})
    gm.write_config(data)
    assert json.loads(config.read_text()) == data
    assert len(calls) == 4


@pytest.mark.parametrize("failure", ["empty", "ps", "exec"])
def test_read_config_propagates_docker_failure(monkeypatch, failure):
    monkeypatch.setattr(gm, "API", "")

    def docker(cmd, **kwargs):
        if cmd[:2] == ["docker", "ps"] and failure != "ps":
            return subprocess.CompletedProcess(cmd, 0, "api-26\n" if failure == "exec" else "")
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 1, "")

    monkeypatch.setattr(gm.subprocess, "run", docker)
    with pytest.raises(RuntimeError if failure == "empty" else subprocess.CalledProcessError):
        gm.read_config()


def test_grading_env_override_skips_discovery(monkeypatch):
    monkeypatch.setenv("PICO_GRADING_API_CONTAINER", "custom-api")
    spec = importlib.util.spec_from_file_location(
        "grading_override", ROOT / "scripts/grading-model.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def docker(cmd, **kwargs):
        assert cmd[:2] == ["docker", "exec"]
        assert (cmd[3] if cmd[2] == "-i" else cmd[2]) == "custom-api"
        return subprocess.CompletedProcess(cmd, 0, "{}")

    monkeypatch.setattr(mod.subprocess, "run", docker)
    assert mod.read_config() == {}
    mod.write_config({})
