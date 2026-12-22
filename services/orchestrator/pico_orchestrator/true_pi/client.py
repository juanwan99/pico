"""JSONL RPC client for ``pi --mode rpc``.

Framing: split on ``\\n`` only (no readline Unicode separators).
Transport is injectable for unit tests (FakeTransport).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pico_orchestrator.ask_user import AskTimedOut
from pico_orchestrator.provider import gemini_sent_level, is_gemini_model
from pico_orchestrator.true_pi.config import extension_path, normalize_pi_thinking_level, pi_bin
from pico_orchestrator.true_pi.thinking import (
    incremental_text_from_update,
    incremental_thinking_from_update,
    toolcall_progress_from_update,
)

logger = logging.getLogger(__name__)


def choose_plan_select(options: list[Any] | None) -> tuple[str, bool]:
    """Thin adapter of official plan-mode select labels.

    Auto-Execute only when there are real todos (``Execute the plan (track
    progress)``). Bare ``Execute the plan`` is an empty-plan passphrase —
    Stay so the first turn can land. Not a greeting whitelist.
    """
    opts = [str(item) for item in (options or []) if str(item).strip()]
    tracked = next(
        (
            item
            for item in opts
            if item.lower().startswith("execute") and "track progress" in item.lower()
        ),
        None,
    )
    if tracked:
        return tracked, True
    stay = next((item for item in opts if item.lower().startswith("stay")), None)
    if stay:
        return stay, False
    if opts:
        return opts[0], False
    return "", False


PLAN_NEXT_QUESTION = "计划好了，下一步？"
_PLAN_OPTION_ZH: tuple[tuple[str, str], ...] = (
    ("execute the plan (track progress)", "确认执行"),
    ("execute the plan", "确认执行"),
    ("stay in plan mode", "先不执行"),
    ("refine the plan", "再改计划"),
)


def is_plan_select(options: list[Any] | None) -> bool:
    """True when this select is official plan-mode Execute / Stay."""
    joined = " ".join(str(item).lower() for item in (options or []) if str(item).strip())
    return "execute" in joined and "stay" in joined


def display_plan_options(options: list[Any] | None) -> tuple[list[str], dict[str, str]]:
    """Chinese labels for the teacher; reverse map back to official strings."""
    reverse: dict[str, str] = {}
    shown: list[str] = []
    for raw in options or []:
        key = str(raw).strip()
        if not key:
            continue
        low = key.lower()
        label = key
        for english, zh in _PLAN_OPTION_ZH:
            if low == english or low.startswith(english):
                label = zh
                break
        if label in reverse:
            continue
        shown.append(label)
        reverse[label] = key
    return shown, reverse


def plan_choice_pending(value: str) -> bool:
    """Execute with todos starts a second turn. Empty Execute still triggers."""
    low = (value or "").strip().lower()
    if low.startswith("execute"):
        return True
    return value.strip() == "确认执行"

# Isolated PI_CODING_AGENT_DIR filename. Pi 0.84 still has no --context CLI flag;
# the window is models.json contextWindow (see packages/coding-agent/docs/models.md).
PI_MODELS_JSON = "models.json"
PI_AGENT_HOME_ENV = "PI_CODING_AGENT_DIR"
# Vertex Gemini sends a functionCall whole once generated: a 100KB file is ~3 min
# of silence on the wire. Pi's 5 min idle default would cut bigger ones; match
# the ws-proxy read timeout (900s) instead.
PI_HTTP_IDLE_TIMEOUT_MS = 900_000
# Pi's own retry is off (pico#1271): the run proxy already retries once before
# the first token, under the same budget; a cut mid-stream is Pico's
# same-session resume. Pi 8× on top of that is how one step became dozens of
# upstream requests (and #1195: 36 resends of one toolless answer).
PI_RETRY_MAX = 0
PI_RETRY_BASE_DELAY_MS = 3_000


def official_compaction_settings(
    max_context: int, *, retry_max: int = PI_RETRY_MAX
) -> dict[str, Any]:
    """Pi official compaction knobs only. Trigger: used > window - reserveTokens.

    LAW #865: Pico must not hard-cap the upstream window. A 256k model keeps
    ~256k. reserveTokens stays small so compaction fires near the real end,
    not at 64k. Do not invent a compressor.
    """
    window = int(max_context) or 256_000
    # Fire when about 20k tokens remain. keepRecent survives the last turn.
    reserve, keep = 20_000, 20_000
    if window < 40_000:
        reserve = max(4_000, window // 8)
        keep = reserve
    return {
        "compaction": {
            "enabled": True,
            "reserveTokens": reserve,
            "keepRecentTokens": keep,
        },
        "httpIdleTimeoutMs": PI_HTTP_IDLE_TIMEOUT_MS,
        # Pi's own retry: off by default (PI_RETRY_MAX, pico#1271).
        "retry": {
            "enabled": retry_max > 0,
            "maxRetries": retry_max,
            "baseDelayMs": PI_RETRY_BASE_DELAY_MS,
        },
    }


def true_pi_windows_from_caps(caps: Any | None) -> tuple[int, int]:
    """Lane windows: context window, output cap. Never treat them as the same."""
    thinking = bool(getattr(caps, "thinking_on", False)) if caps is not None else False
    context = int(getattr(caps, "max_context", 0) or 0) if caps is not None else 0
    output = int(getattr(caps, "max_tokens", 0) or 0) if caps is not None else 0
    if context <= 0:
        context = 256_000 if thinking else 128_000
    if output <= 0:
        output = 32_000
    return context, output


# Pi 0.84 catalog (providers/data/deepseek.json) for DeepSeek on chat/completions.
_DEEPSEEK_PI_COMPAT = {
    "supportsStore": False,
    "supportsDeveloperRole": False,
    "supportsReasoningEffort": True,
    "maxTokensField": "max_tokens",
    "requiresReasoningContentOnAssistantMessages": True,
    "thinkingFormat": "deepseek",
}
_DEEPSEEK_PI_LEVELS = {"minimal": "low", "low": "low", "medium": "high", "high": "high", "xhigh": "max"}


def true_pi_models_document(
    *,
    provider: str,
    model: str,
    max_context: int,
    max_tokens: int,
    accept_image: bool | None = None,
    base_url: str = "",
    api: str = "",
    thinking: bool = False,
) -> dict[str, Any]:
    """Pi 0.84 models.json overlay. Official path, not an invented CLI flag."""
    from pico_orchestrator.vision import model_accepts_image

    name = (provider or "deepseek").strip() or "deepseek"
    mid = (model or "deepseek-v4-flash").strip() or "deepseek-v4-flash"
    overlay = {
        "contextWindow": int(max_context),
        "maxTokens": int(max_tokens),
    }
    inputs = ["text"]
    if accept_image is None:
        accept_image = model_accepts_image(mid)
    if accept_image:
        inputs.append("image")
    gemini = mid.lower().startswith("gemini-")
    deepseek = mid.lower().startswith("deepseek")
    # Both lanes think (pico#1320): fast --thinking low, deep --thinking high.
    model_entry: dict[str, Any] = {
        "id": mid,
        "reasoning": True,
        "input": inputs,
        **overlay,
    }
    del thinking
    if gemini:
        # New API honors reasoning_effort for Gemini.
        model_entry["thinkingLevelMap"] = {
            "off": "none",
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "high",
        }
    provider_entry: dict[str, Any] = {
        "modelOverrides": {mid: dict(overlay)},
        "models": [model_entry],
    }
    url = (base_url or "").strip()
    if url:
        provider_entry["baseUrl"] = url.rstrip("/")
    kind = (api or "").strip()
    # Pi 0.84 openai built-ins default to openai-responses. A Gemini id with no
    # api inherits that, then crashes (undefined.startsWith) on New API chat.
    # Owner path: Gemini → chat/completions overlay, not responses.
    if not kind and name == "openai" and gemini:
        kind = "openai-completions"
    if kind:
        provider_entry["api"] = kind
        model_entry["api"] = kind
        if kind == "openai-responses":
            # Owner: medium reasoning on Codex-class gpt-*; explicit off uses none (#1619).
            model_entry["thinkingLevelMap"] = {
                "off": "none",
                "minimal": "medium",
                "low": "medium",
                "medium": "medium",
                "high": "medium",
                "xhigh": "medium",
            }
        elif gemini and kind == "openai-completions":
            provider_entry["compat"] = {
                "supportsDeveloperRole": False,
                "supportsReasoningEffort": True,
                "thinkingFormat": "reasoning_effort",
            }
            model_entry["compat"] = dict(provider_entry["compat"])
        elif deepseek and kind == "openai-completions":
            # Behind New API the provider is "openai", so Pi cannot tell this is
            # DeepSeek: give it Pi's own DeepSeek compat (catalog deepseek.json).
            # Tool loops in thinking mode need reasoning_content sent back.
            model_entry["compat"] = dict(_DEEPSEEK_PI_COMPAT)
            model_entry["thinkingLevelMap"] = dict(_DEEPSEEK_PI_LEVELS)
    return {"providers": {name: provider_entry}}


class TruePiClientError(RuntimeError):
    """RPC / process failure (never silent success)."""


class ResponseTimeout(TruePiClientError):
    """No RPC response by the deadline. Pi may still process the command."""


@dataclass
class RpcEvent:
    raw: dict[str, Any]

    @property
    def type(self) -> str:
        return str(self.raw.get("type") or "")


class TruePiTransport(ABC):
    """Abstract peer for RPC JSONL."""

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def send(self, command: Mapping[str, Any]) -> None: ...

    @abstractmethod
    def events(self) -> AsyncIterator[RpcEvent]: ...

    @abstractmethod
    async def close(self, *, kill: bool = True) -> None: ...

    @abstractmethod
    async def wait_response(
        self, command_type: str, *, req_id: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]: ...

    def sent_thinking_level(self) -> str:
        """The level the model is really asked for; "" when this peer names none."""
        return ""


@dataclass
class FakeTransport(TruePiTransport):
    """Deterministic transport for unit tests without a real pi binary."""

    scripted: list[dict[str, Any]] = field(default_factory=list)
    # One script per follow-up prompt (same-session resume); popped in order.
    scripted_after_prompt: list[list[dict[str, Any]]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    assistant_text: str = "已写入 notes.md，请从产物列表下载。"
    # Pi RPC ``bash`` outputs, popped in order (pico#1334 self-check).
    bash_outputs: list[str] = field(default_factory=list)
    _event_q: asyncio.Queue[RpcEvent | None] = field(default_factory=asyncio.Queue)
    _resp_q: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    _closed: bool = False

    async def start(self) -> None:
        for item in self.scripted:
            await self._event_q.put(RpcEvent(item))

    async def send(self, command: Mapping[str, Any]) -> None:
        cmd = dict(command)
        self.sent.append(cmd)
        ctype = str(cmd.get("type") or "")
        req_id = cmd.get("id")
        prompts = sum(1 for c in self.sent if c.get("type") == "prompt")
        if ctype == "prompt" and prompts > 1 and self.scripted_after_prompt:
            for item in self.scripted_after_prompt.pop(0):
                await self._event_q.put(RpcEvent(item))
        ack: dict[str, Any] = {
            "type": "response",
            "command": ctype,
            "success": True,
        }
        if req_id is not None:
            ack["id"] = req_id
        if ctype == "get_last_assistant_text":
            ack["data"] = {"text": self.assistant_text}
        if ctype == "bash":
            out = self.bash_outputs.pop(0) if self.bash_outputs else ""
            # Real Pi (0.84) also streams the output as an event before the response.
            await self._event_q.put(RpcEvent({"type": "bash_execution_update", "id": cmd.get("id"), "delta": out}))
            ack["data"] = {"output": out, "exitCode": 0}
        await self._resp_q.put(ack)

    async def events(self) -> AsyncIterator[RpcEvent]:
        while True:
            item = await self._event_q.get()
            if item is None:
                return
            yield item

    async def close(self, *, kill: bool = True) -> None:
        del kill
        if not self._closed:
            self._closed = True
            await self._event_q.put(None)

    async def wait_response(
        self, command_type: str, *, req_id: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        try:
            raw = await asyncio.wait_for(self._resp_q.get(), timeout=timeout)
        except TimeoutError as exc:
            raise ResponseTimeout(f"timeout waiting for response {command_type}") from exc
        if raw.get("command") != command_type:
            raise TruePiClientError(f"unexpected response {raw.get('command')} for {command_type}")
        if req_id is not None and raw.get("id") != req_id:
            raise TruePiClientError("response id mismatch")
        return raw


class SubprocessTransport(TruePiTransport):
    """Spawn ``pi --mode rpc`` with isolated session dir and no built-in tools."""

    # Pi's own retry budget written into settings.json (toolless runs lower it).
    retry_max: int = PI_RETRY_MAX

    def __init__(
        self,
        *,
        session_dir: Path,
        tool_url: str,
        tool_token: str,
        run_id: str,
        provider: str = "deepseek",
        model: str = "deepseek-v4-flash",
        thinking: bool = False,
        max_context: int | None = None,
        max_tokens: int | None = None,
        env: Mapping[str, str] | None = None,
        binary: str | None = None,
        ext: Path | None = None,
        extra_extensions: list[Path] | None = None,
        continue_session: bool = False,
        session_file: Path | None = None,
        plan_flag: bool = False,
        plan_hitl: bool = False,
        spawn_cwd: Path | None = None,
        system_prompt_text: str = "",
        accept_image: bool = False,
        base_url: str = "",
        api: str = "",
        thinking_level: str = "",
    ) -> None:
        self.session_dir = session_dir
        self.tool_url = tool_url
        self.tool_token = tool_token
        self.run_id = run_id
        self.provider = provider
        self.model = model
        self.thinking = thinking
        if max_context is None:
            max_context = 256_000 if thinking else 128_000
        if max_tokens is None:
            max_tokens = 32_000
        self.max_context = int(max_context)
        self.max_tokens = int(max_tokens)
        self.agent_home: Path | None = None
        self._env_extra = dict(env or {})
        self.binary = binary or pi_bin()
        self.ext = ext or extension_path()
        self.extra_extensions = list(extra_extensions or [])
        self.continue_session = bool(continue_session)
        self.session_file = Path(session_file) if session_file is not None else None
        self.plan_flag = bool(plan_flag)
        self.plan_hitl = bool(plan_hitl)
        self.ui_select: Callable[..., Any] | None = None
        self.spawn_cwd = spawn_cwd or session_dir
        self.system_prompt_text = str(system_prompt_text or "")
        self.accept_image = bool(accept_image)
        self.base_url = str(base_url or "").strip()
        self.api = str(api or "").strip()
        self.thinking_level = str(thinking_level or "").strip()
        self.plan_execute_pending = False
        self.plan_agent_ends = 0
        self.plan_stayed = False
        self.plan_ask_timed_out = False
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[RpcEvent | None] = asyncio.Queue()
        self._resp_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._stderr_tail: list[str] = []
        self._stream_seen = 0
        self._think_seen = 0
        self._toolcall_seen: dict[int, dict[str, Any]] = {}

    def models_document(self) -> dict[str, Any]:
        return true_pi_models_document(
            provider=self.provider,
            model=self.model,
            max_context=self.max_context,
            max_tokens=self.max_tokens,
            accept_image=self.accept_image,
            base_url=self.base_url,
            api=self.api,
            thinking=self.thinking,
        )

    def sent_thinking_level(self) -> str:
        if not self.thinking_level:
            return ""
        entry = self.models_document()["providers"][self.provider]["models"][0]
        sent = entry.get("thinkingLevelMap", {}).get(self.thinking_level, self.thinking_level)
        return gemini_sent_level(self.model, sent) if is_gemini_model(self.model) else sent

    def prepare_agent_home(self, home: Path | None = None) -> Path:
        """Write isolated models.json so Pi compaction/requests see the lane window."""
        dest = home or (self.session_dir / "pi-agent")
        dest.mkdir(parents=True, exist_ok=True)
        payload = self.models_document()
        (dest / PI_MODELS_JSON).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # Official Pi compaction settings (docs/compaction.md). Not a self-built
        # compressor: keepRecentTokens / reserveTokens are Pi's own knobs.
        settings = official_compaction_settings(self.max_context, retry_max=self.retry_max)
        settings_text = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
        (dest / "settings.json").write_text(settings_text, encoding="utf-8")
        project_pi = (self.spawn_cwd or self.session_dir) / ".pi"
        project_pi.mkdir(parents=True, exist_ok=True)
        (project_pi / "settings.json").write_text(settings_text, encoding="utf-8")
        system_text = (self.system_prompt_text or "").strip()
        if system_text:
            # Pi-native SYSTEM.md (not a user prompt weld). Agent home = global;
            # .pi/SYSTEM.md = project replace. --no-context-files still skips AGENTS.md.
            system_body = system_text + "\n"
            (dest / "SYSTEM.md").write_text(system_body, encoding="utf-8")
            (project_pi / "SYSTEM.md").write_text(system_body, encoding="utf-8")
        self.agent_home = dest
        return dest

    def spawn_command(self) -> list[str]:
        """Build the pi spawn argv (exposed for unit tests / F1 lock).

        Dual-mode contract: the true_pi kernel must receive the lane's
        thinking flag and the policy model — never a global hardcoded off.
        Context window is not a CLI flag in pi 0.84; see prepare_agent_home.
        """
        cmd = [
            self.binary,
            "--mode",
            "rpc",
            "--no-builtin-tools",
            "--no-context-files",
            "--no-extensions",
            "--session-dir",
            str(self.session_dir),
            "--provider",
            self.provider,
            "--model",
            self.model,
            "--thinking",
            normalize_pi_thinking_level(self.thinking_level, thinking=self.thinking),
        ]
        # Pin the conversation jsonl. ``--continue`` is most-recent-in-dir and
        # can resume an empty sibling after compact/kill. Official ``--session``.
        if self.session_file is not None:
            cmd.extend(["--session", str(self.session_file)])
        elif self.continue_session:
            cmd.append("--continue")
        if self.plan_flag:
            cmd.append("--plan")
        cmd.extend(["-e", str(self.ext)])
        for extra in self.extra_extensions:
            cmd.extend(["-e", str(extra)])
        return cmd

    async def start(self) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        if self.session_file is not None:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.ext.is_file():
            raise TruePiClientError(f"true-pi extension missing: {self.ext}")
        env = os.environ.copy()
        env.update(self._env_extra)
        env["PICO_TRUE_PI_TOOL_URL"] = self.tool_url
        env["PICO_TRUE_PI_TOOL_TOKEN"] = self.tool_token
        env["PICO_TRUE_PI_RUN_ID"] = self.run_id
        agent_home = self.prepare_agent_home()
        env[PI_AGENT_HOME_ENV] = str(agent_home)
        cmd = self.spawn_command()
        logger.info(
            "true_pi spawn run_id=%s session_dir=%s bin=%s max_context=%s max_tokens=%s",
            self.run_id,
            self.session_dir,
            self.binary,
            self.max_context,
            self.max_tokens,
        )
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=str(self.spawn_cwd),
            start_new_session=True,
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        asyncio.create_task(self._read_stderr())

    async def _reply_extension_ui(self, raw: dict[str, Any]) -> None:
        """RPC dialogs: HITL park when teacher asked for plan; else auto-select."""
        method = str(raw.get("method") or "")
        req_id = raw.get("id")
        if method not in {"select", "confirm", "input", "editor"}:
            return
        if method == "select":
            options = raw.get("options") or []
            if self.plan_hitl and is_plan_select(options) and self.ui_select is not None:
                shown, reverse = display_plan_options(options)
                question = PLAN_NEXT_QUESTION
                try:
                    picked = await self.ui_select(question, shown)
                except AskTimedOut:
                    # Unanswered park is not "Stay in plan mode". Leave the
                    # select unanswered and let the runtime fail the run.
                    self.plan_ask_timed_out = True
                    self.plan_execute_pending = False
                    self.plan_stayed = False
                    return
                except Exception:
                    logger.exception("plan HITL select failed run_id=%s", self.run_id)
                    picked = ""
                value = reverse.get(str(picked or "").strip(), str(picked or "").strip())
                if not value:
                    stay = next(
                        (item for item in reverse.values() if item.lower().startswith("stay")),
                        "Stay in plan mode",
                    )
                    value = stay
                self.plan_execute_pending = plan_choice_pending(value)
                self.plan_stayed = not self.plan_execute_pending
                await self.send(
                    {"type": "extension_ui_response", "id": req_id, "value": value}
                )
                return
            value, execute_pending = choose_plan_select(options)
            self.plan_execute_pending = bool(execute_pending)
            self.plan_stayed = not execute_pending
            await self.send(
                {"type": "extension_ui_response", "id": req_id, "value": value}
            )
            return
        if method == "confirm":
            await self.send(
                {
                    "type": "extension_ui_response",
                    "id": req_id,
                    "confirmed": True,
                }
            )
            return
        await self.send(
            {"type": "extension_ui_response", "id": req_id, "cancelled": True}
        )

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        buf = b""
        try:
            while True:
                chunk = await self._proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.rstrip(b"\r")
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except json.JSONDecodeError:
                        logger.warning(
                            "true_pi non-json stdout run_id=%s line=%s",
                            self.run_id,
                            line[:200],
                        )
                        continue
                    if isinstance(obj, dict):
                        await self._ingest_rpc(obj)
        finally:
            await self._queue.put(None)
            await self._resp_q.put({"type": "response", "command": "", "_eof": True})

    async def _ingest_rpc(self, obj: dict[str, Any]) -> None:
        t = str(obj.get("type") or "?")
        if t == "response":
            await self._resp_q.put(obj)
            return
        if t == "extension_ui_request":
            await self._reply_extension_ui(obj)
        if t == "message_update":
            # Full body stays off both queues. Only small official/suffix slices.
            think, self._think_seen = incremental_thinking_from_update(
                obj, self._think_seen
            )
            if think:
                await self._queue.put(RpcEvent({"type": "thinking_delta", "delta": think}))
            piece, self._stream_seen = incremental_text_from_update(obj, self._stream_seen)
            if piece:
                await self._queue.put(RpcEvent({"type": "text_delta", "delta": piece}))
            progress = toolcall_progress_from_update(obj, self._toolcall_seen, time.monotonic())
            if progress:
                await self._queue.put(RpcEvent(progress))
            return
        if t == "message_start":
            self._toolcall_seen = {}
        await self._queue.put(RpcEvent(obj))

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self._stderr_tail.append(text[-500:])
                if len(self._stderr_tail) > 40:
                    self._stderr_tail = self._stderr_tail[-40:]
                logger.debug("true_pi stderr run_id=%s: %s", self.run_id, text[:300])

    async def send(self, command: Mapping[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise TruePiClientError("process not started")
        if str(command.get("type") or "") == "prompt":
            self._stream_seen = 0
            self._think_seen = 0
        line = json.dumps(dict(command), ensure_ascii=False) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        await self._proc.stdin.drain()

    async def events(self) -> AsyncIterator[RpcEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def wait_response(
        self, command_type: str, *, req_id: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + max(1.0, timeout)
        pending: list[dict[str, Any]] = []
        try:
            while asyncio.get_running_loop().time() < deadline:
                remaining = max(0.05, deadline - asyncio.get_running_loop().time())
                try:
                    raw = await asyncio.wait_for(self._resp_q.get(), timeout=remaining)
                except TimeoutError as exc:
                    raise ResponseTimeout(
                        f"timeout waiting for response {command_type}"
                    ) from exc
                if raw.get("_eof"):
                    # EOF applies to every outstanding RPC, regardless of request ID.
                    pending.append(raw)
                    raise TruePiClientError(
                        f"process ended before response {command_type}; "
                        f"stderr_tail={self._stderr_tail[-5:]}"
                    )
                if (
                    raw.get("type") == "response"
                    and raw.get("command") == command_type
                    and (req_id is None or raw.get("id") == req_id)
                ):
                    for p in pending:
                        await self._resp_q.put(p)
                    return raw
                pending.append(raw)
            raise ResponseTimeout(f"timeout waiting for response {command_type}")
        except Exception:
            for p in pending:
                await self._resp_q.put(p)
            raise

    async def close(self, *, kill: bool = True) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("true_pi stdin close: %s", type(exc).__name__)
        # Flush the official session jsonl before SIGTERM so the next turn's
        # ``--session`` still has the compacted tree + current files/question.
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                pass
        if kill and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    pass
        if self._reader_task:
            self._reader_task.cancel()
        self._proc = None


class TruePiRpcClient:
    """High-level prompt / abort helpers over a transport."""

    def __init__(self, transport: TruePiTransport) -> None:
        self.transport = transport

    async def start(self) -> None:
        await self.transport.start()

    async def prompt(
        self,
        message: str,
        *,
        images: list[dict[str, Any]] | None = None,
        req_id: str | None = None,
    ) -> dict[str, Any]:
        rid = req_id or f"p-{uuid.uuid4().hex[:10]}"
        payload: dict[str, Any] = {"id": rid, "type": "prompt", "message": message}
        if images:
            from pico_orchestrator.vision import pi_rpc_images

            rpc_images = pi_rpc_images(images)
            if rpc_images:
                payload["images"] = rpc_images
        await self.transport.send(payload)
        resp = await self.transport.wait_response("prompt", req_id=rid, timeout=60.0)
        if not resp.get("success"):
            raise TruePiClientError(f"prompt rejected: {resp}")
        return resp

    async def abort(self) -> None:
        rid = f"a-{uuid.uuid4().hex[:8]}"
        try:
            await self.transport.send({"id": rid, "type": "abort"})
            await self.transport.wait_response("abort", req_id=rid, timeout=5.0)
        except TruePiClientError:
            logger.info("true_pi abort response missing (process may be dead)")

    async def steer(self, message: str) -> None:
        """Queue a message Pi delivers after the running tools, before its next model call."""
        rid = f"s-{uuid.uuid4().hex[:8]}"
        await self.transport.send({"id": rid, "type": "steer", "message": message})
        resp = await self.transport.wait_response("steer", req_id=rid, timeout=10.0)
        if not resp.get("success"):
            raise TruePiClientError(f"steer rejected: {resp}")

    async def clear_queue(self) -> None:
        """Drop steers Pi still holds (pico#1318 re-says them as a prompt)."""
        rid = f"q-{uuid.uuid4().hex[:8]}"
        await self.transport.send({"id": rid, "type": "clear_queue"})
        await self.transport.wait_response("clear_queue", req_id=rid, timeout=10.0)

    async def get_last_assistant_text(self) -> str:
        rid = f"t-{uuid.uuid4().hex[:8]}"
        await self.transport.send({"id": rid, "type": "get_last_assistant_text"})
        resp = await self.transport.wait_response(
            "get_last_assistant_text", req_id=rid, timeout=15.0
        )
        data = resp.get("data") or {}
        text = data.get("text")
        return str(text or "")

    async def bash(self, command: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Pi RPC ``bash`` kept out of the model's context and session (pico#1334)."""
        rid = f"b-{uuid.uuid4().hex[:8]}"
        await self.transport.send(
            {"id": rid, "type": "bash", "command": command, "excludeFromContext": True}
        )
        resp = await self.transport.wait_response("bash", req_id=rid, timeout=timeout)
        if not resp.get("success"):
            raise TruePiClientError(f"bash rejected: {str(resp)[:200]}")
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    def events(self) -> AsyncIterator[RpcEvent]:
        return self.transport.events()

    async def close(self, *, kill: bool = True) -> None:
        await self.transport.close(kill=kill)


def scripted_open_domain_success() -> list[dict[str, Any]]:
    """Minimal happy-path event script for matrix tests.

    Mirrors pi 0.73.x: terminal signal is agent_end (willRetry false),
    not always agent_settled.
    """
    return [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {
            "type": "tool_execution_start",
            "toolName": "workspace_write_file",
            "toolCallId": "c1",
            "args": {"title": "notes.md", "content": "hello"},
        },
        {
            "type": "tool_execution_end",
            "toolName": "workspace_write_file",
            "toolCallId": "c1",
            "isError": False,
            "result": {"content": [{"type": "text", "text": '{"title":"notes.md"}'}]},
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "已写入 notes.md，请从产物列表下载。"},
                ],
            },
        },
        {"type": "turn_end", "toolResults": [], "message": {"role": "assistant", "content": "已写入 notes.md，请从产物列表下载。"}},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]


TransportFactory = Callable[..., TruePiTransport]
