from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.main import app
from app.settings import Settings, get_settings


def test_health() -> None:
    from app.rate_limit import get_chat_admission

    get_chat_admission().reset()
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["edu_mode"] in {"fake", "live"}
    assert body["rate_limit"] == {
        "chat_rpm": 30,
        "chat_max_concurrent": 4,
        "chat_school_max_concurrent": 48,
        "ocr_rpm": 300,
        "ocr_max_concurrent": 16,
        "key_scope": "membership_or_ip",
        "inflight_total": 0,
        "school_count": 0,
        "inflight_max": 0,
        "ip_inflight": 0,
    }
    assert body["default_runtime"] == "pi-agent"
    assert body["pi_agent_runtime_enabled"] is True
    assert body["pi_agent_scope"] == "all"
    assert body["kimi_agent_runtime_enabled"] is False
    assert body["kimi_agent_scope"] == "off"
    # F (#295): raw emergency env no longer exposed; loop permanently unavailable.
    assert body["legacy_loop_unavailable"] is True
    assert "legacy_agent_loop_emergency" not in body
    assert "legacy_agent_loop_emergency_effect" not in body
    assert body["kimi_agent_canary_configured"] is False
    assert body["kimi_agent_canary_membership_count"] == 0
    assert "kimi_agent_canary_batch" not in body
    assert body["inflight_runs"] == 0
    assert not any("secret" in key or "token" in key for key in body)


