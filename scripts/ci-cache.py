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
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

TAINT_NAMES = frozenset({".env", "storageState.json", "junit.xml"})
TAINT_PREFIXES = ("id_rsa", "id_ed25519")
TAINT_SUFFIXES = (".p12", ".sqlite", ".db")
# Top level only: real venvs ship site-packages/**/__pycache__ and certifi/cacert.pem.
TOP_ONLY_SUFFIXES = (".pem", ".key")
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")
REQ_OPS = ("==", "!=", ">=", "<=", ">", "<")
# Runs inside the cached venv (stdlib only): argv[1] = {"name": [[op, version], ...]}.
REQ_CHECK_PY = r"""
import importlib.metadata as md, json, operator as o, re, sys
OPS = {"==": o.eq, "!=": o.ne, ">=": o.ge, "<=": o.le, ">": o.gt, "<": o.lt}
def key(v):
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)[-_.]?(.*)", v.strip().lower())
    if not m:
        raise SystemExit(f"unparsable version: {v}")
    rel = [int(x) for x in m.group(1).split(".")]
    while rel and rel[-1] == 0:
        rel.pop()
    return rel, 0 if re.match(r"(dev|a|b|c|rc|alpha|beta|pre|preview)\d*", m.group(2)) else 1, m.group(2)
norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
have = {norm(d.metadata["Name"]): d.version for d in md.distributions() if d.metadata["Name"]}
bad = [f"{n} not installed" for n in json.loads(sys.argv[1]) if n not in have]
bad += [f"{n} {have[n]} !{op}{want}" for n, specs in json.loads(sys.argv[1]).items() if n in have
        for op, want in specs if not OPS[op](key(have[n]), key(want))]
print("; ".join(bad))
sys.exit(1 if bad else 0)
"""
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
    return {"kind": kind, "os_id": os_id, "arch": arch, "tool_ver": tool_ver, "lock_sha256": lock_h, "epoch": epoch, "key": key, "fallback_prefix": key.removesuffix(epoch)}


def _req_specs(path: Path) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for raw in path.read_text("utf-8").splitlines():
        ln = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if ln.startswith("-r"):
            for name, specs in _req_specs(path.parent / ln[2:].strip()).items():
                out.setdefault(name, []).extend(specs)
            continue
        if not ln:
            continue
        m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)", ln)
        if not m:
            raise ValueError(f"unsupported requirement line in {path.name}: {raw}")
        specs = []
        for part in filter(None, (x.strip() for x in m.group(2).split(","))):
            op = next((o for o in REQ_OPS if part.startswith(o)), None)
            if not op or not part[len(op):].strip():
                raise ValueError(f"unsupported version spec in {path.name}: {raw}")
            specs.append((op, part[len(op):].strip()))
        out.setdefault(re.sub(r"[-_.]+", "-", m.group(1)).lower(), []).extend(specs)
    return out


def _tainted(name: str, top: bool) -> bool:
    if name in TAINT_NAMES or name.startswith(TAINT_PREFIXES) or name.endswith(TAINT_SUFFIXES):
        return True
    if name.startswith(".env."):
        return top or not name.endswith(ENV_TEMPLATE_SUFFIXES)
    return top and (name == "__pycache__" or name.endswith(TOP_ONLY_SUFFIXES))


def _raise(exc: OSError) -> None:
    raise exc


