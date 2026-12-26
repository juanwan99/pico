"""Pico API control plane and AI ledger."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import signal
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

_ROOT = Path(__file__).resolve().parents[3]
_ORCH = _ROOT / "services" / "orchestrator"
for p in (str(_ORCH), str(_ROOT / "services")):
    if p not in sys.path:
        sys.path.insert(0, p)

# Load repo-root .env before settings (keys never shipped in git)
try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env", override=False)
except ImportError:
    pass

from pico_orchestrator.usage_hook import ENTRY_WORKBENCH_AUTOMATION, ENTRY_WORKBENCH_PROXY

import app.workbench_daily as workbench_daily  # noqa: PLR0402
from app import chat_mask_route, conversations_route, run_seen, run_service, task_create, usage_page
from app.auth import (
    STUDENT_SCOPE,
    Principal,
    issue_test_token,
    payer_for,
    require_admin_or_proxy,
    require_any_scope,
    require_scope,
    require_scoped_principal,
    require_service_token,
)
from app.background_lock import lock_path, try_lock, wait_lock
from app.browser_bridge import router as browser_bridge_router
from app.db import (
    RUN_OWNER_ID,
    EventRow,
    RunRow,
    WorkspaceRow,
    _utcnow,
    get_runs_seen_at_cutoff,
    get_session,
    init_db,
    lock_sqlite_writer,
    new_id,
)
from app.desk_bridge import router as desk_bridge_router
from app.edu_files import router as edu_files_router
from app.edu_kb_ingest import router as edu_kb_ingest_router
from app.edu_school import router as edu_school_router
from app.edu_sso import router as edu_sso_router
from app.exam_answer_extract import router as exam_answer_extract_router
from app.exam_super_import import router as exam_super_import_router
from app.gateway_status import account_soft_action, gateway_status
from app.html_pages import router as html_pages_router
from app.kb_rebuild import log_rebuild_result, rebuild_materials
from app.llm_pass_router import router as llm_pass_router
from app.model_endpoint import router as model_endpoint_router
from app.my_files import router as my_files_router
from app.openai_compat import router as openai_compat_router
from app.rate_limit import ChatAdmission, ChatRateLimitMiddleware, _principal, get_chat_admission
from app.settings import Settings, get_settings
from app.ws_proxy_router import router as ws_proxy_router

logger = logging.getLogger(__name__)


def _sync_settings_to_environ() -> None:
    """Bridge pydantic settings into os.environ for orchestrator adapters."""
    import os

    s = get_settings()
    mapping = {
        "KIMI_API_KEY": s.kimi_api_key,
        "KIMI_BASE_URL": s.kimi_base_url,
        "KIMI_MODEL": s.kimi_model,
        "DEEPSEEK_API_KEY": s.deepseek_api_key,
        "DEEPSEEK_BASE_URL": s.deepseek_base_url,
        "DEEPSEEK_MODEL": s.deepseek_model,
        "PICO_MODEL_PROVIDER": s.pico_model_provider,
        "PICO_EDU_MODE": s.pico_edu_mode,
        "PICO_EDU_BASE_URL": s.pico_edu_base_url,
        "PICO_EDU_SERVICE_TOKEN": s.pico_edu_service_token,
        "PICO_EDU_TIMEOUT_SECONDS": str(s.pico_edu_timeout_seconds),
        "PICO_EDU_HANDOFF_ENABLED": "true" if s.pico_edu_handoff_enabled else "false",
        "PICO_SANDBOX_URL": s.pico_sandbox_url,
        "PICO_SANDBOX_TOKEN": s.pico_sandbox_token,
        "PICO_MEILI_URL": s.pico_meili_url,
        "MEILI_MASTER_KEY": s.meili_master_key,
        "ZHIPU_API_KEY": s.zhipu_api_key,
    }
    for k, v in mapping.items():
        if v and not os.environ.get(k):
            os.environ[k] = str(v)


@contextmanager
def _shutdown_on_sigterm():
    """Chain Uvicorn's process handler; lifespan shutdown is after HTTP drain."""
    from app import run_resume

    previous = signal.getsignal(signal.SIGTERM)
    # Uvicorn owns signals only on the main thread; TestClient does not install them.
    if threading.current_thread() is not threading.main_thread() or not callable(previous):
        yield
        return

    def terminate(sig, frame):
        run_resume.mark_shutting_down()
        run_service.cancel_shutdown_runs()
        previous(sig, frame)

    signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app import automation_service, run_resume

    get_settings().validate_production()
    _sync_settings_to_environ()
    await init_db()
    factory = run_service.session_factory()
    path = lock_path("background")
    owner_lock = None

    async def start_background() -> None:
        async with factory() as session:
            await lock_sqlite_writer(session)
            owners = await session.scalars(
                select(RunRow.owner_id).where(
                    RunRow.status.in_(("queued", "preparing", "running")),
                    RunRow.owner_id.is_not(None),
                ).distinct()
            )
            retired = []
            for owner in owners:
                assert owner is not None
                lock = try_lock(lock_path(f"run-owner-{owner}"))
                if lock is not None:
                    lock.close()
                    retired.append(owner)
            previous_runs = or_(RunRow.owner_id.is_(None), RunRow.owner_id.in_(retired))
            await run_service.reconcile_orphaned_runs(session, previous_runs)
        resumed = await run_resume.resume_orphaned_runs(previous_runs)
        if resumed:
            print(f"[pico] restart resume runs={resumed}", flush=True)
        automation_service.start_scheduler()

    async def take_over_background() -> None:
        nonlocal owner_lock
        while True:
            try:
                if owner_lock is None:
                    owner_lock = await wait_lock(path)
                await start_background()
                return
            except Exception:
                logger.exception("pico-api background startup failed; retrying")
                await asyncio.sleep(1)

    try:
        with await wait_lock(lock_path(f"run-owner-{RUN_OWNER_ID}")), _shutdown_on_sigterm():
            takeover = asyncio.create_task(take_over_background())
            try:
                yield
            finally:
                takeover.cancel()
                with suppress(asyncio.CancelledError):
                    await takeover
                await _stop_background(_app, owner_lock is not None)
    finally:
        if owner_lock is not None:
            # The next background owner must see this process as retired.
            owner_lock.close()


async def _stop_background(_app: FastAPI, owns_background: bool) -> None:
    from app import automation_service, run_resume

    reindex = getattr(_app.state, "kb_reindex_task", None)
    if reindex is not None and not reindex.done():
        reindex.cancel()
        await asyncio.gather(reindex, return_exceptions=True)
    if owns_background:
        await automation_service.stop_scheduler()
    # Owners cancelled from here on leave resumable runs for the next process.
    run_resume.mark_shutting_down()
    drain = await run_service.drain_inflight_runs(timeout_s=45.0, cancel_shutdown_tasks=True)
    recon = None
    if owns_background:
        async with run_service.session_factory()() as session:
            await lock_sqlite_writer(session)
            recon = await run_service.reconcile_orphaned_runs(
                session, RunRow.owner_id == RUN_OWNER_ID
            )
    print(
        f"[pico] shutdown drain waited={drain['waited']} "
        f"remaining={drain['remaining']} recon={recon}",
        flush=True,
    )


