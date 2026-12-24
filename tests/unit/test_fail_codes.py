"""Closed table of run failure codes (pico#1595).

Every code a run can fail with is registered once in ``user_errors.FAIL_CODES``
with who owns the failure and whether an automatic retry can help. The guard
below scans the modules that end a run: a code written there but missing from
the table turns this file red.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pico_orchestrator import user_errors as ue
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.teacher_text import teacher_safe
from pico_orchestrator.true_pi.client import FakeTransport, TruePiClientError
from pico_orchestrator.true_pi.runtime import run_true_pi_agent

ROOT = Path(__file__).resolve().parents[2]
ORCH = ROOT / "services" / "orchestrator" / "pico_orchestrator"
API = ROOT / "services" / "api" / "app"
RUNNER_APP = ROOT / "services" / "pi_runner" / "app.py"

# Modules that end a run and write its failure code.
FAIL_SOURCES = (
    ORCH / "true_pi" / "runtime.py",
    ORCH / "true_pi" / "events.py",
    ORCH / "true_pi" / "runner.py",
    ORCH / "runtime.py",
    ORCH / "pi_runtime.py",
    ORCH / "kimi_runtime.py",
    API / "run_service.py",
    API / "run_resume.py",
    API / "delivery_gate.py",
    API / "durable_job.py",
)
# Modules that turn failures into teacher words but write no run failure code:
# HTTP-level codes, tool-result codes, or the raw error text only.
NO_RUN_CODE = (
    API / "main.py",
    API / "openai_compat.py",
    ORCH / "workbench_progress.py",
    ORCH / "user_errors.py",
)

# pi-runner's send() runs only after "ready": RunnerTransport keeps an error
# frame's code as fail_code and the run fails with it. Frames before "ready"
# (ws.send_text) make start() raise "runner refused" and are not run codes.
_RUNNER_FRAME = re.compile(r'\bsend\(\{"type":\s*"error",\s*"code":\s*"([^"]+)"')
# Tool-result codes are not run codes: these hand their code to the tool server,
# which answers the tool calls still open with it (409 ``{"code": …}``) and the
# tool card words it. The run's own code is written on its own.
_TOOL_RESULT_CALLS = {"_abort_run", "cancel_inflight"}

OWNERS = {"infra", "model_upstream", "tool", "teacher_cancel", "budget_limit", "input"}
CODE_LEAKS = ("超时", "时间上限", "21600", "Pico")


def _strings(node: ast.AST | None) -> set[str]:
    """String literals an expression can evaluate to (``x or "a"``, ``"a" if y else "b"``).

    Arguments of calls inside it (``getattr(t, "fail_code")``) are not its value.
    """
    if node is None or isinstance(node, ast.Call):
        return set()
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    out: set[str] = set()
    for child in ast.iter_child_nodes(node):
        out |= _strings(child)
    return out


def _is_code_name(name: str) -> bool:
    return name == "code" or name.endswith("_CODE")


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def fail_code_literals(source: str) -> set[str]:
    """Codes a module can write: ``code=…`` arguments and defaults (not of
    ``_TOOL_RESULT_CALLS``), ``"code": …`` keys, ``code = …`` / ``*_CODE = …`` names,
    returns of ``*_code()`` helpers, runner frames."""
    found = {m.group(1) for m in _RUNNER_FRAME.finditer(source)}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            if _call_name(node) not in _TOOL_RESULT_CALLS:
                for kw in node.keywords:
                    if kw.arg == "code":
                        found |= _strings(kw.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "code":
                    found |= _strings(value)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and _is_code_name(t.id) for t in targets):
                found |= _strings(node.value)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            pairs = [
                *zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True),
                *zip(args.kwonlyargs, args.kw_defaults, strict=True),
            ]
            for arg, default in pairs:
                if arg.arg == "code" and node.name not in _TOOL_RESULT_CALLS:
                    found |= _strings(default)
            if node.name.endswith("_code"):
                for ret in ast.walk(node):
                    if isinstance(ret, ast.Return):
                        found |= _strings(ret.value)
    return found


def unregistered(codes: set[str]) -> set[str]:
    return {c for c in codes if c not in ue.FAIL_CODES}


# --- guard -------------------------------------------------------------------


def test_every_written_fail_code_is_registered() -> None:
    missing: dict[str, set[str]] = {}
    for path in FAIL_SOURCES:
        bad = unregistered(fail_code_literals(path.read_text(encoding="utf-8")))
        if bad:
            missing[str(path.relative_to(ROOT))] = bad
    runner_frames = {
        m.group(1) for m in _RUNNER_FRAME.finditer(RUNNER_APP.read_text(encoding="utf-8"))
    }
    assert runner_frames, "runner error frames moved: update the guard"
    if unregistered(runner_frames):
        missing[str(RUNNER_APP.relative_to(ROOT))] = unregistered(runner_frames)
    assert not missing, f"register these in user_errors.FAIL_CODES: {missing}"


def test_guard_catches_an_unregistered_code() -> None:
    source = '''
async def _x(emit):
    await _failed(emit, code="made.up_one", reason="x")
    await emit("run.error", {"code": "made.up_two", "error": "x"})
    await send({"type": "error", "code": "made.up_three", "message": "x"})

MADE_UP_CODE = "made.up_four"

def _made_up_fail_code(reason: str) -> str:
    return "made.up_five"

async def _y(emit, transport, code: str = "made.up_six"):
    await _failed(emit, code=_runner_fail_code(transport) or "made.up_seven", reason="x")
    code = "made.up_eight" if transport else "made.up_nine"
'''
    assert unregistered(fail_code_literals(source)) == {
        "made.up_one",
        "made.up_two",
        "made.up_three",
        "made.up_four",
        "made.up_five",
        "made.up_six",
        "made.up_seven",
        "made.up_eight",
        "made.up_nine",
    }


def test_guard_skips_tool_result_codes() -> None:
    source = '''
async def _abort_run(*, closing: bool = False, code: str = "made.up_default") -> None:
    await tool_server.cancel_inflight(closing=closing, code="made.up_forward")

async def _x():
    await _abort_run(closing=False, code="made.up_tool")
'''
    assert fail_code_literals(source) == set()


async def _tool_card_message(code: str, raw: str) -> str:
    """Words on the tool card for a failed gateway tool result ``{"error": raw, "code": code}``."""
    from pico_orchestrator.true_pi.client import RpcEvent
    from pico_orchestrator.true_pi.events import EventMapState, map_event

    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    state = EventMapState()
    body = json.dumps({"error": raw, "code": code, "tool": "workspace_write_file"})
    await map_event(RpcEvent({"type": "agent_start"}), emit=emit, state=state)
    await map_event(
        RpcEvent(
            {
                "type": "tool_execution_end",
                "toolName": "workspace_write_file",
                "toolCallId": "x",
                "isError": True,
                "result": {"content": [{"type": "text", "text": body}]},
            }
        ),
        emit=emit,
        state=state,
    )
    (result,) = [p for kind, p in events if kind == "tool.result"]
    assert result["code"] == code
    return result["user_message"]


# Every _abort_run code, including ones with fixed run copy, or the server's own
# tool.cancelled / run.stopped, with the tool server's own words.
@pytest.mark.parametrize(
    "code",
    [
        "tool.cancelled",
        "run.stopped",
        "run.cancelled",
        "spend.stop",
        "model.unconfigured",
        "wall.stop",
        "pi.no_progress",
        "true_pi.no_progress",
        "ask.timeout",
    ],
)
async def test_tool_stopped_with_the_run_keeps_its_card_copy(code: str) -> None:
    """The tool server answers a tool call still open when the run stops with 409
    ``{"code": …, "error": "tool cancelled"}``; that code reaches
    ``user_message_for_error`` from the tool card, not from a run."""
    msg = await _tool_card_message(code, "tool cancelled")
    assert msg == ue._CANCELLED_TEXT
    assert "重新运行" not in msg


@pytest.mark.parametrize("code", ["spend.stop", "true_pi.assistant_error"])
async def test_other_cancelled_words_are_still_relayed(code: str) -> None:
    msg = await _tool_card_message(code, "request cancelled")
    assert "request cancelled" in msg
    assert "云端任务已停止" not in msg


def test_modules_that_word_failures_are_all_classified() -> None:
    """A new module wording failures must be scanned or say why it writes no code."""
    known = {p.resolve() for p in (*FAIL_SOURCES, *NO_RUN_CODE)}
    users = {
        path.resolve()
        for path in (ROOT / "services").rglob("*.py")
        if "enrich_fail_payload" in (text := path.read_text(encoding="utf-8"))
        or "user_message_for_error" in text
    }
    assert users - known == set()


# --- the table itself ----------------------------------------------------------


def test_table_entries_are_well_formed() -> None:
    assert ue.FAIL_CODES
    for code, entry in ue.FAIL_CODES.items():
        assert entry.owner in OWNERS, code
        assert isinstance(entry.retryable, bool), code
        if entry.text is not None:
            assert teacher_safe(entry.text) == entry.text, code
            assert "Pico" not in entry.text or code in _OLD_PICO_COPY, code


# Copy that predates the table; renaming it is not this card (see report).
_OLD_PICO_COPY = {
    "true_pi.no_progress",
    "pi.no_progress",
    "runtime.loop_removed",
    "runtime.pi_required",
    "runtime.not_allowlisted",
}


@pytest.mark.parametrize(
    "code",
    [
        "true_pi.assistant_error",  # upstream 429 / 5xx after Pi's own retries
        "true_pi.stream_closed",
        "runner.restart",
        "api.restart",
    ],
)
def test_retryable_codes(code: str) -> None:
    assert ue.FAIL_CODES[code].retryable is True


@pytest.mark.parametrize(
    ("code", "owner"),
    [
        ("cancelled", "teacher_cancel"),
        ("run.cancelled", "teacher_cancel"),
        ("spend.stop", "budget_limit"),
        ("wall.stop", "budget_limit"),
        ("timeout", "budget_limit"),
        ("prompt_too_long", "input"),
    ],
)
def test_not_retryable_codes(code: str, owner: str) -> None:
    entry = ue.FAIL_CODES[code]
    assert entry.retryable is False
    assert entry.owner == owner


# --- enrich_fail_payload ---------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "retryable", "owner"),
    [
        ("runner.restart", True, "infra"),
        ("runner.box_killed", False, "infra"),
        ("true_pi.stream_closed", True, "infra"),
        ("true_pi.assistant_error", True, "model_upstream"),
        ("timeout", False, "budget_limit"),
        ("model.unconfigured", True, "model_upstream"),
    ],
)
def test_failed_status_carries_retryable_and_owner(code: str, retryable: bool, owner: str) -> None:
    status = ue.enrich_fail_payload({"status": "failed", "code": code, "reason": "x"})
    error = ue.enrich_fail_payload({"code": code, "error": "x"})
    for payload in (status, error):
        assert payload["retryable"] is retryable
        assert payload["owner"] == owner
        assert payload["user_message"]


@pytest.mark.parametrize("code", [None, "diagram.timeout"])
def test_unregistered_or_missing_code_adds_no_guess(code: str | None) -> None:
    payload = ue.enrich_fail_payload({"status": "failed", "code": code, "reason": "boom"})
    assert "retryable" not in payload and "owner" not in payload
    assert payload["user_message"]


# --- the two new runner codes ------------------------------------------------------


@pytest.mark.parametrize("code", ["runner.box_killed", "runner.restart"])
@pytest.mark.parametrize(
    "raw",
    [
        "True Pi event stream closed before agent_end",
        "True Pi produced no agent events",
        "process ended before response prompt; stderr_tail=[]",
        "true pi timeout after 21600s",
        None,
    ],
)
def test_runner_codes_have_their_own_copy(code: str, raw: str | None) -> None:
    msg = ue.user_message_for_error(raw, code=code)
    assert msg == ue.FAIL_CODES[code].text
    for word in CODE_LEAKS:
        assert word not in msg
    assert msg != ue.user_message_for_error(None, code="true_pi.stream_closed")
    assert msg != ue.user_message_for_error(None, code="api.restart")


def test_box_killed_and_restart_copy_differ() -> None:
    assert ue.FAIL_CODES["runner.box_killed"].text != ue.FAIL_CODES["runner.restart"].text
    assert "重启" in ue.FAIL_CODES["runner.restart"].text


def test_runner_restart_copy_keeps_saved_files_hint() -> None:
    msg = ue.user_message_for_error(None, code="runner.restart", has_deliverable=True)
    assert "已经生成的文件" in msg


# --- the main bubble of a failed run --------------------------------------------


@pytest.mark.parametrize(
    ("code", "raw"),
    [
        ("true_pi.rpc_error", "Request timed out."),
        ("true_pi.assistant_error", "terminated"),
    ],
)
async def test_failed_run_main_bubble_is_worded_by_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, raw: str
) -> None:
    """A failed run without text gets an error ``message.final`` (the main
    bubble); it must say what the event stream says for the same code, not
    guess from the raw words (#1578: a model timeout read as the time cap)."""
    from app import db as db_mod
    from app.auth import Principal
    from app.db import EventRow, RunRow, TaskRow, init_db, new_id
    from app.run_service import _finish_run
    from app.settings import get_settings
    from pico_orchestrator.run_types import RunResult
    from sqlalchemy import select

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'final.db'}")
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._Session = None
    await init_db()
    factory = db_mod.session_factory()
    task_id, run_id = new_id(), new_id()
    async with factory() as session:
        session.add(TaskRow(id=task_id, school_id="school-a", membership_id="m-a", title="t"))
        session.add(
            RunRow(id=run_id, task_id=task_id, status="running", prompt="写", model="pico-fast")
        )
        await session.commit()
    principal = Principal(
        school_id="school-a", membership_id="m-a", iss="edu", aud="pico",
        scopes=["ai:run"], exp=0, raw={},
    )

    await _finish_run(
        run_id,
        principal,
        RunResult(status="failed", final_text="", error=raw, code=code),
        is_mobile=False,
    )

    async with factory() as session:
        rows = (
            await session.scalars(
                select(EventRow).where(
                    EventRow.run_id == run_id, EventRow.type == "message.final"
                )
            )
        ).all()
    texts = [json.loads(r.payload_json)["text"] for r in rows]
    assert texts == [ue.user_message_for_error(raw, code=code)]
    assert "时间上限" not in texts[0]


