"""Phase 2: contract files frozen + JSON Schemas loadable."""

from __future__ import annotations

import json
from itertools import combinations, product
from pathlib import Path

import pytest
from app.auth import _principal_from_claims
from fastapi import HTTPException
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "packages" / "contracts" / "schemas"
DOCS = ROOT / "docs" / "contracts"


def test_frozen_docs_exist_and_marked():
    for name in (
        "delegated-auth.md",
        "tools.md",
        "ai-facts.md",
        "change-handoff.md",
        "usage-export.md",
    ):
        text = (DOCS / name).read_text(encoding="utf-8")
        assert "STATUS: FROZEN" in text, name
        if name == "tools.md":
            # #507: allowlisted web_search / web_fetch (no blanket Web ban)
            assert "VERSION: 1.1" in text, name
        else:
            assert "VERSION: 1.0" in text, name


def test_json_schemas_parse():
    files = list(SCHEMAS.glob("*.json"))
    assert len(files) >= 4
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data.get("$schema")
        assert data.get("title")


def test_claims_schema_requires_tenant_fields():
    schema = json.loads((SCHEMAS / "delegated-claims.schema.json").read_text())
    req = set(schema["required"])
    assert req == {"iss", "aud", "exp", "iat", "school_id", "scopes", "entry", "bill"}
    assert schema["properties"]["aud"].get("const") == "pico-api"


def _claims(*extra_scopes: str, **over) -> dict:
    """Member ticket plus extra scopes; a claim passed as None is left out."""
    base = {
        "iss": "https://edu.example/iss/pico",
        "aud": "pico-api",
        "iat": 1_700_000_000,
        "exp": 1_700_000_900,
        "school_id": "school-a",
        "membership_id": "member-1",
        "scopes": ["ai:run", *extra_scopes],
        "entry": "sidebar.chat",
        "bill": "member",
    }
    return {k: v for k, v in {**base, **over}.items() if v is not None}


def _schema_accepts(claims: dict) -> bool:
    schema = json.loads((SCHEMAS / "delegated-claims.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema).is_valid(claims)


def _auth_accepts(claims: dict) -> bool:
    try:
        _principal_from_claims(claims)
    except HTTPException as e:
        assert e.status_code == 401
        return False
    return True


RUN, PATROL, GRADING = "ai:school-run", "ai:steward-public", "ai:exam-grading"


@pytest.mark.parametrize(
    ("claims", "ok"),
    [
        pytest.param(_claims(), True, id="member"),
        pytest.param(_claims(RUN, bill="school"), True, id="school"),
        pytest.param(_claims(RUN, PATROL, bill="school", membership_id=None), True, id="patrol"),
        pytest.param(_claims(RUN, GRADING, bill="grading", entry="exam.score"), True, id="grading"),
        pytest.param(_claims(entry=None), False, id="no-entry"),
        pytest.param(_claims(entry="phone.chat"), False, id="entry-unknown-place"),
        pytest.param(_claims(entry="sidebar.Chat"), False, id="entry-uppercase"),
        pytest.param(_claims(entry="sidebar." + "a" * 41), False, id="entry-too-long"),
        pytest.param(_claims(bill=None), False, id="no-bill"),
        pytest.param(_claims(bill="free"), False, id="unknown-bill"),
        pytest.param(_claims(RUN, PATROL, bill="school"), False, id="patrol-with-membership"),
        pytest.param(_claims(PATROL, membership_id=None), False, id="patrol-bills-member"),
        pytest.param(_claims(membership_id=None), False, id="member-without-membership"),
        pytest.param(_claims(bill="school"), False, id="school-without-school-run"),
        pytest.param(_claims(RUN), False, id="school-run-bills-member"),
        pytest.param(_claims(RUN, bill="grading"), False, id="grading-without-scope"),
        pytest.param(_claims(RUN, GRADING, bill="school"), False, id="grading-scope-bills-school"),
        pytest.param(_claims(scopes=[]), False, id="empty-scopes"),
        pytest.param(_claims(""), False, id="blank-scope"),
    ],
)
def test_claims_schema_and_auth_agree_on_named_tickets(claims, ok):
    assert (_schema_accepts(claims), _auth_accepts(claims)) == (ok, ok)


def test_claims_schema_matches_auth_for_every_scope_bill_membership_mix():
    subsets = [c for n in range(4) for c in combinations((RUN, PATROL, GRADING), n)]
    accepted = 0
    for extra, bill, member in product(
        subsets, ("member", "school", "grading", None), ("member-1", None)
    ):
        claims = _claims(*extra, bill=bill, membership_id=member)
        assert _schema_accepts(claims) == _auth_accepts(claims), claims
        accepted += _auth_accepts(claims)
    assert accepted == 5  # member, school, grading, patrol on school / grading


def test_change_handoff_schema_matches_frozen_envelope():
    schema = json.loads((SCHEMAS / "change-handoff.schema.json").read_text())
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "pico_change_id",
        "school_id",
        "membership_id",
        "title",
        "summary",
        "payload",
        "confirmed_at",
        "confirmed_by",
    }


def test_tool_name_pattern_forbids_dots():
    schema = json.loads((SCHEMAS / "tool-invoke.schema.json").read_text())
    pattern = schema["properties"]["name"]["pattern"]
    import re

    assert re.match(pattern, "fake_edu_list_classes")
    assert not re.match(pattern, "fake_edu.list_classes")