class _TicketAdmission:
    """Gate student tickets before routing, including public and future endpoints."""

    def __init__(self, app: ASGIApp) -> None:
        self.chat = CORSMiddleware(
            ChatRateLimitMiddleware(app),
            allow_origins=get_settings().cors_origin_list or ["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        self.student = ChatRateLimitMiddleware(app)
        # Same limits, separate counters even for the school's concurrency cap.
        self.student.admission = ChatAdmission()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        principal = (
            _principal(scope, get_settings()) if scope["type"] in ("http", "websocket") else None
        )
        if principal is None or STUDENT_SCOPE not in principal.scopes:
            await self.chat(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403})
        elif (
            scope["method"] == "POST"
            and scope["path"] == "/v1/chat/completions"
            and not Headers(scope=scope).get("content-type", "").lower().startswith("multipart/")
        ):
            await self.student(scope, receive, send)
        else:
            denied = JSONResponse({"detail": "student chat only"}, status_code=403)
            await denied(scope, receive, send)


app = FastAPI(
    title="Pico API",
    version="0.4.0",
    description="Pico control plane and AI ledger",
    lifespan=lifespan,
)

app.add_middleware(_TicketAdmission)
app.include_router(openai_compat_router)
app.include_router(edu_files_router)
app.include_router(edu_kb_ingest_router)
app.include_router(exam_answer_extract_router)
app.include_router(exam_super_import_router)
app.include_router(edu_sso_router)
app.include_router(edu_school_router)
app.include_router(my_files_router)
app.include_router(model_endpoint_router)
app.include_router(html_pages_router)
app.include_router(llm_pass_router)
app.include_router(ws_proxy_router)
app.include_router(browser_bridge_router)
app.include_router(desk_bridge_router)
app.include_router(usage_page.router)
app.include_router(workbench_daily.router)
app.include_router(conversations_route.router)
app.include_router(chat_mask_route.router)
app.include_router(run_seen.router)


# ----- meta / auth -----


class TokenRequest(BaseModel):
    school_id: str = Field(examples=["school-a"])
    membership_id: str = Field(examples=["member-1"])
    scopes: list[str] = Field(
        default_factory=lambda: ["ai:run", "ai:read", "ai:confirm"]
    )


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    claims_shape: dict




_GIT_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_PROOF_MAX_BYTES = 4096


def _resolve_base_git_sha() -> str:
    """Actual running image/checkout SHA before any verified release proof."""
    import os
    import subprocess

    env = (os.environ.get("PICO_GIT_SHA") or os.environ.get("GITHUB_SHA") or "").strip()
    if env:
        return env
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _read_verified_release_sha(base_sha: str) -> str | None:
    """Return release_sha from read-only proof JSON only when bound to base_sha."""
    import os

    proof_env = (os.environ.get("PICO_RELEASE_PROOF_PATH") or "").strip()
    if not proof_env or not _GIT_SHA40_RE.fullmatch(base_sha):
        return None
    path = Path(proof_env)
    if not path.is_file():
        return None
    try:
        st = path.stat()
        if st.st_size == 0 or st.st_size > _RELEASE_PROOF_MAX_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("release proof ignored (%s): %s", proof_env, exc)
        return None
    if not isinstance(data, dict) or data.get("base_sha") != base_sha:
        return None
    release_sha = data.get("release_sha")
    if not isinstance(release_sha, str) or not _GIT_SHA40_RE.fullmatch(release_sha):
        return None
    return release_sha


def _resolve_git_sha() -> str:
    """Best-effort code identity for version self-proof (with verified release proof)."""
    base_sha = _resolve_base_git_sha()
    return _read_verified_release_sha(base_sha) or base_sha


def _resolve_default_runtime(settings: Settings) -> str | None:
    """Honest multi-step default label (true-Pi when enabled, else hosted)."""
    if not settings.pico_pi_agent_runtime:
        return "kimi-agent" if settings.legacy_kimi_enabled else None
    try:
        from pico_orchestrator.true_pi.config import default_runtime_for_health

        return default_runtime_for_health()
    except Exception:  # noqa: BLE001
        return "pi-agent"



@app.get("/")
async def root_info() -> dict:
    """Avoid bare FastAPI Not Found when preview probes API root."""
    return {
        "ok": True,
        "service": "pico-api",
        "message": "Pico API. Product UI is on the preview host (LibreChat via product UI :8080).",
        "health": "/health",
        "version": "/v1/meta/version",
        "chat": "/v1/chat/completions",
    }


@app.get("/health")
async def health(request: Request, settings: Settings = Depends(get_settings)) -> dict:
    # Never echo canary principal IDs — only counts / opaque batch labels.
    pi_canary = settings.pi_agent_canary_membership_count
    pi_batch = (settings.pico_pi_agent_canary_batch or "").strip()
    kimi_canary = settings.kimi_agent_canary_membership_count
    kimi_batch = (settings.pico_kimi_agent_canary_batch or "").strip()
    server = request.scope.get("server")
    sha = _resolve_git_sha()
    body: dict = {
        "ok": True,
        "service": "pico-api",
        "git_sha": sha,
        "revision": sha,
        "backend_port": server[1] if server else None,
        "edu_mode": settings.pico_edu_mode,
        # Product default multi-step kernel (HANDOFF-WB-PI / true-Pi phase-2)
        "default_runtime": _resolve_default_runtime(settings),
        "pi_agent_runtime_enabled": settings.pico_pi_agent_runtime,
        "pi_agent_scope": settings.pi_agent_scope,
        "pi_agent_canary_configured": pi_canary > 0,
        "pi_agent_canary_membership_count": pi_canary,
        # Legacy Kimi fields (rollback observability; not product default)
        "kimi_agent_runtime_enabled": settings.legacy_kimi_enabled,
        "kimi_agent_scope": settings.kimi_agent_scope,
        "kimi_agent_canary_configured": kimi_canary > 0,
        "kimi_agent_canary_membership_count": kimi_canary,
        # KA-4 HARD: transitional self-built loop remains unavailable
        "legacy_loop_unavailable": True,
        # prod-update waits on this before recreate (single-process runs die with it).
        "inflight_runs": run_service.inflight_run_count(),
        "rate_limit": {
            "chat_rpm": settings.pico_chat_rpm,
            "chat_max_concurrent": settings.pico_chat_max_concurrent,
            "chat_school_max_concurrent": settings.pico_chat_school_max_concurrent,
            "ocr_rpm": settings.pico_ocr_rpm,
            "ocr_max_concurrent": settings.pico_ocr_max_concurrent,
            "key_scope": "membership_or_ip",
            **get_chat_admission().snapshot(),
        },
    }
    # P2 MCP allowlist observability (tool names only — no secrets)
    from pico_orchestrator.mcp_bridge import mcp_health_fields

    body.update(mcp_health_fields(settings.pico_mcp_allowlist))
    # True-Pi observability (shadow / canary / default / rollback flags).
    from pico_orchestrator.true_pi.config import health_fields as true_pi_health_fields

    body.update(true_pi_health_fields())
    from pico_orchestrator.meili_kb import health_fields as meili_health_fields

    body.update(await asyncio.to_thread(meili_health_fields))
    # pico#1271, #1443: upstream request counters and current model down marks.
    from pico_orchestrator import brain_ha, upstream

    body["upstream"] = {**upstream.stats(), "down_models": brain_ha.down_models()}
    if pi_batch:
        body["pi_agent_canary_batch"] = pi_batch
    if kimi_batch:
        body["kimi_agent_canary_batch"] = kimi_batch
    return body


@app.get("/v1/admin/gateway", dependencies=[Depends(require_admin_or_proxy)])
async def admin_gateway(session: AsyncSession = Depends(get_session)) -> dict:
    """Manager snapshot of New API + Sub2API + Pico usage. Not a product frontend."""
    body = gateway_status()
    try:
        from sqlalchemy.exc import SQLAlchemyError

        from app.usage_ledger import owner_usage_today

        body["usage"] = await owner_usage_today(session)
    except (OSError, RuntimeError, ValueError, SQLAlchemyError):
        body["usage"] = {
            "ok": False,
            "billing": False,
            "source": "pico_usage_events",
            "kinds": [],
        }
    return body


@app.post(
    "/v1/admin/gateway/accounts/{account_id}/{action}",
    dependencies=[Depends(require_admin_or_proxy)],
)
async def admin_gateway_account_action(account_id: int, action: str):
    """Soft restore only. Hard re-login stays on the Sub2API public console."""
    result = account_soft_action(account_id, action)
    if not result.get("ok"):
        code = int(result.get("http") or 502)
        if code < 400:
            code = 502
        return JSONResponse(status_code=code, content=result)
    return result


@app.get("/v1/meta/version")
async def meta_version(settings: Settings = Depends(get_settings)) -> dict:
    """Runtime version self-proof — which code + which product shell."""
    from pico_orchestrator.pins import AGENT_PINS, installed_versions
    from pico_orchestrator.provider import resolve_provider

    librechat = _ROOT / "apps" / "librechat" / "package.json"
    product_ui = "librechat" if librechat.is_file() else "missing"
    cfg = resolve_provider()
    sha = _resolve_git_sha()
    return {
        "ok": True,
        "service": "pico-api",
        "git_sha": sha,
        "revision": sha,
        "api_version": app.version,
        "product_ui": product_ui,
        "product_ui_ok": product_ui == "librechat",
        "agent_pins": AGENT_PINS,
        "installed": installed_versions(),
        "dangerous_tools_enabled": settings.pico_dangerous_tools_enabled,
        "model_ready": cfg is not None,
        "model_provider": cfg.name if cfg else None,
        "model_name": cfg.model if cfg else None,
        "plan": "MVP-3DAY v1.2 FIXED",
    }


@app.get("/v1/meta/tip")
async def meta_tip() -> dict:
    """Minimal public tip probe — full 40-char git_sha only (G4).

    Product UI exposes the same shape at GET /api/pico/tip (no JWT).
    See docs/TIP-PROBE.md.
    """
    sha = _resolve_git_sha()
    return {
        "ok": True,
        "service": "pico-api",
        "git_sha": sha,
        # Same value under edu's name so one probe reads both products (#1186).
        "revision": sha,
    }


def _ops_reindex_peer_allowed(host: str) -> bool:
    """String form for tests. Live path uses the loopback socket, not client.host."""
    from app.loopback import is_loopback_host

    return is_loopback_host(host)


@app.post("/v1/kb/reindex")
async def kb_reindex(
    principal: Principal = Depends(require_any_scope("ai:run", "ai:read")),
) -> dict:
    """Rebuild this membership's Meili projection from the ledger."""
    return await rebuild_materials(principal, force=True)


@app.post("/v1/kb/reindex-all", status_code=202, dependencies=[Depends(require_admin_or_proxy)])
async def kb_reindex_all(request: Request, force: bool = False) -> dict:
    """Ops rebuild. pico-api is loopback-bound; peer may be eth0 under host-network hairpin.

    Incremental unless ``?force=1`` (re-chunk everything after chunker changes)."""
    from app.loopback import request_on_loopback_socket

    if not request_on_loopback_socket(request):
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "loopback only"})
    state = request.app.state
    lock = try_lock(lock_path("kb-reindex"))
    if lock is None:
        if not force:
            return {"ok": True, "queued": True, "mode": "incremental", "already_running": True}
        raise HTTPException(
            status_code=409,
            detail={"code": "kb.reindex_running", "message": "kb reindex already running"},
        )

    def finished(task: asyncio.Task) -> None:
        lock.close()
        log_rebuild_result(task)

    task = asyncio.create_task(rebuild_materials(None, force=force))
    task.add_done_callback(finished)
    state.kb_reindex_task = task
    return {"ok": True, "queued": True, "mode": "full" if force else "incremental"}


@app.get("/v1/meta/freeze")
async def freeze_meta(settings: Settings = Depends(get_settings)) -> dict:
    from pico_orchestrator.pins import AGENT_PINS, installed_versions
    from pico_orchestrator.provider import resolve_provider

    cfg = resolve_provider()
    return {
        "plan": "MVP-3DAY v1.2 FIXED",
        "agent_pins": AGENT_PINS,
        "installed": installed_versions(),
        "spend_caps": settings.spend_caps_dict(),
        "dangerous_tools_enabled_setting": settings.pico_dangerous_tools_enabled,
        "model_ready": cfg is not None,
        "model_provider": cfg.name if cfg else None,
        "model_name": cfg.model if cfg else None,
    }