@pytest.mark.parametrize("raw", ["workspace write timed out", "workspace read timeout"])
def test_tool_code_timeout_is_not_the_run_wall(raw: str) -> None:
    """A tool result code with timeout words (``sandbox_s1.with_io_timeout``)
    is that tool waiting too long, not the run's time cap: on the tool card,
    and on the main bubble when every write failed (#1595 验收 4)."""
    from pico_orchestrator.workbench_progress import failed_write_user_message

    assert ue.user_message_for_error(raw, code="workspace.timeout") == ue._WAIT_TEXT
    failed = {"ok": False, "error": raw, "code": "workspace.timeout"}
    bubble = failed_write_user_message([("workspace_write_file", failed)])
    assert bubble == ue._WAIT_TEXT
    assert "时间上限" not in bubble


def _compat_failed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str, code: str, *, stream: bool
):
    """POST ``/v1/chat/completions`` whose agent turn fails without text."""
    from app import db as db_mod
    from app.auth import issue_test_token
    from app.main import app
    from app.settings import get_settings
    from fastapi.testclient import TestClient
    from pico_orchestrator.run_types import RunResult

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'compat.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "")
    db_mod._engine = None
    db_mod._Session = None
    get_settings.cache_clear()

    async def failed_turn(**_kw):
        return RunResult(status="failed", final_text="", error=raw, code=code)

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", failed_turn)
    token = issue_test_token(
        school_id="school-a", membership_id="m-a", scopes=["ai:run"], settings=get_settings()
    )
    with TestClient(app) as client:
        resp = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}", "X-Pico-Membership-Id": "school-a:m-a"},
            json={
                "model": "pico-fast",
                "messages": [{"role": "user", "content": "写一份教案"}],
                "stream": stream,
            },
        )
    db_mod._engine = None
    db_mod._Session = None
    get_settings.cache_clear()
    return resp