def _check_clean(root: Path) -> str | None:
    if not root.is_dir():
        return "cache dir missing"
    try:
        for cur, dirs, files in os.walk(root, onerror=_raise, followlinks=False):
            bad = next((n for n in (*dirs, *files) if _tainted(n, cur == str(root))), None)
            if bad:
                return f"disallowed cache entry: {Path(cur) / bad}"
    except OSError as exc:
        return f"unreadable cache entry: {exc}"
    return None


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
    if _exec_probe([str(py), "-m", "pip", "check"])[0] != 0:
        return "pip check failed"
    reqs = _req_specs(repo / "requirements-dev.txt")
    rc, out = _exec_probe([str(py), "-c", REQ_CHECK_PY, json.dumps(reqs)])
    if rc != 0:
        return f"requirements not satisfied: {out.strip()}"
    for tool in ("ruff", "pytest"):
        rc, out = _exec_probe([str(root / "bin" / tool), "--version"])
        if rc != 0:
            return f"{tool} probe failed: {out.strip()}"
        for op, want in reqs.get(tool, []):
            if op == "==" and not re.search(rf"(?<![\w.]){re.escape(want)}(?![\w.])", out):
                return f"{tool} --version is not pinned {want}: {out.strip()}"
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
        if not ((root / k).is_dir() and (root / k / "package.json").is_file()):
            return f"package missing on disk: {k}"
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
        return _probe(root, repo)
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


def _rmtree(root: Path) -> None:
    retried: set[str] = set()

    def _retry(_func, path, exc: OSError) -> None:
        if str(path) in retried:
            raise exc
        retried.add(str(path))
        for d in (os.path.dirname(path), path):
            if (is_dir := os.path.isdir(d) and not os.path.islink(d)) and (mode := os.stat(d).st_mode) & 0o700 != 0o700:
                os.chmod(d, mode | 0o700)
        shutil.rmtree(path, onexc=_retry) if is_dir else os.unlink(path)

    shutil.rmtree(root, onexc=_retry)


def _clean_target(kind: str, root: Path, repo: Path) -> None:
    if kind == "librechat-npm":
        _, ws_dirs, _ = _librechat_layout(repo)
        for d in [root / "node_modules", *(root / sub / "node_modules" for sub in ws_dirs)]:
            if d.is_symlink() or d.is_file():
                d.unlink()
            elif d.exists():
                _rmtree(d)
    elif root.exists():
        _rmtree(root)


def _verify(kind: str, root: Path, repo: Path, clean_on_fail: bool) -> int:
    spec = _spec(kind, repo)
    try:
        err = _probe_kind(kind, root, repo)
    except OSError as exc:  # _spec already read the repo lockfiles, so the cache itself is damaged.
        err = f"unreadable cache entry: {exc}"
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


def _check_str_map(val: object, label: str) -> dict[str, str]:
    if not isinstance(val, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in val.items()):
        raise ValueError(f"{label} env must be string map")
    return val


