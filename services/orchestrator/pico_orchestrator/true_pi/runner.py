"""True Pi inside a pi-runner workspace container (card #1093).

Thin adapter: the same Pi RPC JSONL as ``SubprocessTransport``, but the
process lives in a gVisor box started by ``services/pi_runner`` and the
stdio travels over one WebSocket. Pi builtins (read/write/edit/bash) are
on inside the box; the host never runs model commands.

The box holds no long-lived secret. It gets two per-run tokens: one for
the model (``OPENAI_API_KEY``) and one for Pico gateway tools. Both only
work through pico-api ``/internal/ws-proxy`` while this run is alive.

Enable with ``PICO_RUNNER_URL`` (+ ``PICO_RUNNER_TOKEN``,
``PICO_RUNNER_PROXY_URL``). Unset = legacy in-process spawn (rollback).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from pico_orchestrator import upstream
from pico_orchestrator.llm_file_pass import api_port
from pico_orchestrator.true_pi.client import (
    PI_AGENT_HOME_ENV,
    PI_MODELS_JSON,
    SubprocessTransport,
    TruePiClientError,
    official_compaction_settings,
)

logger = logging.getLogger(__name__)

RUNNER_URL_ENV = "PICO_RUNNER_URL"
RUNNER_TOKEN_ENV = "PICO_RUNNER_TOKEN"
RUNNER_PROXY_URL_ENV = "PICO_RUNNER_PROXY_URL"
# How long a run may wait in the runner's line (match the runner's own
# PICO_RUNNER_QUEUE_WAIT_S; the runner gives up first and says why).
RUNNER_QUEUE_WAIT_ENV = "PICO_RUNNER_QUEUE_WAIT_S"
# The runner says "still queued" at least this often; silence longer = dead.
RUNNER_FRAME_TIMEOUT_S = 60.0
RUNNER_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=30.0)
RUNNER_OUTPUTS_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=30.0)


@dataclass(frozen=True)
class _ScopedHttpClient:
    client: httpx.AsyncClient
    loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop]
    task_ref: weakref.ReferenceType[asyncio.Task[Any]] | None = None
    owner_key: str | None = None


_SCOPED_HTTP_CLIENT: ContextVar[_ScopedHttpClient | None] = ContextVar(
    "pico_runner_http_client", default=None
)


def _workspace_owner_key(kind: str, key: WorkspaceKey | str) -> str:
    return f"{kind}:{key if isinstance(key, str) else key.path()}"


def _can_reuse_scoped_client(
    current: _ScopedHttpClient | None,
    loop: asyncio.AbstractEventLoop,
    task: asyncio.Task[Any] | None,
    owner_key: str | None,
) -> bool:
    if current is None or current.client.is_closed or current.loop_ref() is not loop:
        return False
    if task is None or current.task_ref is None or current.task_ref() is not task:
        return False
    return current.owner_key == owner_key


@contextlib.asynccontextmanager
async def runner_http_client_scope(
    *, owner_key: str | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Own one pooled httpx.AsyncClient for the active task, batch and running loop."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    current = _SCOPED_HTTP_CLIENT.get()
    if _can_reuse_scoped_client(current, loop, task, owner_key):
        assert current is not None
        yield current.client
        return
    client = httpx.AsyncClient(timeout=RUNNER_HTTP_TIMEOUT, trust_env=False)
    scoped = _ScopedHttpClient(
        client=client,
        loop_ref=weakref.ref(loop),
        task_ref=weakref.ref(task) if task is not None else None,
        owner_key=owner_key,
    )
    token = _SCOPED_HTTP_CLIENT.set(scoped)
    try:
        yield client
    finally:
        _SCOPED_HTTP_CLIENT.reset(token)
        if not client.is_closed:
            await client.aclose()


@contextlib.asynccontextmanager
async def _runner_http_client(
    *, owner_key: str | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Reuse the active scoped client for this task/batch/loop, or open a transient one."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    current = _SCOPED_HTTP_CLIENT.get()
    if _can_reuse_scoped_client(current, loop, task, owner_key):
        assert current is not None
        yield current.client
        return
    async with httpx.AsyncClient(timeout=RUNNER_HTTP_TIMEOUT, trust_env=False) as client:
        yield client


# Why a box run ended early, when the runner said so (pico#1595).
BOX_KILLED_CODE = "runner.box_killed"
RESTART_CODE = "runner.restart"
RUNNER_ERROR_CODE = "runner.error"
# ``docker run`` exits 128+9 when the box got SIGKILL (OOM killer or docker kill).
_BOX_KILLED_EXIT = 137
# WebSocket close code uvicorn sends to every open session when it shuts down.
_SERVICE_RESTART = 1012

WS_ROOT = "/workspace"
WS_AGENT = f"{WS_ROOT}/.pico/agent"
WS_SESSION = f"{WS_ROOT}/.pico/session"
WS_MEMORY = "/memory"
# Where the workspace image keeps services/true_pi_bridge.
WS_BRIDGE = "/opt/pico/true_pi_bridge"

WORKSPACE_SYSTEM = """## Workspace