@pytest.mark.parametrize("stream", [False, True])
def test_compat_failed_turn_is_worded_by_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """``/v1/chat/completions`` on a failed agent turn without text: the
    reply (stream: the bubble; non-stream: ``error.message``) is worded by the
    run's code, not guessed from the raw words."""
    raw, code = "Request timed out.", "true_pi.rpc_error"
    resp = _compat_failed_turn(tmp_path, monkeypatch, raw, code, stream=stream)
    want = ue.user_message_for_error(raw, code=code)
    if stream:
        said = "".join(
            (json.loads(line[6:])["choices"][0].get("delta") or {}).get("content") or ""
            for line in resp.text.splitlines()
            if line.startswith("data: {")
        )
    else:
        said = resp.json()["error"]["message"]
    assert want in said
    assert "时间上限" not in said


@pytest.mark.parametrize(
    ("code", "raw"),
    [
        ("ask.timeout", "超时未选，已停止"),
        ("timeout", "true pi timeout (timeout)"),
        ("true_pi.runtime_error", "TypeError: boom"),
        ("true_pi.rpc_error", "Request timed out."),
        ("true_pi.assistant_error", "terminated"),
    ],
)
def test_compat_failed_turn_retryable_follows_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, raw: str
) -> None:
    """The non-stream error body's ``retryable`` says what the run's event
    stream says for the same code, not what the raw words look like."""
    resp = _compat_failed_turn(tmp_path, monkeypatch, raw, code, stream=False)
    assert resp.json()["error"]["retryable"] is ue.FAIL_CODES[code].retryable


