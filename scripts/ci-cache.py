#!/usr/bin/env python3
"""CI dependency cache key, verification, fallback-install and save helper (pico#1859)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

TAINT_NAMES = frozenset({".env", "storageState.json", "junit.xml", "__pycache__"})
TAINT_SUFFIXES = (".pem", ".key", ".p12", ".sqlite", ".db")
PI_CFG_REL = "services/orchestrator/pico_orchestrator/true_pi/config.py"
PW_NODE_DIRS = {"playwright-librechat": "apps/librechat", "playwright-ext": "apps/browser-extension"}


def _os_id() -> str:
    p = Path("/etc/os-release")
    kv = {k: v.strip('"') for ln in p.read_text("utf-8").splitlines() if "=" in ln for k, v in [ln.split("=", 1)]} if p.is_file() else {}
    return f"{kv['ID']}-{kv['VERSION_ID']}" if kv.get("ID") and kv.get("VERSION_ID") else kv.get("ID") or platform.system().lower()


def _cmd_ver(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip().splitlines()[0].lstrip("v")


def _hash_files(repo: Path, rels: tuple[str, ...], extra: bytes = b"") -> str:
    h = hashlib.sha256(extra)
    for rel in rels:
        p = repo / rel
        if not p.is_file():
            raise FileNotFoundError(f"missing lockfile: {rel}")
        h.update(rel.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _pi_pkg(repo: Path) -> tuple[str, str, str]:
    p = repo / PI_CFG_REL
    if not p.is_file():
        raise FileNotFoundError(f"missing lockfile: {PI_CFG_REL}")
    m = re.search(r'^PINNED_PI_PACKAGE\s*=\s*["\']([^"\']+)["\']', p.read_text("utf-8"), re.MULTILINE)
    if not m:
        raise ValueError("PINNED_PI_PACKAGE not found in true_pi/config.py")
    pkg = os.environ.get("PICO_TRUE_PI_PACKAGE", "").strip() or m.group(1)
    name, sep, ver = pkg.rpartition("@")
    if not sep or not name or not ver:
        raise ValueError(f"unpinned pi package: {pkg}")
    return pkg, name, ver


def _librechat_layout(repo: Path) -> tuple[dict, list[str], dict[str, str]]:
    p = repo / "apps/librechat/package-lock.json"
    if not p.is_file():
        raise FileNotFoundError("missing lockfile: apps/librechat/package-lock.json")
    data = json.loads(p.read_text("utf-8"))
    pkgs = data.get("packages") or {}
    ws_dirs = sorted({k.split("/node_modules/")[0] for k, v in pkgs.items() if "/node_modules/" in k and not k.startswith("node_modules/") and not v.get("optional")})
    ws_links = {k: v["resolved"] for k, v in pkgs.items() if k.startswith("node_modules/") and v.get("link") and v.get("resolved")}
    return data, ws_dirs, ws_links


def _venv_py() -> str:
    ve = os.environ.get("VIRTUAL_ENV")
    if ve and (p := Path(ve) / "bin/python").is_file():
        return str(p)
    return sys.executable


def _pw_py_info() -> tuple[str, Path]:
    code = "import importlib.metadata as m, pathlib, playwright; print(m.version('playwright')); print(pathlib.Path(playwright.__file__).parent / 'driver/package/browsers.json')"
    lines = subprocess.run([_venv_py(), "-c", code], capture_output=True, text=True, check=True).stdout.strip().splitlines()
    return lines[0], Path(lines[1])


def _pw_revs(kind: str, repo: Path) -> tuple[str, str, str]:
    if kind == "playwright-py":
        ver, bj = _pw_py_info()
    else:
        pw_dir = repo / PW_NODE_DIRS[kind] / "node_modules/playwright-core"
        ver = json.loads((pw_dir / "package.json").read_text("utf-8"))["version"]
        bj = pw_dir / "browsers.json"
    browsers = {b["name"]: b["revision"] for b in json.loads(bj.read_text("utf-8")).get("browsers", [])}
    if "chromium" not in browsers or "chromium-headless-shell" not in browsers:
        raise ValueError(f"missing chromium revisions in {bj}")
    return ver, str(browsers["chromium"]), str(browsers["chromium-headless-shell"])


def _spec(kind: str, repo: Path) -> dict[str, str]:
    os_id, arch = _os_id(), platform.machine()
    daily = os.environ.get("PICO_CI_CACHE_EPOCH") or datetime.now(UTC).strftime("%Y-%m-%d")
    locked = os.environ.get("PICO_CI_CACHE_EPOCH") or "locked"
    if kind == "python":
        lock_h, epoch = _hash_files(repo, ("requirements.txt", "requirements-dev.txt")), daily
        tool_ver = f"py{sys.version.split()[0]}-{hashlib.sha256(os.path.realpath(sys.executable).encode()).hexdigest()[:12]}"
    elif kind == "pi":
        pkg, _, _ = _pi_pkg(repo)
        lock_h, epoch = _hash_files(repo, (PI_CFG_REL,), extra=pkg.encode() + b"\0"), daily
        tool_ver = f"node{_cmd_ver(['node', '-v'])}-npm{_cmd_ver(['npm', '-v'])}"
    elif kind == "librechat-npm":
        lock_data, _, ws_links = _librechat_layout(repo)
        ws_roots = sorted({*ws_links.values(), *(k for k, v in (lock_data.get("packages") or {}).items() if k and "node_modules/" not in k and isinstance(v, dict))})
        lock_h, epoch = _hash_files(repo, ("apps/librechat/package.json", "apps/librechat/package-lock.json", *(f"apps/librechat/{d}/package.json" for d in ws_roots))), locked
        tool_ver = f"node{_cmd_ver(['node', '-v'])}-npm{_cmd_ver(['npm', '-v'])}"
    elif kind in ("playwright-py", *PW_NODE_DIRS):
        rel = "requirements-dev.txt" if kind == "playwright-py" else f"{PW_NODE_DIRS[kind]}/package-lock.json"
        pw_ver, c_rev, hs_rev = _pw_revs(kind, repo)
        lock_h, epoch = _hash_files(repo, (rel,)), locked
        tool_ver = f"pw{pw_ver}-c{c_rev}-hs{hs_rev}"
    else:
        raise ValueError(f"unknown kind: {kind}")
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


def _find_exe(base: Path, names: tuple[str, ...]) -> Path | None:
    return next((p for p in base.rglob("*") if p.name in names and p.is_file() and os.access(p, os.X_OK)), None) if base.is_dir() else None


def _probe_librechat(root: Path, repo: Path) -> str | None:
    lock_data, ws_dirs, ws_links = _librechat_layout(repo)
    nm_dirs = [root / "node_modules", *(root / d / "node_modules" for d in ws_dirs)]
    for d in nm_dirs:
        if not d.is_dir() or not any(d.iterdir()):
            return f"missing or empty: {d}"
        if err := _check_clean(d):
            return err
    nm_lock_p = root / "node_modules/.package-lock.json"
    if not nm_lock_p.is_file():
        return "missing node_modules/.package-lock.json"
    try:
        nm_lock = json.loads(nm_lock_p.read_text("utf-8"))
    except ValueError as exc:
        return f"invalid .package-lock.json: {exc}"
    if not isinstance(nm_lock, dict):
        return "invalid .package-lock.json: root must be object"
    lock_pkgs, nm_pkgs = lock_data.get("packages") or {}, nm_lock.get("packages")
    if nm_lock.get("lockfileVersion") != lock_data.get("lockfileVersion") or not isinstance(nm_pkgs, dict) or not nm_pkgs:
        return "node_modules lockfileVersion mismatch or empty"
    for k, v in lock_pkgs.items():
        if "node_modules/" not in k or not isinstance(v, dict) or v.get("optional") or v.get("devOptional") or v.get("link") or not v.get("version"):
            continue
        got = nm_pkgs.get(k)
        if not isinstance(got, dict) or got.get("version") != v["version"]:
            return f"missing or mismatched package: {k}"
    for k, v in nm_pkgs.items():
        if not isinstance(v, dict):
            return f"invalid package entry: {k}"
        lv = lock_pkgs.get(k)
        if isinstance(lv, dict) and lv.get("version") and v.get("version") != lv["version"]:
            return f"installed version mismatch: {k}"
    for rel_link, target_rel in ws_links.items():
        lp, tp = root / rel_link, root / target_rel
        if not lp.exists() or os.path.realpath(lp) != os.path.realpath(tp):
            return f"broken workspace link: {rel_link}"
    for tool in ("jest", "vite", "playwright"):
        if _exec_probe([str(root / "node_modules/.bin" / tool), "--version"])[0] != 0:
            return f"{tool} probe failed"
    return None


def _probe_kind(kind: str, root: Path, repo: Path) -> str | None:
    if kind == "librechat-npm":
        return _probe_librechat(root, repo)
    if not root.is_dir() or not any(root.iterdir()):
        return "cache dir missing or empty"
    if err := _check_clean(root):
        return err
    if kind == "python":
        return _probe(root)
    if kind == "pi":
        _, name, ver = _pi_pkg(repo)
        pj = root / "node_modules" / name / "package.json"
        if not pj.is_file():
            return f"missing package.json: {pj}"
        try:
            got = json.loads(pj.read_text("utf-8")).get("version")
        except ValueError as exc:
            return f"invalid pi package.json: {exc}"
        if got != ver:
            return f"pi version mismatch: {got} != {ver}"
        return None if _exec_probe([str(root / "node_modules/.bin/pi"), "--version"])[0] == 0 else "pi --version failed"
    _, c_rev, hs_rev = _pw_revs(kind, repo)
    for d, names in ((root / f"chromium-{c_rev}", ("chrome",)), (root / f"chromium_headless_shell-{hs_rev}", ("headless_shell", "chrome-headless-shell"))):
        exe = _find_exe(d, names)
        if not exe or _exec_probe([str(exe), "--version"])[0] != 0:
            return f"playwright binary missing or broken in {d}"
    return None


def _clean_target(kind: str, root: Path, repo: Path) -> None:
    if kind == "librechat-npm":
        _, ws_dirs, _ = _librechat_layout(repo)
        for d in [root / "node_modules", *(root / sub / "node_modules" for sub in ws_dirs)]:
            if d.is_symlink() or d.is_file():
                d.unlink()
            elif d.exists():
                shutil.rmtree(d)
    elif root.exists():
        shutil.rmtree(root)


def _verify(kind: str, root: Path, repo: Path, clean_on_fail: bool) -> int:
    spec = _spec(kind, repo)
    err = _probe_kind(kind, root, repo)
    if err:
        print(f"cache-verify FAIL [{kind}]: {err}", file=sys.stderr)
        if clean_on_fail:
            _clean_target(kind, root, repo)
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


def _install(kind: str, root: Path, repo: Path) -> None:
    if kind == "python":
        _install_python(root, repo)
    elif kind == "pi":
        pkg, _, _ = _pi_pkg(repo)
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["npm", "i", "--prefix", str(root), "--no-audit", "--no-fund", pkg], check=True)
    elif kind == "librechat-npm":
        subprocess.run(["npm", "ci", "--legacy-peer-deps"], cwd=root, check=True)
    elif kind == "playwright-py":
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run([_venv_py(), "-m", "playwright", "install", "chromium"], env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(root)}, check=True)
    else:
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["npx", "playwright", "install", "chromium"], cwd=repo / PW_NODE_DIRS[kind], env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(root)}, check=True)


def _ensure(kind: str, root: Path, repo: Path, gh_output: str | None) -> int:
    installed = _verify(kind, root, repo, clean_on_fail=True) != 0
    if installed:
        _install(kind, root, repo)
        if _verify(kind, root, repo, clean_on_fail=False) != 0:
            return 1
    if kind == "python":
        for env_k, val in (("GITHUB_PATH", str(root / "bin")), ("GITHUB_ENV", f"VIRTUAL_ENV={root}")):
            _append(os.environ.get(env_k), val)
    elif kind == "pi":
        _append(os.environ.get("GITHUB_ENV"), f"PICO_TRUE_PI_BIN={root / 'node_modules/.bin/pi'}")
    elif kind in ("playwright-py", *PW_NODE_DIRS):
        _append(os.environ.get("GITHUB_ENV"), f"PLAYWRIGHT_BROWSERS_PATH={root}")
    _append(gh_output, f"installed={'true' if installed else 'false'}")
    return 0


def _load_parallel_spec(spec_arg: str, repo: Path) -> list[dict]:
    raw = sys.stdin.read() if spec_arg == "-" else Path(spec_arg).read_text("utf-8")
    data = json.loads(raw)
    if not isinstance(data, list) or not data:
        raise ValueError("parallel spec must be a non-empty JSON list")
    lanes, seen_cwds, seen_names = [], {}, set()
    for lane in data:
        if not isinstance(lane, dict) or not isinstance(lane.get("name"), str) or not lane["name"].strip():
            raise ValueError("lane requires non-empty string name")
        if lane["name"] in seen_names:
            raise ValueError(f"duplicate lane name: {lane['name']!r}")
        seen_names.add(lane["name"])
        steps_raw = lane.get("steps")
        if not isinstance(steps_raw, list) or not steps_raw:
            raise ValueError(f"lane {lane['name']!r} requires non-empty steps")
        lane_env = lane.get("env") or {}
        if not isinstance(lane_env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in lane_env.items()):
            raise ValueError(f"lane {lane['name']!r} env must be string map")
        lane_cwds, steps = set(), []
        for step in steps_raw:
            if not isinstance(step, dict) or not isinstance(step.get("name"), str) or not step["name"].strip():
                raise ValueError(f"step in {lane['name']!r} requires non-empty string name")
            cmd = step.get("cmd")
            if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
                raise ValueError(f"step {step['name']!r} requires non-empty string cmd list")
            step_env = step.get("env") or {}
            if not isinstance(step_env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in step_env.items()):
                raise ValueError(f"step {step['name']!r} env must be string map")
            cwd = (repo / str(step.get("cwd", lane.get("cwd", ".")))).resolve()
            if not cwd.is_dir():
                raise FileNotFoundError(f"missing cwd for {lane['name']}/{step['name']}: {cwd}")
            if cwd in seen_cwds:
                raise ValueError(f"cwd conflict between lanes {seen_cwds[cwd]!r} and {lane['name']!r}: {cwd}")
            lane_cwds.add(cwd)
            steps.append({"name": step["name"], "cmd": cmd, "cwd": cwd, "env": {**lane_env, **step_env}})
        for cwd in lane_cwds:
            seen_cwds[cwd] = lane["name"]
        lanes.append({"name": lane["name"], "steps": steps})
    return lanes


def _run_parallel(spec_arg: str, repo: Path) -> int:
    lanes = _load_parallel_spec(spec_arg, repo)
    results: list[list[dict]] = [[] for _ in lanes]
    t_all = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pico-ci-par-") as tmp:
        tmp_dir = Path(tmp)

        def _worker(idx: int, lane: dict) -> None:
            for si, step in enumerate(lane["steps"]):
                log_p = tmp_dir / f"lane-{idx}-step-{si}.log"
                t0 = time.monotonic()
                env = {**os.environ, **step["env"]}
                try:
                    with log_p.open("wb") as fh:
                        proc = subprocess.run(step["cmd"], cwd=step["cwd"], env=env, stdout=fh, stderr=subprocess.STDOUT, check=False)
                    rc = proc.returncode if proc.returncode >= 0 else 128 + (-proc.returncode)
                except OSError as exc:
                    log_p.write_text(f"exec error: {exc}\n", encoding="utf-8")
                    rc = 127
                results[idx].append({"name": step["name"], "cwd": step["cwd"], "rc": rc, "elapsed": time.monotonic() - t0, "log": log_p})
                if rc != 0:
                    break

        threads = [threading.Thread(target=_worker, args=(i, lane)) for i, lane in enumerate(lanes)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        first_fail, parts = 0, []
        for lane, res_list in zip(lanes, results):
            for r in res_list:
                print(f"=== [{lane['name']}] {r['name']} rc={r['rc']} wall={r['elapsed']:.2f}s cwd={r['cwd']} ===", flush=True)
                sys.stdout.write(r["log"].read_text("utf-8", errors="replace"))
                sys.stdout.flush()
                parts.append(f"{lane['name']}/{r['name']}=rc:{r['rc']}:{r['elapsed']:.2f}s")
                if r["rc"] != 0 and first_fail == 0:
                    first_fail = r["rc"]
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak_mb = rss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    print(f"parallel-summary wall={time.monotonic() - t_all:.2f}s cpus={os.cpu_count()} peak_rss_mb={peak_mb:.1f} {' '.join(parts)}", flush=True)
    return first_fail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("env-key", "verify", "ensure", "run-parallel"))
    for f, k in (("--kind", {}), ("--repo", {"default": "."}), ("--root", {}), ("--spec", {}), ("--github-output", {}), ("--clean-on-fail", {"action": "store_true"})):
        ap.add_argument(f, **k)
    ns = ap.parse_args()
    try:
        repo = Path(ns.repo).expanduser().resolve()
        if ns.cmd == "run-parallel":
            if not ns.spec:
                raise ValueError("--spec is required for run-parallel")
            return _run_parallel(ns.spec, repo)
        if not ns.kind:
            raise ValueError("--kind is required")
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