You have an isolated Linux workspace at `/workspace` with read / write / edit / bash. Python (python-docx, openpyxl, python-pptx, pandas, matplotlib), LibreOffice (`soffice`), `pip install` and the internet work.
- Files the teacher attached in this conversation are in `/workspace/attachments/`.
- Files for the teacher go in `/workspace/outputs/`; only those are delivered. Scratch files go elsewhere (e.g. `/workspace/work/`).
- Keep each tool call under about 150 lines: nothing reaches the teacher until a call's arguments are complete. For a long document, write the content as several data files, then run a short build script.
- `read` on a .png / .jpg shows you the picture.
- Teachers sign and hand in these files. A file says something was done, checked or agreed only when the teacher, an attachment or a query says so; otherwise that spot stays blank for the teacher, and your reply names it.
- The workspace persists across turns of this conversation.
"""

# pico#1296 hard cap, enforced in the box by true_pi_bridge/look-cap.ts (same rule
# as EventMapState.look_call): past 8 pictures, or a 3rd round of looks, `read`
# returns LOOK_CAP_TEXT, and Pico steers once with LOOK_CAP_STEER.
LOOK_MAX_PICTURES = 8
LOOK_MAX_ROUNDS = 2
LOOK_CAP_TEXT = "看图额度用完。"
LOOK_CAP_STEER = "不再看，直接交；没改好的地方跟老师说清楚。"
_VISUAL_EXT = re.compile(r"\.(docx|pptx|xlsx|pdf|html?|png|jpe?g|svg)\b", re.IGNORECASE)
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_FILE_TOOLS = frozenset({"write", "edit", "bash"})


def visual_output_call(tool: str, args: Mapping[str, Any]) -> bool:
    """A builtin call that writes (or builds a script that writes) a file the teacher looks at.

    Text match on the call's own arguments: a write/edit/bash that names
    ``outputs`` and a document / page / picture extension. Thin by design: a
    miss only skips the reminder, a false hit costs one look.
    """
    if tool not in _FILE_TOOLS:
        return False
    text = " ".join(str(v) for v in args.values() if isinstance(v, str))
    return "outputs" in text and bool(_VISUAL_EXT.search(text))


def look_read_call(tool: str, args: Mapping[str, Any]) -> bool:
    """The model opened a picture of its own work (not a teacher attachment)."""
    if tool != "read":
        return False
    path = str(args.get("path") or args.get("file_path") or "")
    return path.lower().endswith(_IMAGE_EXT) and "/attachments/" not in path


_INLINE_WRITE_RE = re.compile(
    r"\bwriteFile(?:Sync)?\s*\(|\bwrite_(?:text|bytes)\s*\("
    r"|\bopen\s*\((?:'[^']*'|\"[^\"]*\"|\([^)]*\)|[^;()'\"])*(?:,\s*|\bmode\s*=\s*)\\?['\"][rbt]*[wax+][rwxabt+]*\\?['\"]"
    r"|\.\s*open\s*\(\s*(?:mode\s*=\s*)?\\?['\"][rbt]*[wax+][rwxabt+]*\\?['\"]|\.(?:save(?:fig)?|to_excel|to_csv|to_html)\s*\("
)
_HEREDOC_OP_RE = re.compile(
    r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([A-Za-z0-9_.-]+)|([A-Za-z0-9_.-]+))"
)
_STDOUT_REDIR_RE = re.compile(
    r"(?:(?:^|[\s;|&(])(?:1|&)|(?:^|[^0-9<>&]))(?:>>|>\||>(?![>|]))"
    r"(?!&(?:[0-9]+|-)(?:$|[\s;|&)]))(?!\s*/dev/null(?:$|[\s;|&)]))\s*(?=[^\s;|&)])"
)
_HARMLESS_REDIR_RE = re.compile(r"[0-9&]*>>?\|?(?:&(?:[0-9]+|-)|\s*[^\s;|&)]+)|<+\s*[^\s;|&)]+")
_CMD_SPLIT_RE = re.compile(r"&&|\|\||;|\||\n|\$\(|\(|`|(?<![>&])&(?![>&])")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHORT_I_RE = re.compile(r"^-[A-Za-z]*i")
_INTERP_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|node(?:js)?)$")
_PLACEHOLDER_RE = re.compile(r"__[QH](\d+)__")


def _strip_shell_payload(command: str) -> tuple[str, list[str]]:
    """Replace heredoc bodies and quoted strings with placeholders and return them."""
    out, cur, payloads, pending, quote, qbuf = [], [], [], [], "", []
    for line in command.replace("\r\n", "\n").split("\n"):
        if not quote and pending:
            delim, strip_tabs, hid = pending[0]
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                pending.pop(0)
            else:
                payloads[hid] += line + "\n"
            continue
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            if quote:
                if quote == '"' and ch == "\\" and i + 1 < n:
                    qbuf.append(line[i + 1])
                    i += 2
                elif ch == quote:
                    text = "".join(qbuf)
                    cur.append("/dev/null" if text == "/dev/null" else f"__Q{len(payloads)}__")
                    if text != "/dev/null":
                        payloads.append(text)
                    quote, qbuf, i = "", [], i + 1
                else:
                    qbuf.append(ch)
                    i += 1
            elif ch == "\\" and i + 1 < n:
                cur.append("_")
                i += 2
            elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
                break
            elif ch in "'\"":
                quote, qbuf, i = ch, [], i + 1
            elif line[i : i + 2] == "<<" and line[i : i + 3] != "<<<" and (m := _HEREDOC_OP_RE.match(line, i)):
                hid = len(payloads)
                payloads.append("")
                pending.append((m.group(2) or m.group(3) or m.group(4) or m.group(5) or "", bool(m.group(1)), hid))
                cur.append(f" __H{hid}__ ")
                i = m.end()
            else:
                cur.append(ch)
                i += 1
        if quote:
            qbuf.append("\n")
        else:
            out.append("".join(cur))
            cur = []
    return "\n".join(out + (["".join(cur)] if cur else [])), payloads


def bash_writes_file(command: str) -> bool:
    """True when a bash command writes or modifies a file (mirror of look-cap.ts)."""
    if not command or not command.strip():
        return False
    stripped, payloads = _strip_shell_payload(command)
    if _STDOUT_REDIR_RE.search(stripped):
        return True
    for seg in _CMD_SPLIT_RE.split(_HARMLESS_REDIR_RE.sub(" ", stripped)):
        tokens = seg.split()
        idx = 0
        while idx < len(tokens) and (_ENV_ASSIGN_RE.match(tokens[idx]) or tokens[idx] in {"command", "env"}):
            idx += 1
        if idx >= len(tokens):
            continue
        cmd, args = tokens[idx].rsplit("/", 1)[-1], tokens[idx + 1 :]
        if cmd in {"cp", "mv", "patch"}:
            return True
        if _INTERP_RE.match(cmd) and (
            "__H" in seg
            or (cmd.startswith("python") and any(a == "-c" or a.startswith("-c__Q") for a in args))
            or (cmd.startswith("node") and any(a in {"-e", "-p", "-pe", "-ep", "--eval", "--print"} or a.startswith(("-e__Q", "-p__Q", "--eval=", "--print=")) for a in args))
        ) and _INLINE_WRITE_RE.search(_PLACEHOLDER_RE.sub(lambda m: payloads[int(m.group(1))], seg)):
            return True
        elif cmd in {"sed", "perl"}:
            opts = args[: args.index("--")] if "--" in args else args
            if any(_SHORT_I_RE.match(a) or (cmd == "sed" and (a == "--in-place" or a.startswith("--in-place="))) for a in opts):
                return True
        elif cmd == "tee":
            dd = args.index("--") if "--" in args else len(args)
            targets = [a for a in args[:dd] if not (a.startswith("-") and len(a) > 1)] + args[dd + 1 :]
            if any(a not in {"/dev/null", "-"} for a in targets):
                return True
        elif cmd == "dd" and any(a.startswith("of=") and a != "of=/dev/null" for a in args):
            return True
    return False


# Gateway tools the workspace makes redundant (same job, done in the box).
BOX_HIDDEN_TOOLS = frozenset({"sandbox_office_lib", "workspace_write_file"})
# Never a teacher deliverable. Scripts are: coding sits beside office (v3.1),
# and a teacher who asked for a program must get it (#1090 LC1).
NOT_DELIVERABLE_EXT = frozenset({".pyc", ".log", ".tmp", ".lock"})

# --- conversation attachments for the box ---------------------------------
# openai_compat knows the conversation's uploads (any type); the runtime only
# knows the run. Keyed by (membership, conversation); popped by the run.
_CONV_FILES: dict[tuple[str, str], list[tuple[str, bytes]]] = {}


def remember_conversation_files(membership_id: str, conversation_id: str, files: list[tuple[str, bytes]]) -> None:
    key = (str(membership_id or ""), str(conversation_id or ""))
    if files:
        _CONV_FILES[key] = list(files)
    else:
        _CONV_FILES.pop(key, None)


def take_conversation_files(membership_id: str, conversation_id: str | None) -> list[tuple[str, bytes]]:
    return _CONV_FILES.pop((str(membership_id or ""), str(conversation_id or "")), [])


def has_conversation_files(membership_id: str, conversation_id: str | None) -> bool:
    return bool(_CONV_FILES.get((str(membership_id or ""), str(conversation_id or ""))))


_CONV_WORKSPACES: set[Path] = set()


def _workspace_marker(school_id: str, membership_id: str, conversation_id: str | None) -> Path | None:
    from pico_orchestrator.true_pi.config import session_root

    if not (school_id.strip() and membership_id.strip() and conversation_id):
        return None
    key = WorkspaceKey.for_run(
        school_id=school_id, membership_id=membership_id, conversation_id=conversation_id, run_id=""
    )
    return session_root() / "_workspaces" / key.path() / "entered"


def remember_workspace(school_id: str, membership_id: str, conversation_id: str | None) -> None:
    marker = _workspace_marker(school_id, membership_id, conversation_id)
    if marker is not None:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        _CONV_WORKSPACES.add(marker)


def has_workspace(school_id: str, membership_id: str, conversation_id: str | None) -> bool:
    marker = _workspace_marker(school_id, membership_id, conversation_id)
    if marker is None:
        return False
    if marker in _CONV_WORKSPACES:
        return True
    if marker.is_file():
        _CONV_WORKSPACES.add(marker)
        return True
    return False


def runner_enabled(membership_id: str | None = None) -> bool:
    """Runner armed, and (if ``PICO_RUNNER_MEMBERSHIPS`` is set) this member is in it.

    The allowlist is only for staged rollout; empty = everyone.
    """
    if not os.environ.get(RUNNER_URL_ENV, "").strip():
        return False
    raw = os.environ.get("PICO_RUNNER_MEMBERSHIPS", "").strip()
    if not raw:
        return True
    allowed = {m.strip() for m in raw.split(",") if m.strip()}
    return str(membership_id or "") in allowed


def runner_url() -> str:
    return os.environ.get(RUNNER_URL_ENV, "").strip().rstrip("/")


def runner_token() -> str:
    return os.environ.get(RUNNER_TOKEN_ENV, "").strip()


def runner_proxy_url() -> str:
    return os.environ.get(RUNNER_PROXY_URL_ENV, "http://172.30.250.1:18791").strip().rstrip("/")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _h(value: str, *, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class WorkspaceKey:
    school: str
    member: str
    conv: str

    @classmethod
    def for_run(
        cls, *, school_id: str, membership_id: str, conversation_id: str | None, run_id: str
    ) -> WorkspaceKey:
        # Tenant fail-closed: no shared "none" workspace for missing ids.
        if not str(school_id or "").strip() or not str(membership_id or "").strip():
            raise TruePiClientError("workspace needs school and membership")
        # One workspace per conversation; a chat without a conversation id
        # gets a throwaway workspace per run.
        conv = conversation_id or f"run:{run_id}"
        return cls(
            school=_h(school_id, salt="school"),
            member=_h(membership_id, salt="member"),
            conv=_h(conv, salt="conv"),
        )

    def path(self) -> str:
        return f"{self.school}/{self.member}/{self.conv}"

    def as_dict(self) -> dict[str, str]:
        return {"school": self.school, "member": self.member, "conv": self.conv}


# --- per-run proxy registry (pico-api /internal/ws-proxy reads it) ----------


@dataclass
class ProxyEntry:
    run_id: str
    llm_token: str
    llm_upstream: str
    llm_key: str
    tool_url: str
    tool_token: str
    model: str = ""
    # Hashed teacher (their upstream slots) and this conversation's session (pico#1344).
    member: str = ""
    session: str = ""
    # Concurrent model calls one box may hold open through the proxy.
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    workspace_key: WorkspaceKey | None = None
    # Tells the box's runner a password was typed into a page (edu-core#11313).
    mask: Callable[[set[str]], Awaitable[None]] | None = None


_REGISTRY: dict[str, ProxyEntry] = {}


def register_proxy(entry: ProxyEntry) -> None:
    _REGISTRY[entry.run_id] = entry


def unregister_proxy(run_id: str) -> None:
    _REGISTRY.pop(run_id, None)


def proxy_entry(run_id: str | None) -> ProxyEntry | None:
    return _REGISTRY.get(run_id) if run_id is not None else None


async def mask_box_session(run_id: str, values: set[str]) -> None:
    """If this run is in a box, its runner masks ``values`` in the session once the box ends."""
    entry = proxy_entry(run_id)
    if entry is not None and entry.mask is not None:
        await entry.mask(values)


# --- transport ---------------------------------------------------------------


def _container_ext_path(path: Path) -> str:
    """Map a host services/true_pi_bridge/... path to the image copy."""
    parts = path.resolve().parts
    if "true_pi_bridge" in parts:
        idx = parts.index("true_pi_bridge")
        return "/".join([WS_BRIDGE, *parts[idx + 1 :]])
    raise TruePiClientError(f"extension outside true_pi_bridge: {path.name}")


@dataclass
class RunnerSpec:
    key: WorkspaceKey
    llm_upstream: str
    llm_key: str
    with_memory: bool = False
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    session_id: str | None = None
    session_seed: str | None = None
    # Passwords this run typed before it entered the box.
    mask: set[str] = field(default_factory=set)


class RunnerTransport(SubprocessTransport):
    """``SubprocessTransport`` whose process is a pi-runner container."""

    def __init__(self, *, runner: RunnerSpec, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.runner = runner
        self.llm_token = secrets.token_urlsafe(32)
        self._ws: Any = None
        self._seed: dict[str, str] = {}
        self._exit_code: int | None = None
        # Set when the runner told why the box run ended early (see codes above).
        self.fail_code: str | None = None
        # Told how many runs are ahead while the runner is full (card #1135).
        self.on_queued: Callable[[int], Awaitable[None]] | None = None
        # Model traffic goes to the runner proxy, never the real gateway.
        self.base_url = f"{runner_proxy_url()}/l/{self.run_id}/v1"

    # Pi settings live in the box, not on pico-api disk.
    def prepare_agent_home(self, home: Path | None = None) -> Path:
        del home
        models = json.dumps(self.models_document(), ensure_ascii=False, indent=2) + "\n"
        settings = (
            json.dumps(
                official_compaction_settings(self.max_context, retry_max=self.retry_max),
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        seed = {
            f".pico/agent/{PI_MODELS_JSON}": models,
            ".pico/agent/settings.json": settings,
            ".pi/settings.json": settings,
        }
        if self.runner.session_seed is not None:
            # Pi migrates agent-root *.jsonl before processing --fork.
            seed[f".pico/agent/seed/{self.session_file.name}"] = self.runner.session_seed
        system_text = (self.system_prompt_text or "").strip()
        if system_text:
            seed[".pico/agent/SYSTEM.md"] = system_text + "\n"
            seed[".pi/SYSTEM.md"] = system_text + "\n"
        self._seed = seed
        self.agent_home = Path(WS_AGENT)
        return self.agent_home

    def pi_args(self) -> list[str]:
        """Pi argv inside the box: builtins ON, paths in /workspace."""
        from pico_orchestrator.true_pi.config import normalize_pi_thinking_level

        args = [
            "--mode",
            "rpc",
            "--no-context-files",
            "--no-extensions",
            "--session-dir",
            WS_SESSION,
            "--provider",
            self.provider,
            "--model",
            self.model,
            "--thinking",
            normalize_pi_thinking_level(self.thinking_level, thinking=self.thinking),
        ]
        # Official fork relocates cwd; later turns resume the same official session id.
        if self.runner.session_id is not None:
            if self.runner.session_seed is not None:
                args.extend(["--fork", f"{WS_AGENT}/seed/{self.session_file.name}"])
            args.extend(["--session-id", self.runner.session_id])
        elif self.session_file is not None:
            args.extend(["--session", f"{WS_SESSION}/{self.session_file.name}"])
        elif self.continue_session:
            args.append("--continue")
        if self.plan_flag:
            args.append("--plan")
        args.extend(["-e", _container_ext_path(self.ext)])
        for extra in self.extra_extensions:
            args.extend(["-e", _container_ext_path(extra)])
        return args

    def spawn_command(self) -> list[str]:
        return ["pi", *self.pi_args()]

    def container_env(self) -> dict[str, str]:
        env = {
            "PICO_TRUE_PI_TOOL_URL": f"{runner_proxy_url()}/t/{self.run_id}",
            "PICO_TRUE_PI_TOOL_TOKEN": self.tool_token,
            "PICO_TRUE_PI_RUN_ID": self.run_id,
            "OPENAI_API_KEY": self.llm_token,
            PI_AGENT_HOME_ENV: WS_AGENT,
        }
        visible = str(self._env_extra.get("PICO_TRUE_PI_VISIBLE_TOOLS") or "")
        if visible:
            env["PICO_TRUE_PI_VISIBLE_TOOLS"] = visible
        if self.runner.with_memory:
            env["PI_MEMORY_DIR"] = WS_MEMORY
            env["PI_AUTOCOMMIT"] = "0"
        return env

    def _headers(self) -> dict[str, str]:
        return {"x-pico-runner-token": runner_token()}

    async def upload_attachments(self) -> None:
        if not self.runner.attachments:
            return

        async with runner_http_client_scope(
            owner_key=_workspace_owner_key("upload", self.runner.key)
        ) as client:
            for name, data in self.runner.attachments:
                resp = await _put_workspace_file(
                    client, self.runner.key, f"attachments/{_safe_name(name)}", data
                )
                if resp.status_code >= 400:
                    raise TruePiClientError(f"attachment upload failed ({resp.status_code})")

    async def start(self) -> None:
        from websockets.asyncio.client import connect

        if not self._seed:
            self.prepare_agent_home()
        register_proxy(
            ProxyEntry(
                run_id=self.run_id,
                llm_token=self.llm_token,
                llm_upstream=self.runner.llm_upstream,
                llm_key=self.runner.llm_key,
                tool_url=self.tool_url,
                tool_token=self.tool_token,
                model=self.model,
                member=self.runner.key.member,
                session=upstream.SESSION_PREFIX + self.runner.key.conv,
                workspace_key=self.runner.key,
                mask=self._send_mask,
            )
        )
        try:
            await self.upload_attachments()
        except Exception:
            unregister_proxy(self.run_id)
            raise
        ws_url = runner_url().replace("http://", "ws://").replace("https://", "wss://")
        try:
            self._ws = await connect(
                f"{ws_url}/v1/session",
                additional_headers=self._headers(),
                max_size=32 * 1024 * 1024,
                open_timeout=20,
                ping_interval=20,
                ping_timeout=60,
            )
        except Exception as exc:
            unregister_proxy(self.run_id)
            raise TruePiClientError(f"runner unreachable ({type(exc).__name__})") from exc
        await self._ws.send(
            json.dumps(
                {
                    "type": "start",
                    "run_id": self.run_id,
                    "key": self.runner.key.as_dict(),
                    "args": self.pi_args(),
                    "env": self.container_env(),
                    "files": self._seed,
                    "memory": self.runner.with_memory,
                    "mask": sorted(self.runner.mask),
                    "api_port": int(api_port()),
                }
            )
        )
        try:
            first = await self._await_ready()
        except BaseException as exc:
            if _runner_restarted(exc):
                self.fail_code = RESTART_CODE
            # Cancelled in line (teacher stop) or runner gone: closing the
            # socket gives the place in line back.
            with contextlib.suppress(Exception):
                await self._ws.close()
            unregister_proxy(self.run_id)
            raise
        if first.get("type") != "ready":
            await self._ws.close()
            unregister_proxy(self.run_id)
            msg = str(first.get("message") or "")[:200]
            raise TruePiClientError(
                f"runner refused: {first.get('code') or first.get('type')}" + (f": {msg}" if msg else "")
            )
        logger.info(
            "true_pi runner start run_id=%s ws=%s", self.run_id, self.runner.key.path()[:24]
        )
        self._reader_task = asyncio.create_task(self._read_ws())

    async def _send_mask(self, values: set[str]) -> None:
        await self._ws.send(json.dumps({"type": "mask", "values": sorted(values)}))

    async def _await_ready(self) -> dict[str, Any]:
        """First non-``queued`` frame; reports the line position on the way."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _env_float(RUNNER_QUEUE_WAIT_ENV, 1200.0) + RUNNER_FRAME_TIMEOUT_S
        told: int | None = None
        while True:
            left = deadline - loop.time()
            if left <= 0:
                raise TruePiClientError("runner queue timed out")
            frame = json.loads(
                await asyncio.wait_for(self._ws.recv(), timeout=min(left, RUNNER_FRAME_TIMEOUT_S))
            )
            if frame.get("type") != "queued":
                return frame
            ahead = max(0, int(frame.get("ahead") or 0))
            if ahead != told and self.on_queued is not None:
                await self.on_queued(ahead)
            told = ahead

    async def _read_ws(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                t = msg.get("type")
                if t == "out":
                    line = str(msg.get("line") or "").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning("true_pi runner non-json run_id=%s", self.run_id)
                        continue
                    if isinstance(obj, dict):
                        await self._ingest_rpc(obj)
                elif t == "err":
                    text = str(msg.get("line") or "")[-500:]
                    if text:
                        self._stderr_tail.append(text)
                        self._stderr_tail = self._stderr_tail[-40:]
                elif t == "error":
                    self._stderr_tail.append(f"runner: {msg.get('code')}: {msg.get('message')}")
                    self.fail_code = str(msg.get("code") or "") or RUNNER_ERROR_CODE
                    await self._queue.put(
                        _runner_error_event(self.fail_code, str(msg.get("message") or ""))
                    )
                elif t == "exit":
                    # Keep reading: the runner closes the socket only after the
                    # container is gone, which is when outputs may be read.
                    self._exit_code = msg.get("code")
                    if self._exit_code == _BOX_KILLED_EXIT:
                        self.fail_code = BOX_KILLED_CODE
        except Exception as exc:  # noqa: BLE001 — connection drop ends the stream
            if _runner_restarted(exc):
                self.fail_code = RESTART_CODE
            logger.info("true_pi runner stream ended run_id=%s (%s)", self.run_id, type(exc).__name__)
        finally:
            await self._queue.put(None)
            await self._resp_q.put({"type": "response", "command": "", "_eof": True})

    async def send(self, command: Mapping[str, Any]) -> None:
        if self._ws is None:
            raise TruePiClientError("runner session not started")
        if str(command.get("type") or "") == "prompt":
            self._stream_seen = 0
            self._think_seen = 0
        await self._ws.send(
            json.dumps({"type": "in", "line": json.dumps(dict(command), ensure_ascii=False)})
        )

    async def close(self, *, kill: bool = True) -> None:
        ws = self._ws
        reader = self._reader_task
        if ws is None:
            unregister_proxy(self.run_id)
            return
        closed = False
        try:
            # stdin EOF lets Pi flush the session jsonl; then drop the socket,
            # which makes the runner kill + remove the container.
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"type": "close"}))
            # Wait for the runner to close the socket (= box stopped and removed).
            # Pi exits on stdin EOF; if it does not, dropping the socket makes the
            # runner kill it, and we still wait for that close.
            # asyncio.wait isolates a cancelled reader (e.g. stopped plan park)
            # while still propagating cancellation of this close() task itself.
            if reader is not None:
                await asyncio.wait({reader}, timeout=5.0)
                if not reader.done():
                    closed = True
                    with contextlib.suppress(Exception):
                        await ws.close()
                    await asyncio.wait({reader}, timeout=45.0)
                if reader.done() and not reader.cancelled():
                    reader.exception()
        finally:
            try:
                if not closed:
                    with contextlib.suppress(Exception):
                        await ws.close()
            finally:
                if reader is not None and not reader.done():
                    reader.cancel()
                self._ws = None
                unregister_proxy(self.run_id)


