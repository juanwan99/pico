"""#1952: a default workbench turn of a school member carries the sidebar's school queries."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import STEWARD_PUBLIC_MEMBERSHIP_ID
from pico_orchestrator.capability_loading import CORE_VISIBLE_TOOLS
from pico_orchestrator.edu_agent_tools import EDU_AGENT_TOOLS
from pico_orchestrator.edu_sidebar import EDU_SIDEBAR_DEFAULT_TOOLS
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.save_to_field import SAVE_TO_FIELD
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import run_true_pi_agent


class Principal:
    def __init__(self, school_id: str = "school-a", membership_id: str = "member-a") -> None:
        self.school_id = school_id
        self.membership_id = membership_id
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


async def _visible(principal: Principal, **caps: Any) -> list[str]:
    """What the run's receipt says the model could call."""
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    await run_true_pi_agent(
        prompt="我今天还有哪几节课",
        principal=principal,
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=20, **caps),
        transport=FakeTransport(
            scripted=[
                {"type": "agent_start"},
                {"type": "message_end", "message": {"role": "assistant", "content": "好。"}},
                {"type": "agent_end", "willRetry": False},
            ],
            assistant_text="好。",
        ),
    )
    return next(p for k, p in events if k == "run.model")["visible_tools"]


@pytest.mark.asyncio
async def test_default_workbench_turn_has_school_queries() -> None:
    assert await _visible(Principal()) == [*CORE_VISIBLE_TOOLS, *EDU_AGENT_TOOLS, SAVE_TO_FIELD]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "who",
    # The last one is the public patrol: auth fills its ledger slot, so it is not empty.
    [Principal(membership_id=""), Principal(school_id=""), Principal(membership_id=STEWARD_PUBLIC_MEMBERSHIP_ID)],
)
async def test_no_school_member_no_school_queries(who: Principal) -> None:
    assert await _visible(who) == list(CORE_VISIBLE_TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [[], ["workspace_read_file"]])
async def test_skill_or_caller_list_stays_as_given(own: list[str]) -> None:
    assert await _visible(Principal(), allowed_tools=own) == own


@pytest.mark.asyncio
async def test_sidebar_list_unchanged() -> None:
    shown = await _visible(Principal(), edu_sidebar=True)
    assert [n for n in shown if n != "enter_workspace"] == list(EDU_SIDEBAR_DEFAULT_TOOLS)
