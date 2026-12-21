#!/usr/bin/env python3
"""CI dependency cache key, verification, fallback-install and save helper (pico#1859)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

PY_IMPORTS = ("fastapi", "uvicorn", "sqlalchemy", "aiosqlite", "httpx", "jwt", "openai", "jsonschema", "PIL", "docx", "pptx", "openpyxl", "pytest", "xdist", "playwright", "pypdfium2")
META_NAME, META_FIELDS = ".pico-cache-meta.json", ("kind", "os_id", "arch", "tool_ver", "lock_sha256")
TAINT_NAMES = frozenset({".env", "storageState.json", "junit.xml", "__pycache__"})
TAINT_SUFFIXES = (".pem", ".key", ".p12", ".sqlite", ".db")


def _os_id() -> str:
    p = Path("/etc/os-release")
    kv = {k: v.strip('"') for ln in p.read_text("utf-8").splitlines() if "=" in ln for k, v in [ln.split("=", 1)]} if p.is_file() else {}
    return f"{kv['ID']}-{kv['VERSION_ID']}" if kv.get("ID") and kv.get("VERSION_ID") else kv.get("ID") or platform.system().lower()


def _spec(kind: str, repo: Path) -> dict[str, str]:
    if kind != "python":
        raise ValueError(f"unknown kind: {kind}")
    h = hashlib.sha256()
    for rel in ("requirements.txt", "requirements-dev.txt"):
        p = repo / rel
        if not p.is_file():
            raise FileNotFoundError(f"missing lockfile: {rel}")
        h.update(rel.encode() + b"\0" + p.read_bytes() + b"\0")
    os_id, arch = _os_id(), platform.machine()
    tool_ver = f"py{sys.version.split()[0]}-{hashlib.sha256(os.path.realpath(sys.executable).encode()).hexdigest()[:12]}"
    lock_h = h.hexdigest()
    return {"kind": kind, "os_id": os_id, "arch": arch, "tool_ver": tool_ver, "lock_sha256": lock_h, "key": f"pico-{kind}-v1-{os_id}-{arch}-{tool_ver}-{lock_h[:16]}"}


def _check_clean(root: Path) -> str | None:
    if not root.is_dir():
        return "cache dir missing"
    bad = next((e for e in root.iterdir() if e.name in TAINT_NAMES or e.name.startswith((".env.", "id_rsa", "id_ed25519")) or e.name.endswith(TAINT_SUFFIXES)), None)
    return f"disallowed cache entry: {bad}" if bad else None


def _exec_probe(cmd: list[str]) -> tuple[int, str]:
    if not (Path(cmd[0]).is_file() and os.access(cmd[0], os.X_OK)):
        return -1, f"missing executable: {cmd[0]}"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return r.returncode, r.stdout + r.stderr
    except OSError as exc:
        return -1, f"exec error: {exc}"


def _probe(root: Path, repo: Path) -> str | None:
    py, py3 = root / "bin/python", root / "bin/python3"
    if not (py.is_file() and py3.is_file() and os.access(py, os.X_OK) and os.path.realpath(py) == os.path.realpath(sys.executable)):
        return "venv python missing or interpreter mismatch"
    if _exec_probe([str(py), "-c", f"import {','.join(PY_IMPORTS)}"])[0] != 0:
        return "venv import probe failed"
    m = re.search(r"(?m)^\s*ruff==([0-9A-Za-z._-]+)\s*$", (repo / "requirements-dev.txt").read_text("utf-8"))
    rc, out = _exec_probe([str(root / "bin/ruff"), "--version"])
    if not m or rc != 0 or m.group(1) not in out:
        return "ruff missing or version mismatch"
    return None if _exec_probe([str(root / "bin/pytest"), "--version"])[0] == 0 else "pytest probe failed"


def _verify(kind: str, root: Path, repo: Path, clean_on_fail: bool) -> int:
    spec, meta = _spec(kind, repo), root / META_NAME
    if not root.is_dir() or not any(root.iterdir()):
        err = "cache dir missing or empty"
    elif not meta.is_file():
        err = "cache metadata missing"
    else:
        try:
            saved = json.loads(meta.read_text("utf-8"))
            err = "metadata mismatch" if not isinstance(saved, dict) or any(saved.get(k) != spec[k] for k in META_FIELDS) else (_check_clean(root) or _probe(root, repo))
        except (OSError, json.JSONDecodeError) as exc:
            err = f"corrupt metadata: {exc}"
    if err:
        print(f"cache-verify FAIL [{kind}]: {err}", file=sys.stderr)
        if clean_on_fail and root.exists():
            shutil.rmtree(root)
        return 1
    print(f"cache-verify OK [{kind}]: {spec['key']}")
    return 0


def _mark(kind: str, root: Path, repo: Path) -> int:
    spec, meta = _spec(kind, repo), root / META_NAME
    if err := _check_clean(root):
        print(f"cache-mark FAIL [{kind}]: {err}", file=sys.stderr)
        return 1
    meta.write_text(json.dumps({k: spec[k] for k in META_FIELDS}, sort_keys=True), encoding="utf-8")
    if _verify(kind, root, repo, clean_on_fail=False) != 0:
        meta.unlink(missing_ok=True)
        return 1
    return 0


def _append(path: str | None, line: str) -> None:
    if path:
        with Path(path).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _install_python(root: Path, repo: Path) -> None:
    subprocess.run([sys.executable, "-m", "venv", str(root)], check=True)
    for args in (("-m", "pip", "install", "-U", "pip"), ("-m", "pip", "install", "-r", str(repo / "requirements-dev.txt"))):
        subprocess.run([str(root / "bin/python"), *args], check=True)


def _ensure(kind: str, root: Path, repo: Path, gh_output: str | None) -> int:
    installed = _verify(kind, root, repo, clean_on_fail=True) != 0
    if installed:
        _install_python(root, repo)
        if _mark(kind, root, repo) != 0:
            return 1
    for env_k, val in (("GITHUB_PATH", str(root / "bin")), ("GITHUB_ENV", f"VIRTUAL_ENV={root}")):
        _append(os.environ.get(env_k), val)
    _append(gh_output, f"installed={'true' if installed else 'false'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("env-key", "verify", "ensure"))
    for f, k in (("--kind", {"required": True}), ("--repo", {"default": "."}), ("--root", {}), ("--github-output", {}), ("--clean-on-fail", {"action": "store_true"})):
        ap.add_argument(f, **k)
    ns = ap.parse_args()
    try:
        repo = Path(ns.repo).expanduser().resolve()
        if ns.cmd == "env-key":
            spec = _spec(ns.kind, repo)
            _append(ns.github_output, f"key={spec['key']}")
            print(json.dumps(spec, sort_keys=True))
            return 0
        if not ns.root:
            raise ValueError("--root is required")
        root = Path(ns.root).expanduser().resolve()
        return _verify(ns.kind, root, repo, ns.clean_on_fail) if ns.cmd == "verify" else _ensure(ns.kind, root, repo, ns.github_output)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ci-cache FAIL [{ns.cmd}]: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
