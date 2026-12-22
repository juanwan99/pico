"""Shared multi-step run types.

Used by Pi Agent runtime (default), legacy Kimi path, and API wiring.
The self-built ``run_agent_loop`` was removed in KA-4 HARD (#288); do not revive it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pico_orchestrator.provider import ProviderConfig, resolve_provider

EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class RunCaps:
    # Defaults match delivery tier (pico-agent). Short-chat callers pass short caps.
    # See pico_orchestrator.run_caps and PICO_RUN_* / PICO_RUN_SHORT_* env keys.
    max_seconds: int = 14_400
    max_tokens: int = 32_000
    # Model context window (history+system+tools). Not the output cap.
    max_context: int = 256_000
    max_retries: int = 2
    max_steps: int = 60
    allowed_tools: list[str] | None = None
    skill_instruction: str = ""
    # Edu sidebar (and similar clients) may replace the default Pico workbench
    # system so the model reads the page short-profile instead of the file cabinet.
    system_prompt: str = ""
    # Thin day-use appendix (name + recent ledger titles). Not a memory OS.
    day_use: str = ""
    # Delivery landing gate (T-AGENT-LANDING-RELIABLE): when >0, Pi will not
    # report runtime success until at least this many write/generate tool
    # successes land — or it fails closed after one landing retry.
    # 0 = short chat / no file required.
    min_artifacts: int = 0
    # Dual-mode (Pico 快速 / Pico 深度): deep lane runs thinking-on and arms the
    # no-progress circuit breaker; fast lane keeps thinking off and no breaker.
    thinking_on: bool = False
    # Explicit request choice; None keeps the lane's existing wire level.
    # False must remain distinct from the default fast/sidebar thinking_on=False.
    thinking_override: bool | None = None
    # The level the request named (edu-core#11560): Gemini gets it as is, on every lane.
    thinking_level: str = ""
    # Teacher-toggled plan-mode for this turn only. Never default --plan.
    plan_on: bool = False
    # Lane labels for receipts. ui_model is pico-fast/pico-deep; backend_model
    # is the DeepSeek id actually spawned (flash vs reasoner).
    ui_model: str = ""
    backend_model: str = ""
    # Deep-lane breaker wall threshold (true_pi): bail out with pi.no_progress
    # when the thinking-on lane has no successful tool execution for this many
    # seconds. Injectable for unit tests; production default 180s.
    no_progress_seconds: int = 180
    # Chat-turn images (Pi RPC / hosted vision). Empty = text-only path.
    images: list[dict[str, Any]] | None = None
    # edu sidebar: the left page's self-reported affordances (edu-core#604).
    # Non-empty → propose_page_mutation is visible for this run. Never invented.
    page_affordances: list[dict[str, Any]] | None = None
    page_title: str = ""
    # edu sidebar Pi turn: no workspace box, so Pi's own bash / read / write /
    # edit stay off; only the school hands it was given (edu-core#5324).
    edu_sidebar: bool = False
    # edu lesson-prep rail (edu-core#5685): a sidebar turn that does get the box,
    # with no Pico hands. Keeps thinking; the workbench hint does not apply.
    sidebar_box: bool = False
    # Per-run spend cap in millipoints (#1104 IN3). 0 = off. Priced by
    # ``millipoints_for_usage(usage, model)`` which pico-api supplies from its
    # rate card; the orchestrator never carries prices itself. Hitting the cap
    # is a teacher-facing pause like the wall clock, not an error.
    max_millipoints: int = 0
    millipoints_for_usage: Callable[[dict[str, Any], str], int | None] | None = None
    tool_millipoints_for_run: Callable[[Any, str], Awaitable[int | None]] | None = None
    # Restart resume (#1133): epoch seconds the run first started. >0 = files the
    # workspace wrote since then are this run's, though an earlier box wrote them.
    outputs_since: float = 0.0
    # Which teacher message of this conversation this is (1-based, from the
    # Pico ledger). Pi's compaction summary keeps no count, so a rule like
    # "每轮加一行 R1、R2…" drifts after it (#1151). 0 = unknown / no label.
    turn_no: int = 0


@dataclass
class RunResult:
    status: str  # succeeded|failed|cancelled
    final_text: str
    error: str | None = None
    token_usage: dict[str, Any] | None = None
    artifact_markdown: str | None = None
    change_proposal: dict[str, Any] | None = None
    # Staged left-page mutations for the school shell to confirm and run.
    page_mutations: list[dict[str, Any]] | None = None
    # Staged batch actions: {"tool", "actions"}; None when none were staged.
    proposal_call: dict[str, Any] | None = None
    # Failure code (run.error ``code``); brain HA reads it to pick a failover.
    code: str | None = None


class CancelledError(Exception):
    pass


def provider_label(cfg: ProviderConfig | None = None) -> str:
    c = cfg or resolve_provider()
    if not c:
        return ""
    return f"{c.name}:{c.model}"