# --- RunnerTransport records why the box run ended ----------------------------------

TOKEN = "r" * 32


def _transport(tmp_path: Path, run_id: str = "run1", conv: str = "c1"):
    from pico_orchestrator.true_pi.runner import RunnerSpec, RunnerTransport, WorkspaceKey

    key = WorkspaceKey.for_run(
        school_id="s1", membership_id="m1", conversation_id=conv, run_id=run_id
    )
    return RunnerTransport(
        runner=RunnerSpec(key=key, llm_upstream="http://127.0.0.1:3000/v1", llm_key="K"),
        session_dir=tmp_path,
        tool_url="http://127.0.0.1:5555",
        tool_token="t",
        run_id=run_id,
        provider="openai",
        model="m",
        ext=ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts",
    )


class _FrameWs:
    """Server frames, then how the socket ended."""

    def __init__(self, frames: list[dict[str, Any]], end: BaseException | None = None) -> None:
        self._frames = [json.dumps(f) for f in frames]
        self._end = end

    def __aiter__(self) -> _FrameWs:
        return self

    async def __anext__(self) -> str:
        if self._frames:
            return self._frames.pop(0)
        if self._end is not None:
            raise self._end
        raise StopAsyncIteration


def _closed(code: int | None):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    return ConnectionClosedError(None if code is None else Close(code, ""), None)