def test_health_lists_down_models_with_reason_and_time_left(monkeypatch, caplog) -> None:
    from types import SimpleNamespace

    from pico_orchestrator import brain_ha

    now = 100.0
    monkeypatch.setattr(brain_ha, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setenv(brain_ha.DOWN_ENV, "300")
    brain_ha.mark_down("gpt-5.6-terra")
    for _ in range(3):
        brain_ha.record_stall("gpt-5.6-sol")

    now += 20
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["upstream"]["down_models"] == {
        "gpt-5.6-terra": {"remaining_seconds": 280, "reason": "dead"},
        "gpt-5.6-sol": {"remaining_seconds": 100, "reason": "stall"},
    }
    notices = [
        (record.levelname, record.getMessage())
        for record in caplog.records if record.name == brain_ha.__name__
    ]
    assert notices == [
        ("WARNING", "brain mark_down model=gpt-5.6-terra reason=dead seconds=300"),
        ("WARNING", "brain mark_down model=gpt-5.6-sol reason=stall seconds=120"),
    ]

    now += 100
    assert client.get("/health").json()["upstream"]["down_models"] == {
        "gpt-5.6-terra": {"remaining_seconds": 180, "reason": "dead"},
    }
    now += 180
    assert client.get("/health").json()["upstream"]["down_models"] == {}


def test_health_counts_inflight_runs_without_ids() -> None:
    """Deploy gate reads a count only; no run/tenant ids leak through /health."""
    import asyncio

    from app import run_service

    async def _hold() -> None:
        await asyncio.sleep(3600)

    loop = asyncio.new_event_loop()
    task = loop.create_task(_hold())
    run_service._track_inflight(task)
    try:
        body = TestClient(app).get("/health").json()
        assert body["inflight_runs"] == 1
    finally:
        task.cancel()
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        loop.close()
    assert run_service.inflight_run_count() == 0


def test_health_exposes_only_non_sensitive_canary_state() -> None:
    school_id = "private-school-id"
    membership_id = "private-member-id"
    joint = f"{school_id}:{membership_id}"
    settings = Settings(
        _env_file=None,
        pico_kimi_agent_runtime=True,
        pico_kimi_agent_canary_membership_ids=joint,
        pico_kimi_agent_canary_batch="BATCH-test",
    )
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        response = TestClient(app).get("/health")
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert response.status_code == 200
    body = response.json()
    assert body["kimi_agent_runtime_enabled"] is True
    assert body["kimi_agent_scope"] == "canary"
    assert body["legacy_loop_unavailable"] is True
    assert "legacy_agent_loop_emergency" not in body
    assert body["kimi_agent_canary_configured"] is True
    assert body["kimi_agent_canary_membership_count"] == 1
    assert body["kimi_agent_canary_batch"] == "BATCH-test"
    assert membership_id not in response.text
    assert school_id not in response.text
    assert joint not in response.text


def test_health_ignores_bare_membership_canary_entries() -> None:
    """Membership-only config must not count (joint key required)."""
    settings = Settings(
        _env_file=None,
        pico_kimi_agent_runtime=True,
        pico_kimi_agent_canary_membership_ids="bare-member-only,school-a:m1",
    )
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        response = TestClient(app).get("/health")
    finally:
        app.dependency_overrides.pop(get_settings, None)

    body = response.json()
    assert body["kimi_agent_canary_membership_count"] == 1
    assert body["kimi_agent_scope"] == "canary"
    assert body["kimi_agent_canary_configured"] is True
    assert "bare-member-only" not in response.text
    assert "school-a" not in response.text
    assert "m1" not in response.text




def test_health_bare_only_canary_is_not_scope_all() -> None:
    """Non-empty invalid canary raw must not report scope=all (REVISE bare footgun)."""
    settings = Settings(
        _env_file=None,
        pico_kimi_agent_runtime=True,
        pico_kimi_agent_canary_membership_ids="bare-member-only",
    )
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        response = TestClient(app).get("/health")
    finally:
        app.dependency_overrides.pop(get_settings, None)

    body = response.json()
    assert body["kimi_agent_runtime_enabled"] is True
    assert body["kimi_agent_scope"] == "canary"
    assert body["kimi_agent_canary_membership_count"] == 0
    assert body["kimi_agent_canary_configured"] is False


def test_dev_token_and_me() -> None:
    client = TestClient(app)
    r = client.post(
        "/v1/dev/token",
        json={"school_id": "school-a", "membership_id": "m1"},
    )
    assert r.status_code == 200
    token = r.json()["access_token"]
    me = client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["school_id"] == "school-a"


def test_agent_safety_endpoint() -> None:
    client = TestClient(app)
    r = client.get("/v1/meta/agent-safety")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["proof"]["dangerous_off"] is True


def test_agent_safety_checks_kimi_runtime_yaml() -> None:
    client = TestClient(app)
    r = client.get("/v1/meta/agent-safety")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    checked = " ".join(body.get("agent_files_checked") or [])
    assert "pico-kimi-runtime.yaml" in checked
    assert body["proof"]["dangerous_off"] is True
    assert "pico-kimi-runtime.yaml" in body["proof"]["agent_file"]


def test_release_proof_overrides_git_sha_when_base_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_sha = "a" * 40
    doc_sha = "b" * 40
    proof = tmp_path / "proof.json"
    proof.write_text(
        json.dumps({"base_sha": base_sha, "release_sha": doc_sha}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PICO_GIT_SHA", base_sha)
    monkeypatch.setenv("PICO_RELEASE_PROOF_PATH", str(proof))

    client = TestClient(app)
    for path in ("/health", "/v1/meta/tip", "/v1/meta/version"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        body = r.json()
        assert body["git_sha"] == doc_sha, path
        assert body["revision"] == doc_sha, path


@pytest.mark.parametrize(
    ("env_sha", "proof_kind"),
    [
        ("a" * 40, "missing"),
        ("a" * 40, "is_dir"),
        ("a" * 40, "empty"),
        ("a" * 40, "corrupt_json"),
        ("a" * 40, "json_list"),
        ("a" * 40, "missing_fields"),
        ("a" * 40, "base_mismatch"),
        ("a" * 40, "short_release_sha"),
        ("a" * 40, "upper_release_sha"),
        ("a" * 40, "oversized"),
        ("unknown", "valid_for_a"),
        ("a" * 7, "valid_for_short"),
    ],
)
def test_release_proof_fails_closed_on_invalid_or_mismatched_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_sha: str, proof_kind: str,
) -> None:
    proof = tmp_path / "proof.json"
    if proof_kind == "is_dir":
        proof.mkdir()
    elif proof_kind == "empty":
        proof.write_text("", encoding="utf-8")
    elif proof_kind == "corrupt_json":
        proof.write_text("{not-json", encoding="utf-8")
    elif proof_kind == "json_list":
        proof.write_text("[]", encoding="utf-8")
    elif proof_kind == "missing_fields":
        proof.write_text(json.dumps({"base_sha": env_sha}), encoding="utf-8")
    elif proof_kind == "base_mismatch":
        proof.write_text(
            json.dumps({"base_sha": "c" * 40, "release_sha": "b" * 40}), encoding="utf-8"
        )
    elif proof_kind == "short_release_sha":
        proof.write_text(
            json.dumps({"base_sha": env_sha, "release_sha": "b" * 12}), encoding="utf-8"
        )
    elif proof_kind == "upper_release_sha":
        proof.write_text(
            json.dumps({"base_sha": env_sha, "release_sha": "B" * 40}), encoding="utf-8"
        )
    elif proof_kind == "oversized":
        proof.write_text(
            json.dumps({"base_sha": env_sha, "release_sha": "b" * 40, "pad": "x" * 5000}),
            encoding="utf-8",
        )
    elif proof_kind == "valid_for_a":
        proof.write_text(
            json.dumps({"base_sha": "a" * 40, "release_sha": "b" * 40}), encoding="utf-8"
        )
    elif proof_kind == "valid_for_short":
        proof.write_text(
            json.dumps({"base_sha": env_sha, "release_sha": "b" * 40}), encoding="utf-8"
        )

    monkeypatch.setenv("PICO_GIT_SHA", env_sha)
    monkeypatch.setenv("PICO_RELEASE_PROOF_PATH", str(proof))

    client = TestClient(app)
    for path in ("/health", "/v1/meta/tip", "/v1/meta/version"):
        r = client.get(path)
        assert r.status_code == 200, (path, proof_kind, r.text)
        body = r.json()
        assert body["git_sha"] == env_sha, (path, proof_kind)
        assert body["revision"] == env_sha, (path, proof_kind)


def test_compose_mounts_release_proof_dir_readonly() -> None:
    text = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    assert "PICO_RELEASE_PROOF_PATH: /run/pico-release/proof.json" in text
    assert "${PICO_RELEASE_PROOF_DIR_HOST:-./data/pico-release}:/run/pico-release:ro" in text

