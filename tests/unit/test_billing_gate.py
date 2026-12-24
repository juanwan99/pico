"""#1042 T-BILLING-GATE: JWT feature switches + today's allowance gate.

Pico reads what edu signed into the token; stores no balance (USAGE-LEDGER §1).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import REGISTERED_SCOPES, decode_token, enforce_feature, issue_test_token
from app.channel_rates import load_rate_card
from app.usage_ledger import enforce_allowance, record_usage_event, used_tokens_today
from pico_orchestrator.features import (
    FEATURE_SCOPES,
    allowance_tokens,
    feature_enabled,
    feature_for_tool,
)
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.meili_kb import _rerank_usage, rerank_documents_with_usage
from pico_orchestrator.tools_builtin import build_default_gateway


@dataclass
class P:
    school_id: str = "school-a"
    membership_id: str = "m1"
    scopes: list[str] = field(default_factory=lambda: ["ai:run", "ai:read"])
    raw: dict[str, Any] = field(default_factory=dict)


def test_feature_scopes_registered_and_default_all_on() -> None:
    assert FEATURE_SCOPES <= REGISTERED_SCOPES
    p = P()
    for name in ("kb", "rerank", "image", "deep", "office"):
        assert feature_enabled(p, name) is True


def test_feature_allowlist_when_any_feat_scope_present() -> None:
    p = P(scopes=["ai:run", "feat:image"])
    assert feature_enabled(p, "image") is True
    assert feature_enabled(p, "kb") is False
    assert feature_enabled(p, "deep") is False
    assert feature_for_tool("kb_search") == "kb"
    assert feature_for_tool("generate_diagram") == "image"
    assert feature_for_tool("generate_image") is None
    assert feature_for_tool("sandbox_office_lib") == "office"
    assert feature_for_tool("web_search") is None
    with pytest.raises(HTTPException) as ei:
        enforce_feature(p, "kb")
    assert ei.value.status_code == 403
    assert ei.value.detail["code"] == "feature.off"
    assert "设置" in ei.value.detail["message"]


@pytest.mark.asyncio
async def test_gateway_refuses_switched_off_tool_but_allows_others() -> None:
    gw = build_default_gateway()
    p = P(scopes=["ai:run", "feat:image"])
    with pytest.raises(ToolError) as ei:
        await gw.invoke(p, "kb_search", {"query": "校历"})
    assert ei.value.code == "feature.off"
    # unrelated tools are untouched
    out = await gw.invoke(p, "pico_echo", {"text": "hi"})
    assert out


def test_allowance_claim_parsing() -> None:
    assert allowance_tokens(P()) is None
    assert allowance_tokens(P(raw={"allowance_tokens_today": 12345})) == 12345
    assert allowance_tokens(P(raw={"allowance_tokens_today": 3})) == 3
    assert allowance_tokens(P(raw={"allowance_tokens_today": 0})) == 0
    assert allowance_tokens(P(raw={"allowance_tokens_today": "-5"})) == 0
    assert allowance_tokens(P(raw={"allowance_tokens_today": "abc"})) == 0
    assert allowance_tokens(P(raw={"allowance_tokens_today": None})) == 0


def test_edu_token_carries_feat_scopes_and_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.settings import get_settings

    monkeypatch.setenv("PICO_ACCEPT_TEST_ISSUER", "true")
    monkeypatch.setenv("PICO_ALLOW_TEST_ISSUER_BREAK_GLASS", "true")
    monkeypatch.setenv("PICO_JWT_SECRET", "x" * 40)
    get_settings.cache_clear()
    try:
        import jwt

        s = get_settings()
        token = issue_test_token(
            school_id="school-a", membership_id="m1", scopes=["ai:run", "feat:kb"], settings=s
        )
        claims = jwt.decode(token, s.pico_jwt_secret, algorithms=["HS256"], audience=s.pico_jwt_aud)
        claims["allowance_tokens_today"] = 500
        token2 = jwt.encode(claims, s.pico_jwt_secret, algorithm="HS256")
        principal = decode_token(token2, s)
        assert feature_enabled(principal, "kb") is True
        assert feature_enabled(principal, "image") is False
        assert allowance_tokens(principal) == 500
    finally:
        get_settings.cache_clear()


@pytest.fixture()
async def usage_db(tmp_path, monkeypatch):
    from app import db as dbmod
    from app.db import init_db
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'gate.db'}")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    try:
        yield dbmod
    finally:
        assert dbmod._engine is not None
        await dbmod._engine.dispose()
        dbmod._engine = None
        dbmod._Session = None
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_allowance_gate_counts_only_this_member_and_not_school_rows(usage_db) -> None:
    from app.db import session_factory

    await record_usage_event(
        school_id="school-a", membership_id="m1", kind="llm", model="gpt-5.6-sol",
        prompt_tokens=100_000, completion_tokens=10_000, total_tokens=110_000,
        idempotency_key="llm:gate-1",
    )
    # school-billed row must not count against the personal allowance
    await record_usage_event(
        school_id="school-a", membership_id="m1", kind="llm", model="gpt-5.6-sol",
        prompt_tokens=100_000, completion_tokens=10_000, total_tokens=110_000,
        idempotency_key="llm:gate-2", bill_to="school",
    )
    # another member
    await record_usage_event(
        school_id="school-a", membership_id="m2", kind="llm", model="gpt-5.6-sol",
        prompt_tokens=100_000, completion_tokens=10_000, total_tokens=110_000,
        idempotency_key="llm:gate-3",
    )
    await record_usage_event(school_id="school-a", membership_id="m1", kind="llm",
                             bill_to="personal", total_tokens=500)
    await record_usage_event(school_id="school-a", membership_id="m1", kind="llm")
    async with session_factory()() as session:
        assert await used_tokens_today(session, P()) == 110_000
        for scopes in (["ai:school-run"], ["ai:school-run", "ai:exam-grading"], ["ai:run"]):
            assert await enforce_allowance(session, P(scopes=scopes)) is None
        await enforce_allowance(session, P(raw={"allowance_tokens_today": 110_001}))
        for limit in (0, 110_000):
            with pytest.raises(HTTPException) as exc:
                await enforce_allowance(session, P(raw={"allowance_tokens_today": limit}))
            assert exc.value.detail["code"] == "tokens.exhausted"


async def test_token_beijing_midnight(usage_db, monkeypatch):
    from datetime import UTC

    from app import usage_ledger
    from app.db import session_factory

    await record_usage_event(school_id="school-a", membership_id="m1", kind="llm", total_tokens=1)
    bounds = usage_ledger.shanghai_day_bounds_utc
    async with session_factory()() as session:
        end = bounds()[1].replace(tzinfo=UTC)
        assert end.hour == 16 and end.minute == 0
        assert await used_tokens_today(session, P()) == 1
        monkeypatch.setattr(usage_ledger, "shanghai_day_bounds_utc", lambda: bounds(end))
        assert await used_tokens_today(session, P()) == 0
        await enforce_allowance(session, P(raw={"allowance_tokens_today": 1}))


def test_rate_card_prices_rerank_and_ingest_per_file() -> None:
    card = load_rate_card(force=True)
    rerank = card.find(kind="search", model="rerank-pro")
    assert rerank is not None and rerank.priced()
    ingest = card.find(kind="api", model="kb-ingest-file")
    assert ingest is not None and ingest.per_call_yuan > 0
    # plain kb search has no priced row: free by construction
    assert card.find(kind="search", model="kb_search") is None


def test_rerank_usage_parsed_from_new_api_body(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _rerank_usage({"usage": {"prompt_tokens": 461, "completion_tokens": 5, "total_tokens": 461}}) == {
        "model": "rerank-pro", "prompt_tokens": 461, "completion_tokens": 5, "total_tokens": 461,
    }
    assert _rerank_usage({"usage": {}}) is None
    assert _rerank_usage({}) is None
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-pico-gateway")

    class _Http:
        def request(self, method, url, *, json=None, headers=None, timeout=8.0):
            return 200, {
                "results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}],
                "usage": {"prompt_tokens": 42, "total_tokens": 42},
            }

    monkeypatch.setattr("pico_orchestrator.meili_kb.HttpxClient", lambda: _Http())
    order, usage = rerank_documents_with_usage("q", ["甲", "乙"])
    assert order == [1, 0]
    assert usage["prompt_tokens"] == 42 and usage["model"] == "rerank-pro"
