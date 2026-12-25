from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app.auth import SCHOOL_RUN_SCOPE, decode_token, issue_test_token
from app.settings import Settings


def test_issue_and_decode_claims_shape() -> None:
    s = Settings(
        pico_jwt_secret="test-secret-at-least-32-bytes-long!!",
        pico_jwt_iss="pico-test-issuer",
        pico_jwt_aud="pico-api",
        pico_jwt_ttl_seconds=600,
    )
    token = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run"],
        settings=s,
    )
    p = decode_token(token, s)
    assert p.school_id == "school-a"
    assert p.membership_id == "m-1"
    assert p.scopes == ["ai:run"]
    assert p.iss == "pico-test-issuer"
    assert p.aud == "pico-api"
    assert p.exp > 0
    assert p.bill_to == "member"


def test_school_run_scope_tags_bill_to_school() -> None:
    s = Settings(
        pico_jwt_secret="test-secret-at-least-32-bytes-long!!",
        pico_jwt_iss="pico-test-issuer",
        pico_jwt_aud="pico-api",
        pico_jwt_ttl_seconds=600,
    )
    token = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run", SCHOOL_RUN_SCOPE],
        settings=s,
    )
    p = decode_token(token, s)
    assert SCHOOL_RUN_SCOPE in p.scopes
    assert p.bill_to == "school"


def test_payer_for_accepts_simple_namespace() -> None:
    from types import SimpleNamespace

    from app.auth import payer_for

    fake = SimpleNamespace(school_id="s", membership_id="m", scopes=["ai:run"])
    assert payer_for(fake) == "member"
    school = SimpleNamespace(scopes=["ai:run", "ai:school-run"])
    assert payer_for(school) == "school"


def test_issue_and_decode_optional_field_id() -> None:
    import pytest
    from app.auth import EXAM_GRADING_SCOPE
    from fastapi import HTTPException

    s = Settings(
        pico_jwt_secret="test-secret-at-least-32-bytes-long!!",
        pico_jwt_iss="pico-test-issuer",
        pico_jwt_aud="pico-api",
        pico_jwt_ttl_seconds=600,
    )
    fid = "550e8400-e29b-41d4-a716-446655440000"
    school_tok = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run", SCHOOL_RUN_SCOPE],
        settings=s,
        field_id=fid,
    )
    p_school = decode_token(school_tok, s)
    assert p_school.bill_to == "school"
    assert p_school.raw["field_id"] == fid

    grading_tok = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run", SCHOOL_RUN_SCOPE, EXAM_GRADING_SCOPE],
        settings=s,
        entry="exam.score",
        field_id=fid,
    )
    p_grading = decode_token(grading_tok, s)
    assert p_grading.bill_to == "school"
    assert p_grading.raw["field_id"] == fid

    member_tok = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run"],
        settings=s,
        field_id=fid,
    )
    with pytest.raises(HTTPException) as exc:
        decode_token(member_tok, s)
    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "auth.invalid"

    bad_tok = issue_test_token(
        school_id="school-a",
        membership_id="m-1",
        scopes=["ai:run", SCHOOL_RUN_SCOPE],
        settings=s,
        field_id=fid.upper(),
    )
    with pytest.raises(HTTPException) as exc2:
        decode_token(bad_tok, s)
    assert exc2.value.status_code == 401
    assert exc2.value.detail["code"] == "auth.invalid"

    # Reset context so test process stays clean.
    decode_token(
        issue_test_token(
            school_id="school-a", membership_id="m-1", scopes=["ai:run"], settings=s
        ),
        s,
    )