@app.get("/v1/meta/agent-safety")
async def agent_safety(settings: Settings = Depends(get_settings)) -> dict:
    """Prove dangerous tools are off for default agent file (and legacy Kimi yaml if present).

    Pi default path uses Pico allowlist tools only (no host shell / unrestricted crawl).
    Legacy Kimi yaml is still checked when the file exists.
    """
    from pico_orchestrator.safety import assert_dangerous_tools_off

    if settings.pico_dangerous_tools_enabled:
        raise HTTPException(status_code=500, detail="PICO_DANGEROUS_TOOLS_ENABLED must be false")

    agent_path = Path(settings.pico_agent_file)
    if not agent_path.is_absolute():
        agent_path = _ROOT / agent_path

    kimi_path = (
        Path(__file__).resolve().parents[2]
        / "orchestrator"
        / "agents"
        / "pico-kimi-runtime.yaml"
    )
    paths: list[Path] = [agent_path]
    # Only enforce Kimi yaml when legacy path enabled or file coexists for safety proof.
    if settings.legacy_kimi_enabled and kimi_path.is_file() and kimi_path.resolve() != agent_path.resolve() or kimi_path.is_file() and kimi_path.resolve() != agent_path.resolve():
        paths.append(kimi_path)

    proofs: list[dict] = []
    try:
        for path in paths:
            proofs.append(assert_dangerous_tools_off(path))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={
                "message": "安全配置校验失败，危险工具必须保持关闭。",
                "code": "safety.check_failed",
                "detail": str(e),
            },
        ) from e
    return {
        "ok": True,
        # backward compatible single proof = last checked (Kimi file when present)
        "proof": proofs[-1],
        "proofs": proofs,
        "agent_files_checked": [str(p) for p in paths],
    }


@app.post("/v1/dev/token", response_model=TokenResponse)
async def dev_token(
    body: TokenRequest, settings: Settings = Depends(get_settings)
) -> TokenResponse:
    if settings.pico_env == "production":
        raise HTTPException(status_code=404, detail="not available in production")
    token = issue_test_token(
        school_id=body.school_id,
        membership_id=body.membership_id,
        scopes=body.scopes,
        settings=settings,
    )
    return TokenResponse(
        access_token=token,
        expires_in=settings.pico_jwt_ttl_seconds,
        claims_shape={
            "iss": settings.pico_jwt_iss,
            "aud": settings.pico_jwt_aud,
            "school_id": body.school_id,
            "membership_id": body.membership_id,
            "scopes": body.scopes,
            "exp": "unix",
        },
    )


@app.get("/v1/me")
async def me(principal: Principal = Depends(require_scoped_principal)) -> dict:
    return {
        "school_id": principal.school_id,
        "membership_id": principal.membership_id,
        "scopes": principal.scopes,
        "iss": principal.iss,
        "aud": principal.aud,
        "exp": principal.exp,
    }


# ----- usage ledger (statistics only — no billing) -----