def _runner_restarted(exc: BaseException) -> bool:
    """The runner closed the session because it is shutting down."""
    from websockets.exceptions import ConnectionClosed

    rcvd = exc.rcvd if isinstance(exc, ConnectionClosed) else None
    return rcvd is not None and rcvd.code == _SERVICE_RESTART


def _runner_error_event(code: str, message: str):
    from pico_orchestrator.true_pi.client import RpcEvent

    # Surfaces as an agent-level error so the run fails in teacher words.
    return RpcEvent(
        {
            "type": "agent_end",
            "runnerCode": code or RUNNER_ERROR_CODE,
            "messages": [
                {
                    "role": "assistant",
                    "stopReason": "error",
                    "errorMessage": message or code,
                    "content": [],
                }
            ],
        }
    )


def _safe_name(name: str) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip() or "file"
    cleaned = "".join(ch for ch in base if ch not in '\x00/:*?"<>|').strip(". ")
    return (cleaned or "file")[:180]


async def _put_workspace_file(
    client: httpx.AsyncClient, key: WorkspaceKey, path: str, data: bytes,
    *, run_id: str | None = None,
) -> httpx.Response:
    params = {"path": path}
    if run_id is not None:
        params["run_id"] = run_id
    return await client.put(
        f"{runner_url()}/v1/ws/{key.path()}/file",
        params=params,
        content=data,
        headers={"x-pico-runner-token": runner_token()},
    )


