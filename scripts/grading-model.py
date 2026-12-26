#!/usr/bin/env python3
"""Switch exam marking models (pico#1379): one command, no restart, per school or default.

Owner 11-02「阅卷需要单列，至于用哪个模型 我需要灵活可方便切换」. Marking tickets
(``ai:exam-grading``) read ``data/grading-models.json`` inside pico-api on each call:
``ocr`` = handwriting transcription (lane ``pico-ocr``), ``score`` = scoring,
``rubric`` = rubric generation (lane ``pico-rubric``).
Marking scores once (owner 11-05「不搞双评」): the old ``score2`` key is ignored and
dropped on the next write.

1. Preflight the new model straight at the relay on the marking token
   (``PICO_GRADING_API_KEY``, New API group ``grading``) — that group is exactly
   what marking will hit: ocr must read the probe image, score must answer text
   and read the image (scoring falls back to the picture when transcription fails).
   A few calls on the marking token, never on chat's.
2. Write the file through the api container (atomic rename). Pico picks it up on
   the next call; nothing restarts.
3. One trail line in ~/pico-env-changes.log: what, old -> new, card, why.

Host-only. Never prints keys.

    python3 scripts/grading-model.py show
    python3 scripts/grading-model.py set --school <id> --score gemini-3.8-flash \\
        --card edu-core#4576 --why "G26 补评用 Gemini"
    python3 scripts/grading-model.py set --ocr gemini-3.8-flash --card ... --why ... --dry-run
    python3 scripts/grading-model.py clear --school <id> --card ... --why ...
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = os.environ.get("PICO_GRADING_API_CONTAINER", "")
CONFIG = "/app/data/grading-models.json"
LOCK = Path("/tmp/pico-grading-models.lock")
TRAIL = Path.home() / "pico-env-changes.log"
ROLES = ("ocr", "score", "verify", "rubric")


def _brain_switch():
    spec = importlib.util.spec_from_file_location("brain_switch", ROOT / "scripts" / "brain-switch.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "scripts"))
    spec.loader.exec_module(mod)
    return mod


bs = _brain_switch()


def resolve_api_container() -> str:
    if API.strip():
        return API.strip()
    out = subprocess.run([
        "docker", "ps", "--filter", "label=com.docker.compose.project=pico",
        "--filter", "label=com.docker.compose.service=pico-api",
        "--filter", "status=running", "--format", "{{.Names}}",
    ], capture_output=True, text=True, check=True)
    names = out.stdout.strip().splitlines()
    if not names:
        raise RuntimeError("no running pico-api container")
    return names[0]


def read_config() -> dict:
    code = (
        f"from pathlib import Path;p=Path({CONFIG!r});"
        "print(p.read_text(encoding='utf-8') if p.is_file() else '{}')"
    )
    out = subprocess.run(
        ["docker", "exec", resolve_api_container(), "python3", "-c", code],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(out.stdout or "{}")
    return data if isinstance(data, dict) else {}


def write_config(data: dict) -> None:
    for layer in [data.get("default") or {}, *(data.get("schools") or {}).values()]:
        for role in [r for r in layer if r not in ROLES]:
            layer.pop(role)  # retired roles (score2) go with the next write
    code = (
        "import json,os,sys;d=sys.stdin.read();json.loads(d);"
        f"t='{CONFIG}.tmp';open(t,'w',encoding='utf-8').write(d);os.replace(t,'{CONFIG}')"
    )
    subprocess.run(
        ["docker", "exec", "-i", resolve_api_container(), "python3", "-c", code],
        input=json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        text=True,
        check=True,
    )


def env_defaults(env: dict[str, str]) -> dict[str, str]:
    """What marking uses with no file entry (Pico's own fallback, same order)."""
    return {
        "ocr": env.get("PICO_OCR_MODEL", ""),
        "score": env.get("DEEPSEEK_MODEL", ""),
        "verify": env.get("PICO_OCR_VERIFY_MODEL") or env.get("DEEPSEEK_MODEL", ""),
        "rubric": env.get("PICO_RUBRIC_MODEL") or env.get("PICO_OCR_MODEL", "") or env.get("DEEPSEEK_MODEL", ""),
    }


def effective(data: dict, school: str | None, env: dict[str, str]) -> dict[str, str]:
    base = env_defaults(env)
    layers = [data.get("default") or {}]
    if school:
        layers.append((data.get("schools") or {}).get(school) or {})
    file_ocr = ""
    file_rubric = ""
    for layer in layers:
        for role in ROLES:
            value = str(layer.get(role) or "").strip()
            if not value:
                continue
            base[role] = value
            if role == "ocr":
                file_ocr = value
            elif role == "rubric":
                file_rubric = value
    if not file_rubric:
        base["rubric"] = (
            file_ocr
            or env.get("PICO_RUBRIC_MODEL", "").strip()
            or env.get("PICO_OCR_MODEL", "").strip()
            or base["score"]
        )
    return base


def _uses_responses(model: str) -> bool:
    return model.strip().lower().startswith(("gpt-", "grok-"))


def _responses_input(content) -> list[dict]:
    if isinstance(content, str):
        return [{"role": "user", "content": [{"type": "input_text", "text": content}]}]
    parts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            parts.append({"type": "input_text", "text": str(part.get("text") or "")})
        elif part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            if url:
                parts.append({"type": "input_image", "image_url": url})
    return [{"role": "user", "content": parts}]


def responses_probe(base: str, key: str, model: str, content, want: str) -> dict:
    """Streaming Responses preflight for GPT/Grok models (pico#1502; Responses requires stream:true)."""
    t0 = time.time()
    body = {
        "model": model,
        "stream": True,
        "store": False,
        "input": _responses_input(content),
        "reasoning": {"effort": "low"},
    }
    req = urllib.request.Request(
        base.rstrip("/") + "/responses",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    chunks: list[str] = []
    completed = ""
    saw_completed = False
    err = ""
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    ev = json.loads(payload)
                except ValueError:  # swallow-ok: ignore non-JSON SSE heartbeat lines
                    continue
                etype = ev.get("type")
                if etype == "response.output_text.delta" and ev.get("delta"):
                    chunks.append(str(ev["delta"]))
                elif etype == "response.completed" and isinstance(ev.get("response"), dict):
                    saw_completed = True
                    completed = bs.reply_text(ev["response"])
                elif etype == "response.failed":
                    resp_err = (ev.get("response") or {}).get("error") or ev.get("error") or "response.failed"
                    err = f"response.failed: {str(resp_err)[:200]}"
                    break
    except urllib.error.HTTPError as exc:
        if not err:
            err = f"HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:200]}"
    except Exception as exc:  # noqa: BLE001 — report, never raise mid-switch
        if not err:
            err = f"{type(exc).__name__}: {str(exc)[:200]}"
    reply = "".join(chunks) or completed
    if not err and not saw_completed:
        err = "incomplete responses stream (missing response.completed)"
    return {
        "ok": not err and saw_completed and want in reply,
        "s": round(time.time() - t0, 1),
        "err": err,
        "reply": reply[:80],
    }


def _probe_model(role: str, base: str, key: str, model: str, content, want: str) -> dict:
    if role == "verify" and _uses_responses(model):
        return responses_probe(base, key, model, content, want)
    return bs.relay_probe(base, key, model, content, want)


def preflight(base: str, key: str, changes: dict[str, str], long_only: frozenset[str]) -> bool:
    ok = True
    for role, model in changes.items():
        if model in long_only:
            print("BLOCKED", f"{model} 只给多轮会话用，不能阅卷", flush=True)
            ok = False
            continue
        row = {"image": _probe_model(role, base, key, model, bs.image_content(bs.IMAGE_ASK), bs.IMAGE_WANT)}
        if role in {"score", "rubric"}:
            row["text"] = _probe_model(role, base, key, model, bs.TEXT_ASK, bs.TEXT_WANT)
        print(json.dumps({"preflight": role, "model": model, **row}, ensure_ascii=False), flush=True)
        if not all(r["ok"] for r in row.values()):
            print("BLOCKED", f"{role} 模型 {model} 在阅卷分组里不通（文字或读图）", flush=True)
            ok = False
    return ok


@contextmanager
def config_lock():
    """Serialize concurrent switches: re-read, merge and atomic write under one lock."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def apply_update(
    *,
    cmd: str,
    school: str,
    changes: dict[str, str],
    env: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    with config_lock():
        data = read_config()
        before = effective(data, school or None, env)
        if cmd == "clear":
            (data.get("schools") or {}).pop(school, None)
        else:
            layer = (
                data.setdefault("schools", {}).setdefault(school, {})
                if school
                else data.setdefault("default", {})
            )
            layer.update(changes)
        write_config(data)
        after = effective(read_config(), school or None, env)
    return before, after


def trail(card: str, why: str, what: str) -> None:
    stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    with TRAIL.open("a", encoding="utf-8") as f:
        f.write(f"{stamp} {card} {CONFIG} [grading-model] {what}. Why: {why}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    for name in ("set", "clear"):
        p = sub.add_parser(name)
        p.add_argument("--school", default="", help="school_id; empty = default for every school")
        if name == "set":
            p.add_argument("--ocr", default="", help="handwriting transcription model")
            p.add_argument("--score", default="", help="scoring model")
            p.add_argument("--verify", default="", help="formula secondary verification model")
            p.add_argument("--rubric", default="", help="rubric generation model")
            p.add_argument("--dry-run", action="store_true", help="preflight only, write nothing")
        p.add_argument("--card", required=True)
        p.add_argument("--why", required=True)
    args = ap.parse_args()

    env = bs.env_file(bs.PICO_ENV)
    data = read_config()
    if args.cmd == "show":
        print(json.dumps({"file": data, "env_defaults": env_defaults(env),
                          "grading_key": bool(env.get("PICO_GRADING_API_KEY"))}, ensure_ascii=False, indent=2))
        return 0

    school = args.school.strip()
    changes: dict[str, str] = {}
    if args.cmd == "clear":
        if not school:
            print("clear 要 --school（默认那层用 set 改）")
            return 2
    else:
        changes = {r: getattr(args, r).strip() for r in ROLES if getattr(args, r).strip()}
        if not changes:
            print("set 要 --ocr / --score / --verify / --rubric")
            return 2
        base, key = env.get("DEEPSEEK_BASE_URL", ""), env.get("PICO_GRADING_API_KEY", "")
        if not base or not key:
            print("MISSING DEEPSEEK_BASE_URL / PICO_GRADING_API_KEY")
            return 2
        long_only = frozenset(
            m.strip() for m in env.get("PICO_LONG_SESSION_MODELS", "gpt-5.6-sol").split(",") if m.strip()
        )
        if not preflight(base, key, changes, long_only):
            print("NOT SWITCHED")
            return 1
        if args.dry_run:
            print("PREFLIGHT OK (dry-run, not switched)")
            return 0
    before, after = apply_update(cmd=args.cmd, school=school, changes=changes, env=env)
    what = "; ".join(f"{school or 'default'}.{r}: {before[r] or '-'} -> {after[r] or '-'}" for r in ROLES
                     if before[r] != after[r]) or "no change"
    trail(args.card, args.why, what)
    print("SWITCHED", what)
    return 0


if __name__ == "__main__":
    sys.exit(main())