@app.get("/v1/usage/summary")
async def usage_summary(
    kind: str | None = None,
    day: str | None = None,
    membership_id: str | None = None,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app.usage_ledger import summarize_usage

    return await summarize_usage(
        session, principal, kind=kind, day=day, membership_id=membership_id
    )


@app.get("/v1/usage/school-month")
async def usage_school_month(
    month: str,
    principal: Principal = Depends(require_scope("ai:admin")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """School admin: one Beijing month per account × payer × kind, tokens and calls (edu-core#4350)."""
    from app.usage_ledger import school_month_usage

    return await school_month_usage(session, principal, month=month)


@app.get("/v1/usage/events")
async def usage_events(
    kind: str | None = None,
    day: str | None = None,
    membership_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app.usage_ledger import list_usage_events, teacher_usage_event_dict

    rows = await list_usage_events(
        session,
        principal,
        kind=kind,
        day=day,
        membership_id=membership_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return {
        "billing": False,
        "school_id": principal.school_id,
        "events": [teacher_usage_event_dict(row) for row in rows],
    }


@app.get("/v1/usage/events/{event_id}")
async def usage_event_detail(
    event_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app.usage_ledger import get_usage_event_for_principal, teacher_usage_event_dict

    row = await get_usage_event_for_principal(session, event_id, principal)
    if row is None:
        raise HTTPException(status_code=404, detail="usage event not found")
    return {"billing": False, "event": teacher_usage_event_dict(row)}


class UsageRecord(BaseModel):
    call_id: str = Field(min_length=1, max_length=156)
    school_id: str
    membership_id: str
    conversation_id: str
    kind: Literal["llm"]
    model: str
    prompt_tokens: int | None = Field(ge=0)
    cached_tokens: int | None = Field(ge=0)
    completion_tokens: int | None = Field(ge=0)
    total_tokens: int | None = Field(ge=0)
    entry: str
    bill_to: str
    field_id: str | None = None


DSH_USAGE_ENTRIES = frozenset(
    {
        ENTRY_WORKBENCH_PROXY,
        ENTRY_WORKBENCH_AUTOMATION,
        "workbench.mobile",
        "sidebar.propose",
        "sidebar.handoff",
        "sidebar.lesson-chat",
    }
)


@app.post("/v1/internal/usage/record", dependencies=[Depends(require_service_token)])
async def usage_record(body: UsageRecord) -> dict:
    from pico_orchestrator.usage_hook import valid_field_id

    from app.usage_ledger import BILL_TO, record_usage_event

    if body.entry not in DSH_USAGE_ENTRIES or body.bill_to not in BILL_TO:
        raise HTTPException(422, detail={"code": "usage.invalid", "message": "用量入口或账别有误"})
    if body.field_id is not None and (
        body.bill_to != "school" or valid_field_id(body.field_id) is None
    ):
        raise HTTPException(
            422,
            detail={"code": "usage.invalid", "message": "field_id 仅适用于学校公账且必须是小写 UUID"},
        )
    row = await record_usage_event(
        **body.model_dump(exclude={"call_id", "conversation_id", "cached_tokens"}),
        extra={"conversation_id": body.conversation_id, "cached_tokens": body.cached_tokens},
        source="dsh",
        idempotency_key=f"dsh:{body.call_id}",
    )
    if row is None:
        raise HTTPException(503, detail={"code": "usage.write_failed", "message": "用量未写入，请重试"})
    return {"id": row.id}


@app.get("/v1/internal/usage/allowance", dependencies=[Depends(require_service_token)])
async def usage_allowance(
    school_id: str, membership_id: str, session: AsyncSession = Depends(get_session)
) -> dict:
    from app.usage_ledger import school_allowance, used_tokens_today

    principal = Principal(school_id=school_id, membership_id=membership_id, scopes=["ai:read"],
                          iss="dsh", aud="pico", exp=0, raw={})
    return {
        "allowance_tokens_today": await school_allowance(principal),
        "used_tokens_today": await used_tokens_today(session, principal),
    }


@app.get("/v1/usage/tokens")
async def usage_tokens_settle(
    run_id: str = "",
    conversation_id: str = "",
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app.usage_ledger import settle_tokens_for_conversation, settle_tokens_for_run

    rid = (run_id or "").strip()
    cid = (conversation_id or "").strip()
    if rid:
        out = await settle_tokens_for_run(session, principal, rid)
        if out is None:
            raise HTTPException(status_code=404, detail="run not found")
        return out
    if cid:
        turns = await settle_tokens_for_conversation(session, principal, cid)
        return {"turns": turns}
    raise HTTPException(status_code=400, detail="run_id or conversation_id required")


@app.get("/v1/internal/usage/export")
async def usage_export(
    school_id: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    after_id: str | None = None,
    limit: int = 200,
    session: AsyncSession = Depends(get_session),
    _: bool = Depends(require_service_token),
) -> dict:
    """edu-core pull. Provider token counts with no price fields."""
    from app.usage_ledger import export_usage_events

    return await export_usage_events(
        session,
        school_id=school_id,
        kind=kind,
        since=since,
        after_id=after_id,
        limit=limit,
    )


class HelloRequest(BaseModel):
    prompt: str = Field(default="Say hello in one short sentence.")


@app.post("/v1/dev/model-hello")
async def model_hello(
    body: HelloRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    settings: Settings = Depends(get_settings),
) -> dict:
    from pico_orchestrator.provider import resolve_provider, stream_chat

    cfg = resolve_provider()
    if cfg is None:
        return {
            "status": "BLOCKED",
            "standard": "S1",
            "reason": "missing KIMI_API_KEY (and no DEEPSEEK_API_KEY fallback)",
            "principal": {
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        }
    chunks: list[str] = []
    max_tokens = min(256, settings.pico_run_max_tokens)
    async for delta in stream_chat(body.prompt, max_tokens=max_tokens):
        chunks.append(delta)
    return {
        "status": "ok",
        "provider": cfg.name,
        "model": cfg.model,
        "text": "".join(chunks),
        "principal": {
            "school_id": principal.school_id,
            "membership_id": principal.membership_id,
        },
    }


# ----- tools -----


@app.get("/v1/tools")
async def list_tools(
    principal: Principal = Depends(require_scope("ai:read")),
) -> dict:
    from pico_orchestrator.tools_builtin import build_default_gateway

    gw = build_default_gateway()
    return {"tools": gw.list_tools(), "school_id": principal.school_id}


@app.get("/v1/skills/catalog")
async def list_skill_catalog(
    _principal: Principal = Depends(require_scope("ai:read")),
) -> dict:
    """Expose controlled skill/tool bindings without editable policy fields."""
    from pico_orchestrator.skill_policy import skill_catalog

    return {"skills": skill_catalog()}


class ToolInvokeRequest(BaseModel):
    name: str
    arguments: dict = Field(default_factory=dict)


@app.post("/v1/tools/invoke")
async def invoke_tool(
    body: ToolInvokeRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    x_conversation_id: str | None = Header(default=None, alias="X-Conversation-Id"),
) -> dict:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.tools_builtin import build_default_gateway

    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    gw = build_default_gateway(LedgerArtifactStore(session_factory()))
    from pico_orchestrator.usage_hook import bind_usage_context, reset_usage_context

    token = bind_usage_context(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        conversation_id=x_conversation_id,
        bill_to=payer_for(principal),
        scopes=principal.scopes,
    )
    try:
        result = await gw.invoke(principal, body.name, dict(body.arguments))
    except ToolError as e:
        code = 403 if e.code == "tenant.cross_school" else 400
        raise HTTPException(
            status_code=code, detail={"code": e.code, "message": e.message}
        ) from e
    finally:
        reset_usage_context(token)
    return {"ok": True, "result": result}


class OpenSandboxSessionRequest(BaseModel):
    url: str | None = Field(default=None, max_length=2048)
    artifact_id: str | None = Field(default=None, max_length=128)
    filename: str | None = Field(default=None, max_length=512)
    kind: str | None = Field(default=None, max_length=32)
    body: str | None = Field(default=None, max_length=50_000)


@app.post("/v1/sandbox/sessions")
async def open_sandbox_session(
    body: OpenSandboxSessionRequest,
    principal: Principal = Depends(require_scope("ai:run")),
) -> dict:
    """Teacher/result-pane open: browser URL or Office content-box. Files listing still sidecar."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.tools_builtin import build_default_gateway
    from pico_orchestrator.usage_hook import bind_usage_context, reset_usage_context

    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    gw = build_default_gateway(LedgerArtifactStore(session_factory()))
    token = bind_usage_context(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        bill_to=payer_for(principal),
        scopes=principal.scopes,
    )
    url = (body.url or "").strip()
    kind = (body.kind or "").strip().lower()
    artifact_id = (body.artifact_id or "").strip()
    filename = (body.filename or "").strip()
    try:
        if url and not artifact_id and kind in {"", "browser"}:
            result = await gw.invoke(principal, "sandbox_browser_open", {"url": url})
        else:
            result = await gw.invoke(
                principal,
                "sandbox_document_open",
                {
                    "artifact_id": artifact_id or None,
                    "filename": filename or None,
                    "kind": kind or "writer",
                    "body": body.body,
                },
            )
    except ToolError as e:
        if e.code == "tenant.cross_school" or e.code == "sandbox.forbidden":
            code = 403
        elif e.code == "sandbox.quota":
            code = 429
        elif e.code in {"sandbox.session_not_found", "sandbox.file_not_found"}:
            code = 404
        else:
            code = 400
        raise HTTPException(
            status_code=code, detail={"code": e.code, "message": e.message}
        ) from e
    finally:
        reset_usage_context(token)
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    session_id = str(result.get("session_id") or "")
    return _sandbox_public_meta(session_id, result)


# ----- sandbox B2 human-in-the-loop view (sidecar; not LibreChat) -----


def _sandbox_public_meta(session_id: str, meta: dict) -> dict:
    from pico_orchestrator.sandbox_session_event import sandbox_session_payload
    from pico_orchestrator.tools_builtin import OFFICE_CONTENT_BOX_COPY

    view = str(meta.get("view") or "").strip()
    artifact_id = str(meta.get("artifact_id") or "").strip()
    if view == "content-box" or (artifact_id and not str(session_id or "").startswith("sbox_")):
        return {
            "ok": True,
            "view": "content-box",
            "artifact_id": artifact_id,
            "filename": str(meta.get("filename") or meta.get("title") or ""),
            "title": str(meta.get("title") or ""),
            "kind": str(meta.get("kind") or ""),
            "human_copy": str(meta.get("human_copy") or OFFICE_CONTENT_BOX_COPY),
            "engine": str(meta.get("engine") or "office-content-box"),
        }

    payload = sandbox_session_payload({**meta, "session_id": session_id}) or {
        "session_id": session_id,
        "url": str(meta.get("url") or ""),
        "title": str(meta.get("title") or ""),
        "view_path": f"/v1/sandbox/sessions/{session_id}/view",
        "human_copy": str(meta.get("human_copy") or ""),
        "engine": str(meta.get("engine") or ""),
        "workspace_id": str(meta.get("workspace_id") or ""),
    }
    return {"ok": True, **payload}


@app.get("/v1/sandbox/sessions/{session_id}")
async def sandbox_session_meta(
    session_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
) -> JSONResponse:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        meta = await sidecar_json(
            "GET",
            f"/v1/internal/sessions/{session_id}",
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        )
    except ToolError as exc:
        status = {"sandbox.forbidden": 403, "sandbox.session_not_found": 404}.get(exc.code, 400)
        if status == 404 and session_id != "current":
            return JSONResponse(
                content={"session_id": session_id, "alive": False},
                headers={"Cache-Control": "no-store"},
            )
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(meta, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return JSONResponse(
        content={**_sandbox_public_meta(session_id, meta), "alive": True},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v1/sandbox/sessions/{session_id}/view")
async def sandbox_session_view(
    session_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
) -> HTMLResponse:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json
    from pico_orchestrator.sandbox_view import render_session_view_html

    try:
        meta = await sidecar_json(
            "GET",
            f"/v1/internal/sessions/{session_id}",
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        )
    except ToolError as exc:
        if exc.code == "sandbox.forbidden":
            status = 403
        elif exc.code == "sandbox.session_not_found":
            status = 404
        else:
            status = 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(meta, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    html = render_session_view_html(
        session_id=session_id,
        screenshot_path=f"/v1/sandbox/sessions/{session_id}/screenshot",
        page_url=str(meta.get("url") or ""),
        workspace_id=str(meta.get("workspace_id") or ""),
        input_path=f"/v1/sandbox/sessions/{session_id}/input",
    )
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store", "X-Pico-Sandbox-Human": "b2"},
    )


@app.get("/v1/sandbox/sessions/{session_id}/screenshot")
async def sandbox_session_screenshot(
    session_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
) -> Response:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        png = await sidecar_json(
            "GET",
            f"/v1/internal/sessions/{session_id}/png",
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        )
    except ToolError as exc:
        if exc.code == "sandbox.forbidden":
            status = 403
        elif exc.code == "sandbox.session_not_found":
            status = 404
        else:
            status = 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(png, (bytes, bytearray)) or not bytes(png).startswith(b"\x89PNG"):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return Response(
        content=bytes(png),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v1/sandbox/sessions/{session_id}/stream")
async def sandbox_session_stream(
    session_id: str,
    ack: bool = False,
    principal: Principal = Depends(require_scope("ai:read")),
) -> StreamingResponse:
    """Live pane (#1215): pass the sidecar's JPEG SSE through, same owner check."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_stream

    try:
        chunks = await sidecar_stream(
            f"/v1/internal/sessions/{session_id}/stream",
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "ack": ack,
            },
        )
    except ToolError as exc:
        status = {"sandbox.forbidden": 403, "sandbox.session_not_found": 404}.get(exc.code, 400)
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    return StreamingResponse(
        chunks,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        background=BackgroundTask(chunks.aclose),
    )


@app.post("/v1/sandbox/sessions/{session_id}/focus")
async def sandbox_session_focus(
    session_id: str,
    request: Request,
    principal: Principal = Depends(require_scope("ai:read")),
) -> JSONResponse:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    window_id = ""
    kind = ""
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if isinstance(body, dict):
        window_id = str(body.get("window_id") or "")
        kind = str(body.get("kind") or "")
    try:
        meta = await sidecar_json(
            "POST",
            f"/v1/internal/sessions/{session_id}/focus",
            json_body={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "window_id": window_id,
                "kind": kind,
            },
        )
    except ToolError as exc:
        status = 404 if exc.code == "sandbox.session_not_found" else 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(meta, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return JSONResponse(
        content=_sandbox_public_meta(session_id, meta),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/v1/sandbox/sessions/{session_id}/hold")
async def sandbox_session_hold(
    session_id: str,
    request: Request,
    principal: Principal = Depends(require_scope("ai:read")),
) -> JSONResponse:
    """Takeover (#1230): hold=true locks the page for the teacher; false hands it back."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        body = await request.json()
    except ValueError:
        body = {}
    hold = bool(body.get("hold")) if isinstance(body, dict) else False
    try:
        meta = await sidecar_json(
            "POST",
            f"/v1/internal/sessions/{session_id}/hold",
            json_body={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "hold": hold,
            },
        )
    except ToolError as exc:
        status = {"sandbox.forbidden": 403, "sandbox.session_not_found": 404}.get(exc.code, 400)
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(meta, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return JSONResponse(
        content=_sandbox_public_meta(session_id, meta),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/v1/sandbox/sessions/{session_id}/input")
async def sandbox_session_input(
    session_id: str,
    request: Request,
    principal: Principal = Depends(require_scope("ai:read")),
) -> Response:
    """Forward click/type into the isolated browser. Never log the body."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    ctype = (request.headers.get("content-type") or "").lower()
    click_x = click_y = scroll_dy = view_w = view_h = None
    device_pixel_ratio = None
    key = drag = frame_ack = ""
    text = None
    password = False
    try:
        if "application/json" in ctype:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
            click_x = body.get("click_x")
            click_y = body.get("click_y")
            drag = str(body.get("drag") or "")
            if drag not in {"", "down", "move", "up"}:
                raise ValueError("drag")
            if body.get("scroll_dy") is not None:
                scroll_dy = int(body["scroll_dy"])
            key = str(body.get("key") or "")[:32]
            if body.get("viewport_width") and body.get("viewport_height"):
                view_w, view_h = int(body["viewport_width"]), int(body["viewport_height"])
                if body.get("device_pixel_ratio") is not None:
                    device_pixel_ratio = float(body["device_pixel_ratio"])
                    if not 0 < device_pixel_ratio <= 2:
                        raise ValueError("device_pixel_ratio")
            frame_ack = str(body.get("frame_ack") or "")
            secret = body.get("secret") or body.get("password")
            visible = body.get("text")
            if secret:
                text = str(secret)
                password = True
            elif visible:
                text = str(visible)
        else:
            form = await request.form()
            cx = form.get("click_x")
            cy = form.get("click_y")
            click_x = int(str(cx)) if cx not in {None, ""} else None
            click_y = int(str(cy)) if cy not in {None, ""} else None
            secret = form.get("secret")
            visible = form.get("text")
            if secret:
                text = str(secret)
                password = True
            elif visible:
                text = str(visible)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "tool.invalid_arguments", "message": "无法读取画面输入"},
        ) from exc
    try:
        applied = await sidecar_json(
            "POST",
            f"/v1/internal/sessions/{session_id}/input",
            json_body={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "click_x": click_x,
                "click_y": click_y,
                "text": text,
                "password": password,
                "field": "password" if password else "input",
                "scroll_dy": scroll_dy,
                "key": key,
                "viewport_width": view_w,
                "viewport_height": view_h,
                "device_pixel_ratio": device_pixel_ratio,
                "drag": drag,
                "frame_ack": frame_ack,
            },
        )
    except ToolError as exc:
        status = 404 if exc.code == "sandbox.session_not_found" else 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if frame_ack:
        return JSONResponse(content=applied, headers={"Cache-Control": "no-store"})
    if drag in {"down", "move"}:
        return JSONResponse(content={"ok": True, "drag": drag}, headers={"Cache-Control": "no-store"})
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in ctype or "application/json" in accept:
        meta = applied if isinstance(applied, dict) else {}
        # The live input reply only carries the page fields it refreshed.
        body = _sandbox_public_meta(session_id, meta) if meta.get("session_id") else meta
        body["clicked"] = bool(meta.get("clicked"))
        body["typed"] = bool(meta.get("typed"))
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})
    return HTMLResponse(
        status_code=303,
        headers={"Location": f"/v1/sandbox/sessions/{session_id}/view"},
        content="",
    )


@app.delete("/v1/sandbox/sessions/{session_id}")
async def destroy_sandbox_session(
    session_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
) -> dict:
    """Close Chromium/LibreOffice. Owner disk stays."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_persist import PERSIST_COPY
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        out = await sidecar_json(
            "POST",
            f"/v1/internal/sessions/{session_id}/destroy",
            json_body={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        )
    except ToolError as exc:
        if exc.code == "sandbox.forbidden":
            status = 403
        elif exc.code == "sandbox.session_not_found":
            status = 404
        else:
            status = 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(out, dict):
        out = {}
    return {
        "ok": True,
        "destroyed": True,
        "session_id": session_id,
        "persist": True,
        "human_copy": str(out.get("human_copy") or PERSIST_COPY),
    }


@app.get("/v1/sandbox/disk")
async def get_sandbox_disk(
    principal: Principal = Depends(require_scope("ai:read")),
) -> dict:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        out = await sidecar_json(
            "GET",
            "/v1/internal/disk",
            params={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
            },
        )
    except ToolError as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(out, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return out


class ClearSandboxDiskRequest(BaseModel):
    confirm: bool = False


@app.post("/v1/sandbox/disk/clear")
async def clear_sandbox_disk(
    body: ClearSandboxDiskRequest,
    principal: Principal = Depends(require_scope("ai:run")),
) -> dict:
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json

    try:
        out = await sidecar_json(
            "POST",
            "/v1/internal/disk/clear",
            json_body={
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "confirm": bool(body.confirm),
            },
        )
    except ToolError as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not isinstance(out, dict):
        raise HTTPException(status_code=502, detail={"code": "sandbox.unavailable"})
    return out


# ----- workspaces (managed boundary) -----


class CreateWorkspaceRequest(BaseModel):
    name: str
    note: str = ""
    kind: str = "managed"


@app.get("/v1/memory")
async def list_membership_memory(
    principal: Principal = Depends(require_scope("ai:read")),
) -> dict:
    from pico_orchestrator.true_pi.config import list_memory_files, persist_memory_dir

    root = persist_memory_dir(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
    )
    files = list_memory_files(root) if root is not None else []
    return {"files": files}


@app.delete("/v1/memory")
async def delete_membership_memory(
    name: str,
    principal: Principal = Depends(require_scope("ai:run")),
) -> dict:
    from pico_orchestrator.true_pi.config import delete_memory_file, persist_memory_dir

    root = persist_memory_dir(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
    )
    if root is None or not delete_memory_file(root, name):
        raise HTTPException(status_code=404, detail="memory file not found")
    return {"ok": True, "name": name}


@app.get("/v1/workspaces")
async def list_workspaces(
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from sqlalchemy import select

    q = await session.execute(
        select(WorkspaceRow)
        .where(
            WorkspaceRow.school_id == principal.school_id,
            WorkspaceRow.membership_id == principal.membership_id,
        )
        .order_by(WorkspaceRow.created_at.desc())
    )
    rows = list(q.scalars().all())
    return {
        "workspaces": [
            {
                "id": w.id,
                "name": w.name,
                "kind": w.kind,
                "note": w.note,
                "created_at": w.created_at.isoformat() if w.created_at else None,
            }
            for w in rows
        ]
    }


@app.post("/v1/workspaces")
async def create_workspace(
    body: CreateWorkspaceRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name required")
    row = WorkspaceRow(
        id=new_id(),
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        name=name[:256],
        kind=body.kind if body.kind in {"managed", "cloud"} else "managed",
        note=(body.note or "")[:512],
    )
    session.add(row)
    await session.commit()
    return {
        "workspace": {
            "id": row.id,
            "name": row.name,
            "kind": row.kind,
            "note": row.note,
        }
    }


@app.delete("/v1/workspaces/{workspace_id}")
async def delete_workspace(
    workspace_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await session.get(WorkspaceRow, workspace_id)
    if not row or row.school_id != principal.school_id or row.membership_id != principal.membership_id:
        raise HTTPException(status_code=404, detail="workspace not found")
    await session.delete(row)
    await session.commit()
    return {"ok": True}




# ----- automations (server scheduler) -----


class CreateAutomationRequest(BaseModel):
    name: str
    prompt: str
    schedule_kind: str = "periodic"  # periodic|interval|once
    schedule: dict | None = None
    workspace_id: str | None = None


def _auto_dict(a) -> dict:
    import json as _json
    return {
        "id": a.id,
        "name": a.name,
        "prompt": a.prompt,
        "schedule_kind": a.schedule_kind,
        "schedule": _json.loads(a.schedule_json or "{}"),
        "workspace_id": a.workspace_id,
        "enabled": bool(a.enabled),
        "last_run_at": a.last_run_at.isoformat() if a.last_run_at else None,
        "next_run_at": a.next_run_at.isoformat() if a.next_run_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


@app.get("/v1/automations")
async def list_automations(
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    rows = await automation_service.list_automations(session, principal)
    return {"automations": [_auto_dict(a) for a in rows]}


@app.post("/v1/automations")
async def create_automation(
    body: CreateAutomationRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    if not body.prompt.strip() and not body.name.strip():
        raise HTTPException(status_code=400, detail="name/prompt required")
    row = await automation_service.create_automation(
        session,
        principal,
        name=body.name.strip() or body.prompt.strip()[:40],
        prompt=body.prompt.strip() or body.name.strip(),
        schedule_kind=body.schedule_kind,
        schedule=body.schedule or {},
        workspace_id=body.workspace_id,
    )
    return {"automation": _auto_dict(row)}


@app.post("/v1/automations/{auto_id}/enable")
async def enable_automation(
    auto_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    row = await automation_service.set_enabled(session, principal, auto_id, True)
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    return {"automation": _auto_dict(row)}


@app.post("/v1/automations/{auto_id}/disable")
async def disable_automation(
    auto_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    row = await automation_service.set_enabled(session, principal, auto_id, False)
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    return {"automation": _auto_dict(row)}


@app.post("/v1/automations/{auto_id}/run")
async def run_automation_once(
    auto_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    result = await automation_service.run_once(session, principal, auto_id)
    if not result:
        raise HTTPException(status_code=404, detail="not found")
    automation, task, run = result
    return {
        "automation": _auto_dict(automation),
        "task": _task_dict(task),
        "run": _run_dict(run, seen_cutoff=await get_runs_seen_at_cutoff(session)),
    }


@app.delete("/v1/automations/{auto_id}")
async def delete_automation(
    auto_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app import automation_service

    ok = await automation_service.delete_automation(session, principal, auto_id)
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


# ----- tasks / runs / events -----


class CreateTaskRequest(BaseModel):
    title: str = ""
    prompt: str
    skill_id: str | None = None
    source: task_create.TaskSource = None
    upload_ids: list[str] = Field(default_factory=list)
    conversation_id: str | None = None
    task_id: UUID | None = None  # the caller's own number: sending it twice creates one task


def _task_dict(t) -> dict:
    return {
        "id": t.id,
        "school_id": t.school_id,
        "membership_id": t.membership_id,
        "title": t.title,
        "conversation_id": getattr(t, "conversation_id", None),
        "source": t.source,
        "workspace_id": getattr(t, "workspace_id", None),
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _run_dict(r, *, seen_cutoff: datetime | None = None) -> dict:
    from app.usage_ledger import public_run_usage_blob

    seen_at = run_seen.effective_seen_at(r, seen_cutoff)
    try:
        raw_usage = json.loads(r.token_usage_json or "{}")
    except json.JSONDecodeError:
        raw_usage = {}
    return {
        "id": r.id,
        "task_id": r.task_id,
        "request_message_id": r.request_message_id,
        "created_at": r.created_at.isoformat(),
        "status": r.status,
        "model": r.model,
        "prompt": r.prompt,
        "error": r.error,
        "cancel_requested": bool(r.cancel_requested),
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "ended_at": r.ended_at.isoformat() if r.ended_at else None,
        "seen_at": seen_at.isoformat() if seen_at else None,
        "token_usage": public_run_usage_blob(raw_usage if isinstance(raw_usage, dict) else {}),
    }


_REFRESH_EVENT_CODES = frozenset({"api.restart", "cancelled", "run.cancelled"})
_LEGACY_DEV_NOTE = "应一致"
_LEGACY_CANCELLED_TEXT = "云端任务已停止。需要结果时可点「重新运行」。"


def _event_dict(e: EventRow) -> dict:
    payload = e.payload
    if isinstance(payload, dict):
        if e.type in ("run.status", "run.error"):
            code = payload.get("code")
            user_msg = str(payload.get("user_message") or "")
            should_refresh = (
                (isinstance(code, str) and code in _REFRESH_EVENT_CODES)
                or (payload.get("status") == "cancelled" and "user_message" in payload)
                or (_LEGACY_DEV_NOTE in user_msg)
            )
            if should_refresh:
                from pico_orchestrator.user_errors import FILE_IN_RESULTS, user_message_for_error

                refresh_code = (
                    code
                    if isinstance(code, str) and code
                    else ("cancelled" if payload.get("status") == "cancelled" else None)
                )
                has_file = bool(payload.get("has_deliverable")) or (FILE_IN_RESULTS in user_msg)
                raw = payload.get("reason") or payload.get("error") or payload.get("message")
                payload = {
                    **payload,
                    "user_message": user_message_for_error(
                        str(raw) if raw else None,
                        code=refresh_code,
                        has_deliverable=has_file,
                    ),
                }
        elif e.type == "tool.result" and payload.get("ok") is False:
            code = payload.get("code")
            user_msg = str(payload.get("user_message") or "")
            if code in ("cancelled", "run.cancelled") or user_msg == _LEGACY_CANCELLED_TEXT:
                from pico_orchestrator.user_errors import user_message_for_error

                cancelled_text = user_message_for_error(None, code="cancelled")
                updated = {**payload, "user_message": cancelled_text}
                if payload.get("message") == payload.get("user_message"):
                    updated["message"] = cancelled_text
                payload = updated
    return {
        "id": e.id,
        "run_id": e.run_id,
        "seq": e.seq,
        "type": e.type,
        "payload": payload,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


@app.post("/v1/tasks")
async def create_task(
    body: CreateTaskRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not body.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt required")
    from app.usage_ledger import enforce_allowance

    task_id = str(body.task_id) if body.task_id else None
    # A resend starts no turn: it finds its task even after that task used up the allowance.
    made = await task_create.kept_task(session, principal, task_id) if task_id else None
    if made is None:
        # #1042: same allowance gate as chat; only at turn start.
        await enforce_allowance(session, principal)
        made = await task_create.create_task(
            session,
            principal,
            body.title,
            body.prompt.strip(),
            body.skill_id,
            body.source,
            body.upload_ids,
            conversation_id=body.conversation_id,
            task_id=task_id,
        )
    task, run = made
    cutoff = await get_runs_seen_at_cutoff(session)
    return {"task": _task_dict(task), "run": _run_dict(run, seen_cutoff=cutoff)}


@app.get("/v1/tasks")
async def tasks(
    conversation_id: str | None = None,
    source: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    before: str | None = None,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if source is not None and source not in run_service.ALLOWED_TASK_SOURCES:
        raise HTTPException(
            status_code=400,
            detail={"code": "task.invalid_source", "message": "source 只支持 mobile 或 sidebar"},
        )
    try:
        rows, has_more = await run_service.list_tasks_page(
            session,
            principal,
            conversation_id=conversation_id,
            source=source,
            limit=limit,
            before=before,
        )
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={"code": "task.invalid_cursor", "message": "无效的分页游标"},
        ) from None
    latest = await run_service.latest_runs_for_tasks(session, [t.id for t in rows])
    cutoff = await get_runs_seen_at_cutoff(session)
    failed_run_ids = [run.id for run in latest.values() if run.status == "failed"]
    succeeded_run_ids = [run.id for run in latest.values() if run.status == "succeeded"]
    codes = {}
    if failed_run_ids or succeeded_run_ids:
        status_codes = await session.execute(
            select(EventRow.run_id, func.json_extract(EventRow.payload_json, "$.code"))
            .where(
                EventRow.run_id.in_(failed_run_ids + succeeded_run_ids),
                EventRow.type == "run.status",
                or_(
                    EventRow.run_id.in_(succeeded_run_ids),
                    func.json_extract(EventRow.payload_json, "$.status") == "failed",
                ),
            )
            .order_by(EventRow.seq.desc())
        )
        for run_id, code in status_codes:
            codes.setdefault(run_id, code)
    out = []
    for task in rows:
        item = _task_dict(task)
        run = latest.get(task.id)
        if run is not None:
            # Compact summary for list UIs — no prompt body.
            # user_message: teacher list must not depend on client-side English mapping alone.
            from pico_orchestrator.user_errors import user_message_for_error

            user_msg = None
            if run.status == "failed" and run.error:
                user_msg = user_message_for_error(run.error)
            seen_at = run_seen.effective_seen_at(run, cutoff)
            item["latest_run"] = {
                "id": run.id,
                "status": run.status,
                "code": codes.get(run.id),
                "cancel_requested": bool(run.cancel_requested),
                "model": run.model,
                "error": run.error,
                "user_message": user_msg,
                "created_at": run.created_at.isoformat(),
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "ended_at": run.ended_at.isoformat() if run.ended_at else None,
                "seen_at": seen_at.isoformat() if seen_at else None,
            }
        else:
            item["latest_run"] = None
        out.append(item)
    return {
        "tasks": out,
        "has_more": has_more,
        "next_before": out[-1]["id"] if has_more and out else None,
    }


@app.get("/v1/tasks/{task_id}")
async def get_task(
    task_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    task = await run_service.get_task_for_principal(session, task_id, principal)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    arts = await run_service.list_artifacts_for_task(session, task_id)
    artifacts_out: list[dict] = []
    for a in arts:
        encoding = getattr(a, "content_encoding", None) or "utf8"
        byte_size = int(getattr(a, "byte_size", 0) or 0)
        sha = getattr(a, "content_sha256", None) or ""
        from app.artifact_store import artifact_inline_for_list

        inline_value = artifact_inline_for_list(
            encoding=encoding, inline=a.inline, byte_size=byte_size
        )
        if not byte_size and encoding == "utf8":
            byte_size = len((a.inline or "").encode("utf-8"))
        artifacts_out.append(
            {
                "id": a.id,
                "kind": a.kind,
                "title": a.title,
                "user_label": a.title,
                "inline": inline_value,
                "run_id": a.run_id,
                "content_encoding": encoding,
                "byte_size": byte_size,
                "content_sha256": sha,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "download_path": f"/v1/artifacts/{a.id}/content?download=true",
            }
        )
    return {
        "task": _task_dict(task),
        "artifacts": artifacts_out,
    }


@app.get("/v1/artifacts")
async def list_conversation_artifacts(
    conversation_id: str = "",
    mine: bool = False,
    folder_id: str | None = None,
    limit: int = Query(default=80, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    has_more = False
    if mine:
        fetched = await run_service.list_artifacts_for_principal(
            session, principal, limit=limit + 1, offset=offset, folder_id=folder_id
        )
        has_more = len(fetched) > limit
        arts = fetched[:limit]
    else:
        cid = str(conversation_id or "").strip()
        if not cid:
            raise HTTPException(status_code=400, detail={"code": "conversation_required", "message": "conversation_id required"})
        arts = await run_service.list_artifacts_for_conversation(session, principal, cid)
    artifacts_out = []
    for a in arts:
        encoding = getattr(a, "content_encoding", None) or "utf8"
        byte_size = int(getattr(a, "byte_size", 0) or 0)
        if not byte_size and encoding == "utf8":
            byte_size = len((a.inline or "").encode("utf-8"))
        artifacts_out.append(
            {
                "id": a.id,
                "title": a.title,
                "user_label": a.title,
                "kind": a.kind,
                "run_id": a.run_id,
                "byte_size": byte_size,
                "folder_id": getattr(a, "folder_id", "") or "",
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "download_path": f"/v1/artifacts/{a.id}/content?download=true",
            }
        )
    return {
        "count": len(arts),
        "has_more": has_more,
        "next_offset": (offset + len(arts)) if has_more else None,
        "artifacts": artifacts_out,
    }


@app.delete("/v1/artifacts")
async def clear_conversation_artifacts(
    conversation_id: str = "",
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail={"code": "conversation_required", "message": "conversation_id required"})
    deleted = await run_service.delete_artifacts_for_conversation(session, principal, cid)
    return {"ok": True, "deleted": deleted}


@app.get("/v1/artifacts/{artifact_id}/content")
async def get_artifact_content(
    artifact_id: str,
    download: bool = False,
    preview: bool = False,
    exp: int | None = None,
    sig: str | None = None,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> Response:
    from pico_orchestrator.artifact_types import DEFAULT_MIME_TYPES, EXTENSION_MEDIA_TYPES

    from app.artifact_store import decode_artifact_payload

    artifact = await run_service.get_artifact_for_principal(
        session,
        artifact_id,
        principal,
    )
    if artifact is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "artifact.not_found",
                "message": (
                    "找不到该产物。请用 GET /v1/artifacts/{id}/content"
                    "（可选 ?download=true）下载，不要用虚构的 /download 尾缀。"
                ),
                "user_message": "找不到该产物。请从任务结果区打开或下载；路径为 /v1/artifacts/{id}/content。",
                "correct_path": f"/v1/artifacts/{artifact_id}/content",
            },
        )

    filename = (artifact.title or f"{artifact.id}.txt").replace("\r", "").replace("\n", "")
    fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._") or "artifact.bin"
    disposition = "attachment" if download else "inline"
    ext = Path(filename).suffix.lower()
    guessed_media_type = (
        EXTENSION_MEDIA_TYPES.get(ext)
        or DEFAULT_MIME_TYPES.guess_type(filename)[0]
        or "application/octet-stream"
    )
    safe_inline_media_types = {
        "application/json",
        "image/bmp",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        "text/csv",
        "text/markdown",
        "text/plain",
        "text/html",
        "text/html; charset=utf-8",
    }
    encoding = getattr(artifact, "content_encoding", None) or "utf8"
    try:
        raw = decode_artifact_payload(artifact.inline, encoding)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="artifact payload corrupt") from exc

    if ext in {".html", ".htm"}:
        from app.html_ledger_serve import inline_html_ledger_images

        html_text = raw.decode("utf-8", errors="replace")
        html_text = await inline_html_ledger_images(
            html_text,
            session,
            school_id=principal.school_id,
            membership_id=principal.membership_id,
        )
        raw = html_text.encode("utf-8")

    # Fail-closed: never serve renamed text as legitimate Office packages.
    if ext in {".docx", ".pptx"}:
        from pico_orchestrator.artifact_types import is_valid_ooxml_package

        if not is_valid_ooxml_package(raw, ext):
            raise HTTPException(
                status_code=415,
                detail=(
                    f"产物不是合法的 {ext} OOXML 包（禁止改后缀文本冒充）。"
                    "请使用 sandbox_office_lib 重新生成。"
                ),
            )
    # HTML claimed but looks like a ZIP/binary package without text markup → reject as html
    if ext in {".html", ".htm"} and raw[:2] == b"PK":
        raise HTTPException(
            status_code=415,
            detail="产物不是合法 HTML（疑似二进制改后缀）。请使用 generate_html_document。",
        )

    # Security: non-download HTML must not be navigable as active content via API
    # unless this is an owner preview (?preview=1) with CSP sandbox.
    # Owner isolation already applied by get_artifact_for_principal (other accounts 404).
    extra_headers: dict[str, str] = {}
    office_preview_exts = {".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls"}
    if preview and ext in office_preview_exts and not download:
        from pico_orchestrator.office.convert import (
            LegacyOfficeConvertError,
            convert_legacy_office_bytes,
        )
        from pico_orchestrator.office.legacy import convert_target_from_name, looks_ooxml
        from pico_orchestrator.office.preview import preview_office_html

        preview_raw = raw
        preview_ext = ext
        if convert_target_from_name(filename) and not looks_ooxml(raw):
            try:
                preview_raw = await convert_legacy_office_bytes(filename, raw)
                preview_ext = convert_target_from_name(filename) or ext
            except LegacyOfficeConvertError as err:
                raise HTTPException(status_code=415, detail=err.message) from err
        try:
            html_doc = preview_office_html(preview_raw, preview_ext)
        except Exception as exc:
            raise HTTPException(
                status_code=415,
                detail="无法展开这份 Office 文件的内容框，请下载后用本地软件打开。",
            ) from exc
        extra_headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        extra_headers["X-Pico-Preview"] = "office-content-box"
        return Response(
            content=html_doc.encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'inline; filename="{fallback}.html"; '
                    f"filename*=UTF-8''{quote(filename)}.html"
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Pico-Content-Encoding": "utf8",
                "X-Pico-Content-SHA256": getattr(artifact, "content_sha256", None) or "",
                "X-Pico-Byte-Size": str(len(html_doc.encode("utf-8"))),
                **extra_headers,
            },
        )

    if ext in {".html", ".htm"} and not download:
        if preview:
            if sig:
                from pico_orchestrator.sandbox_s1 import verify_preview_sig

                err = verify_preview_sig(
                    artifact_id=artifact.id,
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                    run_id=getattr(artifact, "run_id", None),
                    exp=int(exp or 0),
                    sig=sig,
                )
                if err:
                    raise HTTPException(
                        status_code=404,
                        detail={"code": err, "message": "预览无效或已过期"},
                    )
            media_type = "text/html; charset=utf-8"
            extra_headers["Content-Security-Policy"] = (
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'; sandbox allow-scripts"
            )
        else:
            media_type = "text/plain; charset=utf-8"
    elif download or guessed_media_type in safe_inline_media_types:
        media_type = guessed_media_type
    else:
        media_type = "application/octet-stream"

    digest = getattr(artifact, "content_sha256", None) or ""
    return Response(
        content=raw,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'{disposition}; filename="{fallback}"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Pico-Content-Encoding": encoding,
            "X-Pico-Content-SHA256": digest,
            "X-Pico-Byte-Size": str(len(raw)),
            **extra_headers,
        },
    )




class RebindConversationRequest(BaseModel):
    from_conversation_id: str
    to_conversation_id: str


@app.post("/v1/tasks/rebind-conversation")
async def rebind_conversation(
    body: RebindConversationRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Map pending client convo id → real LibreChat conversation id."""
    src = (body.from_conversation_id or "").strip()[:128]
    dst = (body.to_conversation_id or "").strip()[:128]
    if not src or not dst or src == dst:
        raise HTTPException(status_code=400, detail="invalid conversation ids")
    if dst in {"new", "search"} or src in {"new", "search"}:
        raise HTTPException(status_code=400, detail="reserved conversation id")
    from sqlalchemy import select

    from app.db import TaskRow

    q = await session.execute(
        select(TaskRow).where(
            TaskRow.school_id == principal.school_id,
            TaskRow.membership_id == principal.membership_id,
            TaskRow.conversation_id == src,
        )
    )
    rows = list(q.scalars().all())
    for row in rows:
        row.conversation_id = dst
    await session.commit()
    return {"updated": len(rows), "from": src, "to": dst}


@app.get("/v1/tasks/{task_id}/runs")
async def list_task_runs(
    task_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    task = await run_service.get_task_for_principal(session, task_id, principal)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    runs = await run_service.list_runs_for_task(session, task_id)
    cutoff = await get_runs_seen_at_cutoff(session)
    return {"runs": [_run_dict(r, seen_cutoff=cutoff) for r in runs]}


@app.get("/v1/runs/{run_id}")
async def get_run(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    run = await run_service.get_run_for_principal(session, run_id, principal)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    return {"run": _run_dict(run, seen_cutoff=await get_runs_seen_at_cutoff(session))}


@app.post("/v1/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from pico_orchestrator.ask_user import cancel as cancel_ask
    from pico_orchestrator.user_errors import cancelled_status

    from app.db import append_event

    run = await run_service.get_run_for_principal(session, run_id, principal)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    try:
        result = await run_service.request_cancel(session, run)
    except ValueError:
        # Already succeeded/failed (not sticky cancelled). Never pretend cancel worked.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "run.already_terminal",
                "message": "该任务已结束，无法再停止。请刷新查看最终状态。",
                "user_message": "该任务已结束，无法再停止。请刷新查看最终状态。",
                "status": run.status,
            },
        ) from None
    # Event allocation may roll the session back on a concurrent seq collision,
    # expiring ORM attributes.  Snapshot the response before appending events so
    # cancellation still returns its durable terminal state.
    run_payload = _run_dict(result.run, seen_cutoff=await get_runs_seen_at_cutoff(session))
    cancelled_run_id = run_payload["id"]
    # The stream must see the committed stop before its parked Future wakes.
    cancel_ask(cancelled_run_id)
    cancel_at = time.time()
    if result.request_recorded:
        await append_event(
            session, cancelled_run_id, "run.cancel_requested", {"at": cancel_at}
        )
    if result.status_changed:
        await append_event(
            session,
            cancelled_run_id,
            "run.status",
            cancelled_status(),
        )
    # Sticky cancelled: first cancel and idempotent re-cancel both return 200 + cancelled.
    return {"run": run_payload, "cancel": "ok"}


@app.post("/v1/tasks/{task_id}/cancel-active")
async def cancel_task_active_runs(
    task_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from pico_orchestrator.ask_user import cancel as cancel_ask
    from pico_orchestrator.user_errors import cancelled_status

    from app.db import append_event

    task = await run_service.get_task_for_principal(session, task_id, principal)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    results = await run_service.cancel_active_runs_for_task(session, task_id)
    cutoff = await get_runs_seen_at_cutoff(session)
    runs = []
    for result in results:
        # See cancel_run: append_event can expire ORM state after a SQLite
        # sequence collision, so never serialize result.run after event writes.
        run_payload = _run_dict(result.run, seen_cutoff=cutoff)
        cancelled_run_id = run_payload["id"]
        cancel_ask(cancelled_run_id)
        if result.request_recorded:
            cancel_at = time.time()
            await append_event(
                session,
                cancelled_run_id,
                "run.cancel_requested",
                {"source": "task_cancel", "at": cancel_at},
            )
        if result.status_changed:
            await append_event(
                session,
                cancelled_run_id,
                "run.status",
                cancelled_status(),
            )
        runs.append(run_payload)
    return {"runs": runs, "cancelled": len(runs)}


class AskAnswerBody(BaseModel):
    event_id: str | None = None
    answer: str = Field(min_length=1, max_length=400)


@app.post("/v1/runs/{run_id}/ask-answer")
async def answer_ask_user(
    run_id: str,
    body: AskAnswerBody,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from pico_orchestrator import ask_user

    run = await run_service.get_run_for_principal(session, run_id, principal)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    if run.status in ("succeeded", "failed", "cancelled"):
        raise HTTPException(status_code=409, detail="任务已结束，请在对话里直接说")
    answer = body.answer.strip()
    if not answer:
        raise HTTPException(status_code=409, detail="no pending question")

    def ensure_allowed(q_info: dict | None) -> None:
        if q_info is not None and q_info.get("free_text") is False:
            options = q_info.get("options") or []
            if answer not in options:
                raise HTTPException(status_code=422, detail="这一问只能从选项里选")

    def answer_waiting(q_info: dict | None) -> dict:
        ensure_allowed(q_info)
        if not ask_user.answer(run_id, answer):
            raise HTTPException(status_code=409, detail="这问已经答过了")
        return {"ok": True, "run_id": run_id}

    async def current_question():
        events = await run_service.list_events(session, run_id)
        for begin, end in ask_user.questions(events):
            if body.event_id is not None and body.event_id != begin.id:
                raise HTTPException(status_code=409, detail="这问已经答过了")
            if end is not None and end.get("pending") is not True:
                raise HTTPException(status_code=409, detail="这问已经答过了")
            return begin, end
        raise HTTPException(status_code=409, detail="no pending question")

    waiting = ask_user.pending(run_id)
    if waiting is not None:
        # Older mobile clients submit only the answer.
        if body.event_id is None:
            return answer_waiting(waiting)
        # Never hold the receipt lock across a live lookup. If the wait expires
        # during the read, join the timeout writer below and recheck the same ID.
        _, end = await current_question()
        if waiting is ask_user.pending(run_id) and end is None:
            return answer_waiting(waiting)

    async with ask_user.late_sink(run_id) as send:
        begin, end = await current_question()
        if ask_user.pending(run_id) is None and end and send is not None:
            ensure_allowed(begin.payload)
            await send(begin, answer)
            return {"ok": True, "run_id": run_id, "late": True}
    raise HTTPException(status_code=409, detail="no pending question")


class PageActionResult(BaseModel):
    idempotency_key: str
    done: bool
    # One screen of the page (9000 chars at most on the edu side) plus what the page says about it.
    text: str = Field(default="", max_length=16_000)


class PageResultBody(BaseModel):
    action_id: str
    results: list[PageActionResult] = Field(min_length=1, max_length=200)
    image_png_base64: str | None = Field(default=None, max_length=4_000_000)


@app.post("/v1/runs/{run_id}/page-result")
async def answer_page_action(
    run_id: str,
    body: PageResultBody,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The teacher's open page says what its ``pico_page_action`` really did."""
    from pico_orchestrator import page_results

    if not await run_service.get_run_for_principal(session, run_id, principal):
        raise HTTPException(status_code=404, detail="run not found")
    if not page_results.answer(run_id, body.action_id, body.model_dump()):
        raise HTTPException(status_code=409, detail="这一步已经不等结果了")
    return {"ok": True, "run_id": run_id}


@app.post("/v1/runs/{run_id}/retry")
async def retry_run(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    source_run = await run_service.get_run_for_principal(session, run_id, principal)
    if not source_run:
        raise HTTPException(status_code=404, detail="run not found")
    from app.usage_ledger import enforce_allowance

    async def existing_retry() -> RunRow | None:
        requested = await session.scalar(
            select(EventRow.payload_json)
            .where(EventRow.run_id == run_id, EventRow.type == "run.retry_requested")
            .order_by(EventRow.seq.desc()).limit(1)
        )
        if requested is None:
            return None
        return await session.get(RunRow, json.loads(requested)["retry_run_id"])

    retry = await existing_retry()
    if retry is None:
        # A proxy may wait on the school. Keep that wait outside the SQLite write lock.
        await enforce_allowance(session, principal)
        await lock_sqlite_writer(session)
        await session.refresh(source_run, with_for_update=True)
        retry = await existing_retry()
    if retry is None:
        try:
            retry = await run_service.retry_failed_run(session, source_run)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await run_service.start_run_background(retry.id, principal)
    return {
        "run": _run_dict(retry, seen_cutoff=await get_runs_seen_at_cutoff(session)),
        "retried_from_run_id": source_run.id,
    }


class DurableJobRequest(BaseModel):
    """Start a server-owned staged durable job (package B)."""

    wall_seconds: int = Field(default=1800, ge=5, le=3600)
    stages: int | None = Field(default=None, ge=2, le=120)
    title: str | None = None
    conversation_id: str | None = None


@app.post("/v1/durable-jobs")
async def create_durable_job(
    body: DurableJobRequest,
    principal: Principal = Depends(require_scope("ai:run")),
) -> dict:
    """Create a durable staged job that continues after client disconnect.

    Gold path: wall_seconds>=1800 with checkpoints. Not a substitute for HA.
    """
    from app.durable_job import start_durable_job

    try:
        info = await start_durable_job(
            principal=principal,
            wall_seconds=body.wall_seconds,
            stages=body.stages,
            title=body.title,
            conversation_id=body.conversation_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job": info, "policy": "detach_on_disconnect_default"}


@app.post("/v1/runs/{run_id}/continue-durable")
async def continue_durable_run(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Continue a terminal durable_job from its last checkpoint stage."""
    from app.durable_job import start_durable_job

    source = await run_service.get_run_for_principal(session, run_id, principal)
    if not source:
        raise HTTPException(status_code=404, detail="run not found")
    try:
        info = await start_durable_job(
            principal=principal,
            wall_seconds=1800,
            resume_from_run_id=source.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job": info, "continued_from_run_id": source.id}


@app.get("/v1/runs/{run_id}/events")
async def run_events(
    run_id: str,
    after_seq: int = Query(default=0, ge=0),
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    run = await run_service.get_run_for_principal(session, run_id, principal)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    events = await run_service.list_events(session, run_id, after_seq=after_seq)
    # server_now (#1967): lets the task bar's elapsed-time walk clock-correct
    # instead of trusting the teacher's own machine clock.
    return {"events": [_event_dict(e) for e in events], "server_now": _utcnow().isoformat()}


@app.get("/v1/runs/{run_id}/stream")
async def stream_run(
    run_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
):
    run = await run_service.get_run_for_principal(session, run_id, principal)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    start_seq = after_seq
    raw_eid = (last_event_id or "").strip()
    if raw_eid.isascii() and raw_eid.isdigit():
        start_seq = max(start_seq, int(raw_eid))

    async def gen():
        last_seq = start_seq
        terminal = {"succeeded", "failed", "cancelled"}
        while True:
            if await request.is_disconnected():
                break
            from app.db import session_factory

            factory = session_factory()
            async with factory() as s:
                r = await s.get(RunRow, run_id)
                events = await run_service.list_events(s, run_id, after_seq=last_seq)
                for e in events:
                    if e.seq > last_seq:
                        last_seq = e.seq
                        yield {
                            "id": str(e.seq),
                            "event": e.type,
                            "data": json.dumps(_event_dict(e), ensure_ascii=False),
                        }
                status = r.status if r else "failed"
            if status in terminal:
                # End even when zero events (failed before emit) — avoid infinite poll.
                yield {
                    "event": "stream.end",
                    "data": json.dumps({"status": status}),
                }
                break
            await asyncio.sleep(0.25)

    return EventSourceResponse(gen())


# ----- changes (S7) -----


class ChangeCreateRequest(BaseModel):
    title: str
    summary: str
    payload: dict = Field(default_factory=dict)
    task_id: str | None = None
    run_id: str | None = None


def _change_dict(row) -> dict:
    return {
        "id": row.id,
        "task_id": row.task_id,
        "run_id": row.run_id,
        "title": row.title,
        "summary": row.summary,
        "payload": json.loads(row.payload_json or "{}"),
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "confirmed_by": row.confirmed_by,
        "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "audit": json.loads(row.audit_json or "[]"),
    }


@app.post("/v1/changes")
async def create_change(
    body: ChangeCreateRequest,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        row = await run_service.create_change(
            session,
            principal,
            title=body.title,
            summary=body.summary,
            payload=body.payload,
            task_id=body.task_id,
            run_id=body.run_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="task or run not found") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"change": _change_dict(row)}


@app.get("/v1/changes")
async def changes(
    task_id: str | None = None,
    status: str | None = None,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if status and status not in {"proposed", "confirmed", "rejected"}:
        raise HTTPException(status_code=400, detail="invalid change status")
    rows = await run_service.list_changes(
        session,
        principal,
        task_id=task_id,
        status=status,
    )
    return {"changes": [_change_dict(row) for row in rows]}


@app.get("/v1/changes/{change_id}")
async def get_change(
    change_id: str,
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await run_service.get_change_for_principal(session, principal, change_id)
    if row is None:
        raise HTTPException(status_code=404, detail="change not found")
    return {"change": _change_dict(row)}


@app.post("/v1/changes/{change_id}/confirm")
async def confirm_change(
    change_id: str,
    principal: Principal = Depends(require_any_scope("ai:confirm", "ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        row = await run_service.confirm_change(session, principal, change_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="change not found") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    change = _change_dict(row)
    change["note"] = "Audit only — no school business write in Phase 1"
    return {"change": change}


@app.post("/v1/changes/{change_id}/reject")
async def reject_change(
    change_id: str,
    principal: Principal = Depends(require_any_scope("ai:confirm", "ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        row = await run_service.reject_change(session, principal, change_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="change not found") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    change = _change_dict(row)
    change["note"] = "Rejected — no school business write"
    return {"change": change}


# ----- demos -----


@app.post("/v1/demo/cross-school-deny")
async def demo_cross_school(
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await run_service.demo_cross_school_deny(session, principal)


# ----- Phase 3 edu hooks -----


class EduChangeStatusIn(BaseModel):
    pico_change_id: str
    edu_review_id: str = ""
    status: str  # committed | rejected
    detail: dict = Field(default_factory=dict)


@app.post("/v1/hooks/edu/change-status")
async def edu_change_status(
    body: EduChangeStatusIn,
    session: AsyncSession = Depends(get_session),
    _: bool = Depends(require_service_token),
) -> dict:
    """edu → Pico callback after Review/Commit (no school write in Pico)."""
    from app.db import AuditRow, ChangeProposalRow, new_id

    if body.status not in {"committed", "rejected"}:
        raise HTTPException(status_code=400, detail="status must be committed|rejected")
    row = await session.get(ChangeProposalRow, body.pico_change_id)
    if row is None:
        raise HTTPException(status_code=404, detail="change not found")
    history = json.loads(row.audit_json or "[]")
    history.append(
        {
            "action": f"edu_{body.status}",
            "edu_review_id": body.edu_review_id,
            "detail": body.detail,
        }
    )
    row.audit_json = json.dumps(history, ensure_ascii=False)
    if body.status == "rejected" and row.status == "confirmed":
        row.status = "rejected"
    session.add(
        AuditRow(
            id=new_id(),
            school_id=row.school_id,
            membership_id=row.membership_id,
            action=f"change.edu_{body.status}",
            subject_type="change_proposal",
            subject_id=row.id,
            detail_json=json.dumps(
                {"edu_review_id": body.edu_review_id, "detail": body.detail},
                ensure_ascii=False,
            ),
        )
    )
    await session.commit()
    return {"ok": True, "pico_change_id": row.id, "status": row.status}


@app.get("/v1/meta/phase3")
async def phase3_meta(settings: Settings = Depends(get_settings)) -> dict:
    return {
        "edu_mode": settings.pico_edu_mode,
        "edu_base_configured": bool(settings.pico_edu_base_url),
        "edu_issuer_configured": bool(
            settings.pico_edu_iss
            and (settings.pico_edu_jwt_secret or settings.pico_edu_jwt_public_key_pem)
        ),
        "auth_issuer_mode": settings.auth_issuer_mode,
        "accept_test_issuer": settings.pico_accept_test_issuer,
        "handoff_enabled": settings.pico_edu_handoff_enabled,
        "hook_token_configured": bool(settings.pico_hook_service_token),
    }