async def attach_generated_image_path(
    run_id: str | None, result: dict[str, Any], kind: str, data: bytes,
) -> None:
    """Make the ledger image available to Python in the current box."""
    entry = proxy_entry(run_id)
    if entry is None:
        return
    artifact_id = result["artifact_id"]
    path = f"work/generated/{artifact_id}.{kind}"
    try:
        async with _runner_http_client(
            owner_key=_workspace_owner_key("stage", entry.workspace_key)
        ) as client:
            resp = await _put_workspace_file(
                client, entry.workspace_key, path, data, run_id=entry.run_id
            )
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("generated image staging failed run_id=%s: %s", entry.run_id, exc)
        result["user_message"] = (
            "这张图本轮放不进工作区，不能嵌进 Word/PPT。"
            f"HTML 仍可用 src=\"pico-artifact:{artifact_id}\"。不要重新生成。"
        )
    else:
        result["workspace_path"] = f"{WS_ROOT}/{path}"


# --- outputs → Pico ledger -----------------------------------------------------


async def list_outputs(key: WorkspaceKey, *, allow_busy: bool = False) -> dict[str, dict[str, Any]]:
    """{path: {sha256, mtime, size}} of regular files under outputs/.

    Run snapshots and landing wait for an idle workspace. Upload suggestions
    can list the active box while it runs.
    """
    async with _runner_http_client(owner_key=_workspace_owner_key("outputs", key)) as client:
        for attempt in range(40):
            resp = await client.get(
                f"{runner_url()}/v1/ws/{key.path()}/outputs",
                params={"idle_only": True} if not allow_busy else None,
                headers={"x-pico-runner-token": runner_token()},
                timeout=RUNNER_OUTPUTS_TIMEOUT,
            )
            if resp.status_code != 409 or allow_busy:
                break
            await asyncio.sleep(0.5 if attempt < 10 else 2.0)
    if resp.status_code != 200:
        raise TruePiClientError(f"runner outputs failed ({resp.status_code})")
    rows = resp.json().get("files") or []
    return {str(r["path"]): r for r in rows if r.get("path")}


