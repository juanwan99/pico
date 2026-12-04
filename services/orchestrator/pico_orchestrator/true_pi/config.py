"""True-Pi flags and paths (phase 1 shadow + phase 2 cutover).

Environment (documented · no secrets):
  PICO_TRUE_PI_SHADOW=1      — after hosted multi-step, run shadow + write diff
  PICO_TRUE_PI_BYPASS=1      — force true-pi for all multi-step (ops/test)
  PICO_TRUE_PI_DEFAULT=1     — production default multi-step = true Pi
  PICO_TRUE_PI_CANARY        — joint keys school:member,... or * (gray release)
  PICO_HOSTED_LOOP=1         — force hosted pi_runtime (rollback one-shot)
  PICO_TRUE_PI_BIN           — pi executable (default: pi)
  PICO_TRUE_PI_PACKAGE       — npm package pin
  PICO_TRUE_PI_SESSION_ROOT  — session dir parent
  PICO_RUN_RESUME_MAX        — same-session resumes after an upstream error mid-run (default 3)
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Collection
from pathlib import Path

TRUE_PI_SHADOW_ENV = "PICO_TRUE_PI_SHADOW"
TRUE_PI_BYPASS_ENV = "PICO_TRUE_PI_BYPASS"
TRUE_PI_DEFAULT_ENV = "PICO_TRUE_PI_DEFAULT"
TRUE_PI_CANARY_ENV = "PICO_TRUE_PI_CANARY"
HOSTED_LOOP_ENV = "PICO_HOSTED_LOOP"
TRUE_PI_BIN_ENV = "PICO_TRUE_PI_BIN"
TRUE_PI_PACKAGE_ENV = "PICO_TRUE_PI_PACKAGE"
TRUE_PI_SESSION_ROOT_ENV = "PICO_TRUE_PI_SESSION_ROOT"
TRUE_PI_MEMORY_ROOT_ENV = "PICO_TRUE_PI_MEMORY_ROOT"
RUN_RESUME_MAX_ENV = "PICO_RUN_RESUME_MAX"
TOOL_HANG_SECONDS_ENV = "PICO_TOOL_HANG_SECONDS"

# npm pin for deploy notes
PINNED_PI_PACKAGE = "@earendil-works/pi-coding-agent@0.84.4"
RUNTIME_LABEL = "pi-true"
HOSTED_RUNTIME_LABEL = "pi-agent"

# 0.84 CLI: off | minimal | low | medium | high | xhigh | max  (not 0.73 "on")
PI_THINKING_LEVELS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})


def normalize_pi_thinking_level(raw: str, *, thinking: bool) -> str:
    """Map 0.73 on/off aliases onto 0.84 official levels."""
    token = (raw or "").strip().lower()
    if token in PI_THINKING_LEVELS:
        return token
    if token in {"on", "true", "yes", "1"}:
        return "medium"
    return "medium" if thinking else "off"

# Thin bridge allowlist — execute ceiling (still no shell).
# Pi-visible default is CORE_VISIBLE_TOOLS in capability_loading.py, not this full set.
ALLOWED_GATEWAY_TOOLS: frozenset[str] = frozenset(
    {
        "workspace_list_files",
        "workspace_read_file",
        "workspace_write_file",
        "generate_html_document",
        "sandbox_office_lib",
        "read_office_skill",
        "generate_image",
        "generate_diagram",
        "verify_html_document",
        "web_search",
        "web_fetch",
        "kb_search",
        "ask_user",
        "enter_workspace",
        "sandbox_preview_inspect",
        "sandbox_browser_open",
        "sandbox_browser_screenshot",
        # AI hands (#1207): act by snapshot ref inside the teacher's own session.
        "sandbox_browser_snapshot",
        "sandbox_browser_navigate",
        "sandbox_browser_click",
        "sandbox_browser_navigate_back",
        "sandbox_browser_hover",
        "sandbox_browser_tabs",
        "sandbox_browser_fill_form",
        "sandbox_browser_file_upload",
        "sandbox_browser_page_file",
        "sandbox_browser_page_fn",
        "sandbox_browser_type",
        "sandbox_browser_select_option",
        "sandbox_browser_press_key",
        "sandbox_browser_wait_for",
        "sandbox_document_open",
        "publish_html_page",
        "unpublish_html_page",
        # edu sidebar only: stage a left-page change against a reported affordance.
        "propose_page_mutation",
        "edu_catalog_find",
        "edu_catalog_describe",
        "edu_catalog_command",
        "edu_run_pack",
        "edu_query_list",
        "edu_query",
    }
)

# Spec/inspect/edit aliases. Handlers may still exist as dead code; not on the
# product gateway, CORE, EXTENDED, or Pi registerTool list.
UNREGISTERED_OFFICE_TOOLS: frozenset[str] = frozenset(
    {
        "generate_docx_document",
        "generate_pptx_document",
        "generate_xlsx_document",
        "sandbox_pptx_lib",
        "inspect_document",
        "verify_document",
        "edit_docx_document",
        "edit_pptx_document",
        "edit_xlsx_document",
        "render_document",
        # parse-only fake exec; real execution is sandbox_office_lib in pico-office (#959)
        "sandbox_workspace_exec",
    }
)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def shadow_enabled() -> bool:
    return _truthy(TRUE_PI_SHADOW_ENV)


def bypass_enabled() -> bool:
    """Force true-pi path (ops / explicit)."""
    return _truthy(TRUE_PI_BYPASS_ENV)


def true_pi_default_enabled() -> bool:
    """When set, multi-step defaults to true Pi (unless hosted loop forced)."""
    return _truthy(TRUE_PI_DEFAULT_ENV)


def hosted_loop_forced() -> bool:
    """Rollback: force hosted pi_runtime regardless of true-pi default/canary."""
    return _truthy(HOSTED_LOOP_ENV)


def pi_bin() -> str:
    raw = os.environ.get(TRUE_PI_BIN_ENV, "pi").strip() or "pi"
    if Path(raw).is_file():
        return raw
    found = shutil.which(raw)
    return found or raw


def pinned_package() -> str:
    return os.environ.get(TRUE_PI_PACKAGE_ENV, PINNED_PI_PACKAGE).strip() or PINNED_PI_PACKAGE


def session_root() -> Path:
    raw = os.environ.get(TRUE_PI_SESSION_ROOT_ENV, "").strip()
    if raw:
        return Path(raw)
    return Path(os.environ.get("TMPDIR", "/tmp")) / "pico-true-pi-sessions"


_SAFE_SEG = re.compile(r"[^A-Za-z0-9._-]+")


def session_segment(raw: str, *, max_len: int = 80) -> str:
    """Path-safe school/convo segment. Never '..' or empty."""
    text = (raw or "").strip()
    if not text:
        return "unknown"
    safe = _SAFE_SEG.sub("_", text).strip("._")[:max_len]
    if not safe or safe in {".", ".."}:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return safe


def memory_root() -> Path:
    """Durable membership memory (not /tmp session jsonl)."""
    raw = os.environ.get(TRUE_PI_MEMORY_ROOT_ENV, "").strip()
    if raw:
        return Path(raw)
    data = Path("/app/data")
    if data.is_dir():
        return data / "pi-memory"
    return session_root() / "_memory"


def persist_memory_dir(*, school_id: str, membership_id: str) -> Path | None:
    """One MEMORY.md tree per membership. Missing either side → None."""
    school = (school_id or "").strip()
    member = (membership_id or "").strip()
    if not school or not member:
        return None
    path = memory_root() / session_segment(school) / session_segment(member)
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_memory_files(root: Path) -> list[dict[str, str]]:
    """Teacher-visible files under a membership memory dir."""
    out: list[dict[str, str]] = []
    if not root.is_dir():
        return out
    for name in ("MEMORY.md", "SCRATCHPAD.md"):
        file = root / name
        if file.is_file():
            text = file.read_text(encoding="utf-8", errors="replace")[:4000]
            out.append({"name": name, "text": text})
    daily = root / "daily"
    if daily.is_dir():
        for file in sorted(daily.glob("*.md"), reverse=True)[:8]:
            text = file.read_text(encoding="utf-8", errors="replace")[:2000]
            out.append({"name": f"daily/{file.name}", "text": text})
    notes = root / "notes"
    if notes.is_dir():
        for file in sorted(notes.glob("*.md"))[:8]:
            text = file.read_text(encoding="utf-8", errors="replace")[:2000]
            out.append({"name": f"notes/{file.name}", "text": text})
    return out


def delete_memory_file(root: Path, name: str) -> bool:
    """Delete one relative file. No `..`, no absolute paths."""
    rel = (name or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return False
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return False
    if not target.is_file():
        return False
    target.unlink()
    return True


# Official Pi ``--session`` file for one workbench conversation. Not a second tree.
PERSIST_SESSION_FILE = "pico.jsonl"


def persist_session_dir(
    *, school_id: str, membership_id: str, conversation_id: str | None
) -> Path | None:
    """Pi session tree: school_id / membership_id / conversation_id.

    Missing any side → None (caller must use a per-run dir). The conversation
    id alone is not a trust boundary: the edu sidebar may key it by page, so
    two teachers on the same page must never share one session file.
    """
    school = (school_id or "").strip()
    member = (membership_id or "").strip()
    convo = (conversation_id or "").strip()
    if not school or not member or not convo:
        return None
    return (
        session_root()
        / session_segment(school)
        / session_segment(member)
        / session_segment(convo)
    )


def persist_session_file(
    *, school_id: str, membership_id: str, conversation_id: str | None
) -> Path | None:
    """Stable Pi session jsonl for one conversation.

    ``--continue`` is most-recent-in-dir and can pick an empty sibling after a
    compact/kill. Pin the official ``--session`` path instead.
    """
    root = persist_session_dir(
        school_id=school_id, membership_id=membership_id, conversation_id=conversation_id
    )
    if root is None:
        return None
    return root / PERSIST_SESSION_FILE


def resume_max() -> int:
    """How many times one run re-prompts the same Pi session after an upstream error.

    Long tasks are dozens of model calls; one 5xx / cut stream / stray
    content_filter after the model already produced output used to fail the
    whole run. 0 = old behaviour (fail on the first error).
    """
    raw = os.environ.get(RUN_RESUME_MAX_ENV, "3").strip() or "3"
    try:
        return max(0, min(10, int(raw)))
    except ValueError:
        return 3


def tool_hang_seconds() -> int:
    """How long one tool call may stay open before Pico aborts it and resumes.

    Upstream Pi's bash has no default timeout and the wall clock is gone
    (#1104 E), so a model-written endless loop held a run for 33 minutes until
    a deploy killed it (LH3, 2026-10-01). 0 = never abort a running tool.
    """
    raw = os.environ.get(TOOL_HANG_SECONDS_ENV, "600").strip() or "600"
    try:
        return max(0, int(raw))
    except ValueError:
        return 600


def extension_path() -> Path:
    """Path to the Node extension that registers Pico gateway tools."""
    here = Path(__file__).resolve()
    return here.parents[3] / "true_pi_bridge" / "pico-gateway-tools.ts"


def look_cap_extension_path() -> Path:
    """pico#1296: caps how many pictures of its own work the model reads (box only)."""
    here = Path(__file__).resolve()
    return here.parents[3] / "true_pi_bridge" / "look-cap.ts"


def plan_mode_extension_path() -> Path:
    """Official 0.73.1 plan-mode (vendored). Override with PICO_TRUE_PI_PLAN_MODE_EXT."""
    override = os.environ.get("PICO_TRUE_PI_PLAN_MODE_EXT", "").strip()
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    return (
        here.parents[3]
        / "true_pi_bridge"
        / "vendor"
        / "pi-0.73.1"
        / "plan-mode"
        / "index.ts"
    )


def memory_extension_path() -> Path:
    """Vendored @askjo/pi-mem 1.2.0 thin adapter."""
    override = os.environ.get("PICO_TRUE_PI_MEMORY_EXT", "").strip()
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    return here.parents[3] / "true_pi_bridge" / "vendor" / "pi-mem-1.2.0" / "index.ts"


def true_pi_available() -> bool:
    """Whether a pi binary is on PATH (or absolute PICO_TRUE_PI_BIN)."""
    binary = pi_bin()
    if Path(binary).is_file() and os.access(binary, os.X_OK):
        return True
    return shutil.which(binary) is not None


def parse_canary_entries(raw: str | None = None) -> list[str]:
    text = (raw if raw is not None else os.environ.get(TRUE_PI_CANARY_ENV, "")).strip()
    if not text:
        return []
    return [p.strip() for p in text.split(",") if p.strip()]


def canary_allows_principal(
    *,
    school_id: str,
    membership_id: str,
    canary: Collection[str] | None = None,
) -> bool:
    """True when canary list is * / *:* or contains school:membership."""
    entries = list(canary) if canary is not None else parse_canary_entries()
    if not entries:
        return False
    school = (school_id or "").strip()
    membership = (membership_id or "").strip()
    for entry in entries:
        token = entry.strip()
        if token in {"*", "*:*"}:
            return True
        if ":" not in token:
            # membership-only token
            if membership and token == membership:
                return True
            continue
        s, m = token.split(":", 1)
        if s.strip() == school and m.strip() == membership:
            return True
    return False


def should_use_true_pi(
    *,
    school_id: str = "",
    membership_id: str = "",
    canary: Collection[str] | None = None,
) -> bool:
    """Dispatch gate: true Pi vs hosted pi_runtime.

    Priority:
      1. PICO_HOSTED_LOOP=1 → hosted (rollback)
      2. PICO_TRUE_PI_BYPASS=1 → true
      3. PICO_TRUE_PI_DEFAULT=1 → true
      4. canary match → true
      5. else hosted
    """
    if hosted_loop_forced():
        return False
    if bypass_enabled():
        return True
    if true_pi_default_enabled():
        return True
    return canary_allows_principal(
        school_id=school_id,
        membership_id=membership_id,
        canary=canary,
    )


def active_runtime_label(
    *,
    school_id: str = "",
    membership_id: str = "",
) -> str:
    if should_use_true_pi(school_id=school_id, membership_id=membership_id):
        return RUNTIME_LABEL
    return HOSTED_RUNTIME_LABEL


def default_runtime_for_health() -> str:
    """Honest product default name for /health (no principal context)."""
    if hosted_loop_forced():
        return HOSTED_RUNTIME_LABEL
    if true_pi_default_enabled() or bypass_enabled():
        return RUNTIME_LABEL
    # Canary-only does not change global default label
    return HOSTED_RUNTIME_LABEL


def true_pi_phase_label() -> str:
    """Finite phase enum for health (name matches real mode).

    hosted-rollback > p2-default > p2-bypass > p2-canary > p1-shadow > idle
    """
    if hosted_loop_forced():
        return "hosted-rollback"
    if true_pi_default_enabled():
        return "p2-default"
    if bypass_enabled():
        return "p2-bypass"
    if parse_canary_entries():
        return "p2-canary"
    if shadow_enabled():
        return "p1-shadow"
    return "idle"


def health_fields() -> dict[str, object]:
    """Observability for true-Pi path."""
    canary = parse_canary_entries()
    return {
        "true_pi_shadow_enabled": shadow_enabled(),
        "true_pi_bypass_enabled": bypass_enabled(),
        "true_pi_default_enabled": true_pi_default_enabled(),
        "true_pi_hosted_loop_forced": hosted_loop_forced(),
        "true_pi_canary_configured": len(canary) > 0,
        "true_pi_canary_entry_count": len(canary),
        "true_pi_binary_available": true_pi_available(),
        "true_pi_package_pin": pinned_package(),
        "true_pi_runtime_label": RUNTIME_LABEL,
        "true_pi_phase": true_pi_phase_label(),
        "true_pi_rollback_flag": HOSTED_LOOP_ENV,
    }
