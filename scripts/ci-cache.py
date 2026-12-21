#!/usr/bin/env python3
"""CI dependency cache key, verification, fallback-install and save helper (pico#1859)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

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
    epoch = os.environ.get("PICO_CI_CACHE_EPOCH") or datetime.now(UTC).strftime("%Y-%m-%d")
    tool_ver = f"py{sys.version.split()[0]}-{hashlib.sha256(os.path.realpath(sys.executable).encode()).hexdigest()[:12]}"
    lock_h = h.hexdigest()
    key = f"pico-{kind}-v1-{os_id}-{arch}-{tool_ver}-{lock_h[:16]}-{epoch}"
    return {"kind": kind, "os_id": os_id, "arch": arch, "tool_ver": tool_ver, "lock_sha256": lock_h, "epoch": epoch, "key": key}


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


def _probe(root: Path) -> str | None:
    py, py3 = root / "bin/python", root / "bin/python3"
    if not (py.is_file() and py3.is_file() and os.access(py, os.X_OK) and os.path.realpath(py) == os.path.realpath(sys.executable)):
        return "venv python missing or interpreter mismatch"
    if _exec_probe([str(py), "-m", "pip", "check"])[0] != 0:
        return "pip check failed"
    for tool in ("ruff", "pytest"):
        tp = root / "bin" / tool
        if tp.exists() and _exec_probe([str(tp), "--version"])[0] != 0:
            return f"{tool} probe failed"
    return None


def _verify(kind: str, root: Path, repo: Path, clean_on_fail: bool) -> int:
    spec = _spec(kind, repo)
    err = "cache dir missing or empty" if (not root.is_dir() or not any(root.iterdir())) else (_check_clean(root) or _probe(root))
    if err:
        print(f"cache-verify FAIL [{kind}]: {err}", file=sys.stderr)
        if clean_on_fail and root.exists():
            shutil.rmtree(root)
        return 1
    print(f"cache-verify OK [{kind}]: {spec['key']}")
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
        if _verify(kind, root, repo, clean_on_fail=False) != 0:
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