@pytest.mark.parametrize(
    ("frames", "end", "expected"),
    [
        ([{"type": "exit", "code": 137}], None, "runner.box_killed"),
        ([{"type": "exit", "code": 0}], None, None),
        ([{"type": "exit", "code": 1}], None, None),
        ([], 1012, "runner.restart"),
        ([], 1011, None),
        ([], "abrupt", None),
        ([{"type": "error", "code": "runner.limit", "message": "工作区超过容量上限，已停止。"}],
         None, "runner.limit"),
        ([{"type": "error", "message": "x"}], None, "runner.error"),
    ],
)
async def test_read_ws_records_fail_code(
    tmp_path: Path, frames: list[dict[str, Any]], end: Any, expected: str | None
) -> None:
    tr = _transport(tmp_path)
    exc = _closed(None) if end == "abrupt" else (_closed(end) if end is not None else None)
    tr._ws = _FrameWs(frames, exc)
    await tr._read_ws()
    assert tr.fail_code == expected


async def test_runner_error_frame_still_ends_the_turn_with_its_code(tmp_path: Path) -> None:
    tr = _transport(tmp_path)
    tr._ws = _FrameWs([{"type": "error", "code": "runner.limit", "message": "已停止。"}])
    await tr._read_ws()
    ev = await tr._queue.get()
    assert ev.raw["type"] == "agent_end" and ev.raw["runnerCode"] == "runner.limit"


# --- against a real pi-runner (uvicorn) --------------------------------------------