class RunnerOutputNotFound(TruePiClientError):
    """The requested file is absent from this workspace."""


async def fetch_output(key: WorkspaceKey, path: str) -> bytes:
    async with _runner_http_client(owner_key=_workspace_owner_key("outputs", key)) as client:
        resp = await client.get(
            f"{runner_url()}/v1/ws/{key.path()}/file",
            params={"path": path},
            headers={"x-pico-runner-token": runner_token()},
            timeout=RUNNER_HTTP_TIMEOUT,
        )
    if resp.status_code == 404:
        raise RunnerOutputNotFound("runner file failed (404)")
    if resp.status_code != 200:
        raise TruePiClientError(f"runner file failed ({resp.status_code})")
    return resp.content


def output_kind(path: str) -> str:
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return ext or "bin"


async def land_outputs(
    *,
    key: WorkspaceKey,
    before: Mapping[str, Any] | None,
    since: float,
    artifact_store: Any,
    principal: Any,
) -> list[tuple[str, dict[str, Any]]]:
    """Write new/changed outputs into the ledger. Returns tool-style results.

    ``before`` is the pre-turn listing; if it could not be taken, only files
    modified since ``since`` count, so old files never pose as this turn's.
    """
    from pico_orchestrator.artifact_types import (
        is_valid_ooxml_package,
        title_protected_extension,
        zip_with_utf8_flag,
    )

    async with runner_http_client_scope(owner_key=_workspace_owner_key("outputs", key)):
        after = await list_outputs(key)
        results: list[tuple[str, dict[str, Any]]] = []
        for path, row in sorted(after.items()):
            sha = str(row.get("sha256") or "")
            if before is not None:
                prev = before.get(path)
                if prev is not None and str(prev.get("sha256") or "") == sha:
                    continue
            elif float(row.get("mtime") or 0) < since:
                continue
            title = os.path.basename(path)
            if title.startswith(".") or os.path.splitext(title)[1].lower() in NOT_DELIVERABLE_EXT:
                continue
            try:
                raw = await fetch_output(key, path)
            except TruePiClientError as exc:
                results.append(("workspace_output", {"title": title, "error": str(exc)}))
                continue
            protected = title_protected_extension(title)
            if protected in {".docx", ".xlsx", ".pptx"} and not is_valid_ooxml_package(raw, protected):
                results.append(
                    ("workspace_output", {"title": title, "error": f"{title} 不是有效的 {protected} 文件"})
                )
                continue
            if title.lower().endswith(".zip"):
                raw = zip_with_utf8_flag(raw)
            if artifact_store is None:
                continue
            written = await artifact_store.write(principal, title=title, content=raw, kind=output_kind(path))
            results.append(
                ("workspace_output", {**written, "title": title, "bytes": len(raw), "via": "workspace"})
            )
        return results