def _load_parallel_spec(spec_arg: str, repo: Path) -> list[dict]:
    data = json.loads(sys.stdin.read() if spec_arg == "-" else Path(spec_arg).read_text("utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("parallel spec must be a non-empty JSON list")
    lanes, seen_cwds, seen_names = [], {}, set()
    for lane in data:
        lname = lane.get("name") if isinstance(lane, dict) else None
        if not isinstance(lname, str) or not lname.strip() or lname in seen_names or not isinstance(lane.get("steps"), list) or not lane["steps"]:
            raise ValueError(f"invalid or duplicate lane: {lname!r}")
        seen_names.add(lname)
        lane_env, lane_cwds, steps = _check_str_map(lane.get("env") or {}, f"lane {lname!r}"), set(), []
        for step in lane["steps"]:
            sname = step.get("name") if isinstance(step, dict) else None
            cmd = (shlex.split(step["cmd"]) if isinstance(step.get("cmd"), str) else step.get("cmd")) if isinstance(step, dict) else None
            if not isinstance(sname, str) or not sname.strip() or not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
                raise ValueError(f"invalid step in {lname!r}: {sname!r}")
            cwd = (repo / str(step.get("cwd", lane.get("cwd", ".")))).resolve()
            if not cwd.is_dir():
                raise FileNotFoundError(f"missing cwd for {lname}/{sname}: {cwd}")
            # Only identical cwds conflict across lanes; layered dirs are allowed on purpose
            # (Playwright in apps/librechat vs Jest in apps/librechat/client and /api).
            if cwd in seen_cwds:
                raise ValueError(f"cwd conflict between lanes {seen_cwds[cwd]!r} and {lname!r}: {cwd}")
            lane_cwds.add(cwd)
            steps.append({"name": sname, "cmd": cmd, "cwd": cwd, "env": {**lane_env, **_check_str_map(step.get("env") or {}, f"step {sname!r}")}})
        seen_cwds.update(dict.fromkeys(lane_cwds, lname))
        lanes.append({"name": lname, "steps": steps})
    return lanes


def _tree_rss_mb(root_pid: int) -> float:
    proc = Path("/proc")
    if not proc.is_dir():
        return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    children, rss_kb = {}, {}
    for ent in proc.iterdir():
        if not ent.name.isdigit():
            continue
        try:
            txt = (ent / "status").read_text("utf-8", errors="ignore")
        except OSError:  # swallow-ok: transient /proc entry vanished
            continue
        pid = int(ent.name)
        for ln in txt.splitlines():
            if ln.startswith("PPid:"):
                children.setdefault(int(ln.split()[1]), []).append(pid)
            elif ln.startswith("VmRSS:"):
                rss_kb[pid] = int(ln.split()[1])
    total, stack, seen = 0, list(children.get(root_pid, ())), set()
    while stack:
        if (pid := stack.pop()) not in seen:
            seen.add(pid)
            total += rss_kb.get(pid, 0)
            stack.extend(children.get(pid, ()))
    return total / 1024.0


def _pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except OSError as exc:
        return not isinstance(exc, ProcessLookupError)


def _run_parallel(spec_arg: str, repo: Path) -> int:
    lanes = _load_parallel_spec(spec_arg, repo)
    results: list[list[dict]] = [[] for _ in lanes]
    started, active = {}, {}
    lock, interrupted, t_all = threading.Lock(), [0], time.monotonic()

    def _terminate_active() -> None:
        with lock:
            entries = list(active.items())
        for sig in (signal.SIGTERM, signal.SIGKILL):
            live = [(pg, pr) for pg, pr in entries if pr.poll() is None or _pg_alive(pg)]
            for pg, _pr in live:
                try:
                    os.killpg(pg, sig)
                except OSError:  # swallow-ok: process group already exited
                    pass
            end = time.monotonic() + (0.5 if live else 0.0)
            while time.monotonic() < end and any(pr.poll() is None or _pg_alive(pg) for pg, pr in live):
                time.sleep(0.02)

    with tempfile.TemporaryDirectory(prefix="pico-ci-par-") as tmp:
        def _worker(idx: int, lane: dict) -> None:
            cur_name, cur_cwd, t0 = lane["name"], repo, time.monotonic()
            try:
                for si, step in enumerate(lane["steps"]):
                    if interrupted[0]:
                        break
                    cur_name, cur_cwd, t0 = step["name"], step["cwd"], time.monotonic()
                    log_p, log_ref, rc, err, proc = Path(tmp) / f"lane-{idx}-step-{si}.log", None, 1, "", None
                    try:
                        with log_p.open("wb") as fh:
                            log_ref = log_p
                            with lock:
                                if interrupted[0]:
                                    break
                                proc = subprocess.Popen(step["cmd"], cwd=cur_cwd, env={**os.environ, **step["env"]}, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
                                active[proc.pid], started[(idx, si)] = proc, {"name": cur_name, "cwd": cur_cwd, "t0": t0, "log": log_p}
                            raw_rc = proc.wait()
                        rc = raw_rc if raw_rc >= 0 else 128 + (-raw_rc)
                    except OSError as exc:
                        rc, err = 127, f"exec error: {exc}\n"
                    finally:
                        if proc is not None:
                            with lock:
                                if not interrupted[0]:
                                    active.pop(proc.pid, None)
                    with lock:
                        results[idx].append({"name": cur_name, "cwd": cur_cwd, "rc": rc, "elapsed": time.monotonic() - t0, "log": log_ref, "err": err})
                        started.pop((idx, si), None)
                    if rc != 0:
                        break
            except Exception as exc:  # noqa: BLE001
                with lock:
                    results[idx].append({"name": cur_name, "cwd": cur_cwd, "rc": 1, "elapsed": time.monotonic() - t0, "log": None, "err": f"worker error: {type(exc).__name__}: {exc}\n"})

        prev_sigs = {}
        if threading.current_thread() is threading.main_thread():
            def _on_sig(signum, _frame):
                interrupted[0] = interrupted[0] or (128 + signum)
            prev_sigs = {s: signal.signal(s, _on_sig) for s in (signal.SIGINT, signal.SIGTERM)}
        peak_mb, threads = 0.0, [threading.Thread(target=_worker, args=(i, lane)) for i, lane in enumerate(lanes)]
        try:
            for t in threads:
                t.start()
            while any(t.is_alive() for t in threads) and not interrupted[0]:
                peak_mb = max(peak_mb, _tree_rss_mb(os.getpid()))
                time.sleep(0.1)
        except KeyboardInterrupt:
            interrupted[0] = interrupted[0] or 130
        finally:
            try:
                if interrupted[0]:
                    _terminate_active()
                for t in threads:
                    t.join(timeout=5.0)
                first_fail, parts = interrupted[0], []
                with lock:
                    snap_res = [list(r) for r in results]
                    for (li, _si), st in sorted(started.items()):
                        snap_res[li].append({"name": st["name"], "cwd": st["cwd"], "rc": interrupted[0] or 1, "elapsed": time.monotonic() - st["t0"], "log": st["log"], "err": "(interrupted)\n"})
                for lane, res_list in zip(lanes, snap_res):
                    lane_failed = False
                    for r in res_list:
                        print(f"=== [{lane['name']}] {r['name']} rc={r['rc']} wall={r['elapsed']:.2f}s cwd={r['cwd']} ===", flush=True)
                        if r["log"] is not None:
                            try:
                                sys.stdout.write(r["log"].read_text("utf-8", errors="replace"))
                            except OSError as exc:
                                sys.stdout.write(f"log read error: {exc}\n")
                                r["rc"] = r["rc"] or 1
                        if r["err"]:
                            sys.stdout.write(r["err"])
                        sys.stdout.flush()
                        parts.append(f"{lane['name']}/{r['name']}=rc:{r['rc']}:{r['elapsed']:.2f}s")
                        if r["rc"] != 0:
                            lane_failed, first_fail = True, first_fail or r["rc"]
                    if not lane_failed and len(res_list) != len(lane["steps"]):
                        print(f"=== [{lane['name']}] incomplete: ran {len(res_list)}/{len(lane['steps'])} steps ===", flush=True)
                        parts.append(f"{lane['name']}=incomplete:{len(res_list)}/{len(lane['steps'])}")
                        first_fail = first_fail or 1
                ru_mb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
                print(f"parallel-summary wall={time.monotonic() - t_all:.2f}s cpus={os.cpu_count()} peak_rss_mb={max(peak_mb, ru_mb):.1f} {' '.join(parts)}", flush=True)
            finally:
                for s, h in prev_sigs.items():
                    signal.signal(s, h)
    return first_fail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("env-key", "verify", "ensure", "run-parallel"))
    for f, k in (("--kind", {}), ("--repo", {"default": "."}), ("--root", {}), ("--spec", {}), ("--github-output", {}), ("--ref", {}), ("--clean-on-fail", {"action": "store_true"})):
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
            # main only reuses today's cache so its daily run refreshes it; others may fall back to older days.
            restore = [f"{spec['key']}-", *([] if ns.ref == "refs/heads/main" else [spec["fallback_prefix"]])]
            _append(ns.github_output, "\n".join(["restore_keys<<EOF", *restore, "EOF"]))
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