@contextlib.asynccontextmanager
async def _live_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, box: list[str], **settings: Any
) -> AsyncIterator[Any]:
    """pi-runner control app on a loopback port; ``box`` stands in for docker run."""
    import uvicorn
    from pi_runner import app as runner_app
    from pi_runner.app import Runner, build_control_app
    from pi_runner.policy import RunnerSettings

    runner = Runner(
        RunnerSettings(
            token=TOKEN, workspace_root=tmp_path / "ws", min_free_mb=0, min_avail_mb=0, **settings
        )
    )

    async def docker(*args: Any, **_k: Any) -> tuple[int, str]:
        if args[:1] == ("kill",):
            for session in list(runner.sessions.values()):
                if session.proc.returncode is None:
                    session.proc.kill()
        return 0, ""

    async def gone(_name: str) -> bool:
        return False

    monkeypatch.setattr(runner_app, "docker_run_argv", lambda *_a, **_k: list(box))
    monkeypatch.setattr(runner_app, "_container_exists", gone)
    monkeypatch.setattr(runner_app, "_docker", docker)
    monkeypatch.setattr(runner_app, "QUEUE_TICK_S", 0.02)
    server = uvicorn.Server(
        uvicorn.Config(
            build_control_app(runner),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="off",
        )
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        if serving.done():
            serving.result()
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    monkeypatch.setenv("PICO_RUNNER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("PICO_RUNNER_TOKEN", TOKEN)
    try:
        yield server
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=30)


async def test_runner_shutdown_reports_restart_running_and_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping pi-runner closes every session with 1012: running and queued both see it."""
    from websockets.exceptions import ConnectionClosed

    async with _live_runner(
        tmp_path, monkeypatch, ["sh", "-c", "read line"], max_sessions=1
    ) as server:
        running = _transport(tmp_path / "a", run_id="run1", conv="c1")
        await running.start()
        waiting = _transport(tmp_path / "b", run_id="run2", conv="c2")
        in_line = asyncio.Event()

        async def queued(_ahead: int) -> None:
            in_line.set()

        waiting.on_queued = queued
        pending = asyncio.create_task(waiting.start())
        await asyncio.wait_for(in_line.wait(), timeout=10)
        server.should_exit = True
        await asyncio.wait_for(running._reader_task, timeout=20)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(pending, timeout=20)
        await running.close()
    assert running.fail_code == "runner.restart"
    assert waiting.fail_code == "runner.restart"


@pytest.mark.parametrize(("exit_code", "expected"), [(137, "runner.box_killed"), (0, None)])
async def test_box_exit_code_reaches_the_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, expected: str | None
) -> None:
    async with _live_runner(tmp_path, monkeypatch, ["sh", "-c", f"exit {exit_code}"]):
        tr = _transport(tmp_path / "a")
        await tr.start()
        await asyncio.wait_for(tr._reader_task, timeout=20)
        await tr.close()
    assert tr.fail_code == expected


# --- the run reports the runner's code on every way it can end ----------------------


class Principal:
    def __init__(self) -> None:
        self.school_id = "school-a"
        self.membership_id = "member-a"
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


class _ClosingFakeTransport(FakeTransport):
    """Event stream hits EOF right after the scripted events (box gone)."""

    async def start(self) -> None:
        await super().start()
        await self._event_q.put(None)


class _DeadAckTransport(FakeTransport):
    """Box died while the prompt waited for its ack."""

    async def wait_response(self, command_type: str, **_k: Any) -> dict[str, Any]:
        raise TruePiClientError(f"process ended before response {command_type}; stderr_tail=[]")


class _StartBlowsUp(FakeTransport):
    async def start(self) -> None:
        raise RuntimeError("socket gone")


def _limit_turn() -> list[dict[str, Any]]:
    from pico_orchestrator.true_pi.runner import _runner_error_event

    return [
        {"type": "agent_start"},
        _runner_error_event("runner.limit", "工作区超过容量上限，已停止。").raw,
    ]


@pytest.mark.parametrize(
    ("make", "fail_code", "old_code"),
    [
        (lambda: _ClosingFakeTransport(scripted=[{"type": "agent_start"}], assistant_text=""),
         "runner.box_killed", "true_pi.stream_closed"),
        (lambda: _ClosingFakeTransport(scripted=[{"type": "agent_start"}], assistant_text=""),
         "runner.restart", "true_pi.stream_closed"),
        (lambda: _ClosingFakeTransport(scripted=[], assistant_text=""),
         "runner.box_killed", "true_pi.no_events"),
        (lambda: _DeadAckTransport(assistant_text=""), "runner.box_killed", "true_pi.rpc_error"),
        (lambda: _StartBlowsUp(assistant_text=""), "runner.restart", "true_pi.runtime_error"),
        (lambda: FakeTransport(scripted=_limit_turn(), assistant_text=""),
         "runner.limit", "true_pi.assistant_error"),
    ],
)
async def test_run_fails_with_the_runner_code(make: Any, fail_code: str, old_code: str) -> None:
    from pico_orchestrator.brain_ha import should_failover

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = make()
    transport.fail_code = fail_code
    result = await run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=transport,
        run_id="fail-code-t",
    )
    assert result.status == "failed"
    assert result.code == fail_code, f"was {old_code} before #1595"
    assert not should_failover(result, first=True)
    status = [p for k, p in events if k == "run.status"][-1]
    err_ev = [p for k, p in events if k == "run.error"][-1]
    entry = ue.FAIL_CODES[fail_code]
    for payload in (status, err_ev):
        assert payload["code"] == fail_code
        assert payload["retryable"] is entry.retryable
        assert payload["owner"] == entry.owner
        for word in CODE_LEAKS:
            assert word not in payload["user_message"]


async def test_runner_restart_in_line_keeps_its_code_through_the_model_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """pi-runner restarts while the run waits in line: websockets raises its own
    ConnectionClosedError, the words say "connection", and still the run ends as
    runner.restart on the head model; a second model would hit the same restart."""
    from unittest.mock import AsyncMock

    from pico_orchestrator import brain_ha, provider
    from pico_orchestrator.true_pi import runner, runtime
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    config = provider.ProviderConfig(
        name="openai", base_url="https://gateway.example/v1", api_key="test", model="head",
    )
    monkeypatch.setattr(provider, "resolve_provider", lambda: config)
    monkeypatch.setattr(runtime, "resolve_provider", lambda: config)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda *a, **kw: ["head", "backup"])
    monkeypatch.setattr(runtime, "box_mode_for", lambda *a, **kw: True)
    monkeypatch.setattr(runtime, "persist_memory_dir", lambda **kw: None)
    monkeypatch.setattr(runtime.ToolServer, "start", AsyncMock(return_value="https://tools.example"))
    monkeypatch.setattr(runtime.ToolServer, "stop", AsyncMock())
    starts: list[str] = []

    class InLine(FakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(scripted=[], assistant_text="")
            self.model = kwargs["model"]

        def prepare_agent_home(self) -> None:
            return None

        async def start(self) -> None:
            starts.append(self.model)
            exc = ConnectionClosedError(Close(1012, "service restart"), None)
            # What RunnerTransport.start does with it while waiting for ready.
            if runner._runner_restarted(exc):
                self.fail_code = runner.RESTART_CODE
            raise exc

    monkeypatch.setattr(runner, "RunnerTransport", InLine)

    async def emit(k: str, p: dict[str, Any]) -> None:
        return None

    result = await runtime.run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(backend_model="head", min_artifacts=0, max_seconds=60),
        session_dir=tmp_path,
        run_id="restart-in-line",
    )
    assert starts == ["head"]
    assert result.status == "failed"
    assert result.code == "runner.restart"
    assert "ConnectionClosedError" in (result.error or "")


async def test_fake_transport_without_runner_keeps_old_codes() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=_ClosingFakeTransport(scripted=[{"type": "agent_start"}], assistant_text=""),
        run_id="fail-code-old",
    )
    assert result.code == "true_pi.stream_closed"


# --- the upstream's own reason, not a retryable model error ------------------------


def _error_turn(message: str) -> list[dict[str, Any]]:
    return [
        {"type": "agent_start"},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": message,
            },
        },
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]


@pytest.mark.parametrize(
    ("relay", "error", "code", "retryable", "owner"),
    [
        (401, "401 无效的令牌", "model.unauthorized", False, "model_upstream"),
        (
            400,
            "400 prompt is too long: 300000 tokens > 200000 maximum",
            "prompt_too_long",
            False,
            "input",
        ),
        # Not the run's own reason: Pi's retries are spent, the next turn may work.
        (503, "503 upstream temporarily unavailable", "true_pi.assistant_error", True, "model_upstream"),
        # A bare 401 the relay never sent is our own run proxy's, not the key's.
        (None, "401 proxy.no_run", "true_pi.assistant_error", True, "model_upstream"),
    ],
)
async def test_upstream_error_fails_with_its_own_code(
    relay: int | None, error: str, code: str, retryable: bool, owner: str
) -> None:
    from pico_orchestrator import upstream

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    run_id = f"upstream-{relay}-{code}"
    if relay is not None:
        upstream.note_upstream_error(run_id, relay, error)
    result = await run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=FakeTransport(scripted=_error_turn(error), assistant_text=""),
        run_id=run_id,
    )
    assert result.status == "failed" and result.code == code
    status = [p for k, p in events if k == "run.status"][-1]
    err_ev = [p for k, p in events if k == "run.error"][-1]
    for payload in (status, err_ev):
        assert payload["code"] == code
        assert payload["retryable"] is retryable
        assert payload["owner"] == owner
        # The teacher reads what the old code gave them.
        assert payload["user_message"] == ue.user_message_for_error(
            error, code="true_pi.assistant_error"
        )


# --- teacher cancel: run.status says so and that it is not retryable -----------------


def test_cancelled_status_carries_code_flags_and_teacher_words() -> None:
    out = ue.enrich_fail_payload({"status": "cancelled", "code": "cancelled"})
    assert out == {
        "status": "cancelled",
        "code": "cancelled",
        "retryable": False,
        "owner": "teacher_cancel",
    }
    # The timeline shows the code name when user_message is missing.
    assert ue.cancelled_status() == {**out, "user_message": ue._CANCELLED_TEXT}
    assert ue.enrich_fail_payload({"status": "cancelled"}) == {"status": "cancelled"}


def test_relay_refused_key_without_401_in_the_words() -> None:
    assert ue.user_message_for_error("无效的令牌", code="model.unauthorized") == (
        "AI 暂时连不上，请过一会儿再发一次。不是你的问题写错。"
    )


def _cancelled_flags(payload: dict[str, Any]) -> None:
    assert payload["status"] == "cancelled"
    assert payload["code"] == "cancelled"
    assert payload["retryable"] is False
    assert payload["owner"] == "teacher_cancel"


async def _cancelled() -> bool:
    return True


async def test_true_pi_cancel_status_carries_code() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=FakeTransport(scripted=[], assistant_text=""),
        run_id="cancel-t",
    )
    assert result.status == "cancelled"
    (status,) = [p for k, p in events if k == "run.status"]
    _cancelled_flags(status)
    assert status["user_message"] == ue._CANCELLED_TEXT


@pytest.fixture
async def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from app import db as dbmod
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'codes.db'}")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await dbmod.init_db()
    yield dbmod.session_factory()
    get_settings.cache_clear()


async def _ledger_run(factory: Any, *, status: str = "running", cancel: int = 0) -> str:
    from app.db import RunRow, TaskRow, new_id

    async with factory() as session:
        task = TaskRow(id=new_id(), school_id="school-a", membership_id="member-a", title="t")
        run = RunRow(
            id=new_id(), task_id=task.id, status=status, prompt="p", cancel_requested=cancel
        )
        session.add_all((task, run))
        await session.commit()
        return run.id


async def _statuses(factory: Any, run_id: str) -> list[dict[str, Any]]:
    from app.db import EventRow
    from sqlalchemy import select

    async with factory() as session:
        rows = await session.execute(
            select(EventRow)
            .where(EventRow.run_id == run_id, EventRow.type == "run.status")
            .order_by(EventRow.seq)
        )
        return [r.payload for r in rows.scalars()]


async def test_restart_reconcile_cancel_carries_code(ledger: Any) -> None:
    from app.run_service import reconcile_orphaned_runs

    stopped = await _ledger_run(ledger, cancel=1)
    lost = await _ledger_run(ledger)
    async with ledger() as session:
        assert await reconcile_orphaned_runs(session) == {
            "cancelled": 1,
            "failed": 1,
            "resumable": 0,
        }
    (cancelled,) = await _statuses(ledger, stopped)
    _cancelled_flags(cancelled)
    assert cancelled["user_message"] == ue.user_message_for_error("cancelled", code="cancelled")
    # A failure keeps its own flags.
    (failed,) = await _statuses(ledger, lost)
    assert failed["code"] == "api.restart"
    assert failed["retryable"] is True and failed["owner"] == "infra"


async def test_run_cancelled_before_start_carries_code(ledger: Any) -> None:
    from types import SimpleNamespace

    from app.run_service import _execute_run

    run_id = await _ledger_run(ledger, status="cancelled", cancel=1)
    await _execute_run(run_id, SimpleNamespace(school_id="school-a", membership_id="member-a"))
    (status,) = await _statuses(ledger, run_id)
    _cancelled_flags(status)


async def test_crash_after_cancel_carries_code(ledger: Any) -> None:
    from types import SimpleNamespace

    from app.run_service import fail_run

    principal = SimpleNamespace(school_id="school-a", membership_id="member-a")
    stopped = await _ledger_run(ledger, cancel=1)
    await fail_run(stopped, principal, RuntimeError("database is locked"))
    (status,) = await _statuses(ledger, stopped)
    _cancelled_flags(status)
    crashed = await _ledger_run(ledger)
    await fail_run(crashed, principal, RuntimeError("database is locked"))
    (failed,) = await _statuses(ledger, crashed)
    assert failed["status"] == "failed" and "code" not in failed
    assert "retryable" not in failed and "owner" not in failed


@pytest.mark.parametrize("error", [
    "OpenAI API error (503): no available channel for model deepseek-flash",
    "OpenAI API error (401): invalid api key",
    "OpenAI API error (500): upstream error: do_request_failed",
    (
        '500: {"message":"upstream 500: internal server error","type":"new_api_error",'
        '"code":"bad_response_status_code"}'
    ),
    (
        '502: {"message":"upstream 502: bad gateway","type":"new_api_error",'
        '"code":"bad_response_status_code"}'
    ),
    "OpenAI API error (500): do_request_failed (request id: 2026122411524123W6PHaGlr)",
    "OpenAI API error (500): do request failed (request id: 2026122411429123W6PHaGlr)",
    "Connection error.",
])
async def test_workbench_deepseek_outage(monkeypatch, error):
    from pico_orchestrator.true_pi import runtime

    monkeypatch.delenv("PICO_BRAIN_FALLBACKS", raising=False)
    attempts, events = [], []
    run_once = runtime._run_true_pi_once

    async def offline(**kwargs):
        attempts.append(kwargs["caps"].backend_model)
        kwargs["transport"] = FakeTransport(scripted=_error_turn(error), assistant_text="")
        return await run_once(**kwargs)

    async def emit(kind, payload):
        events.append((kind, payload))

    monkeypatch.setattr(runtime, "_run_true_pi_once", offline)
    result = await run_true_pi_agent(
        prompt="整理文档", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(backend_model="deepseek-flash"),
    )
    assert result.status == "failed"
    assert attempts == ["deepseek-flash"]
    status = [p for k, p in events if k == "run.status"][-1]
    assert status["status"] == "failed"
    assert status["user_message"] == "AI 暂时连不上，请过一会儿再发一次。不是你的问题写错。"
