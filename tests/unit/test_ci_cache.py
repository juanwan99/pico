"""Tests for scripts/ci-cache.py and CI verified caches (pico#1859 steps 1-2)."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci-cache.py"


def _load_mod(path: Path = SCRIPT):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(*args: str, repo: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--repo", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )


def _fake_repo(base: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "requirements.txt").write_text("# api\n\nfastapi[all]>=0.115,<1 ; python_version > '3' # x\n", encoding="utf-8")
    (base / "requirements-dev.txt").write_text("-r requirements.txt\nruff==0.16.1 # lint\n", encoding="utf-8")
    pi_cfg = base / "services/orchestrator/pico_orchestrator/true_pi/config.py"
    pi_cfg.parent.mkdir(parents=True, exist_ok=True)
    pi_cfg.write_text('PINNED_PI_PACKAGE = "@earendil-works/pi-coding-agent@0.84.4"\n', encoding="utf-8")
    lc = base / "apps/librechat"
    for rel in ("api", "client", "packages/api"):
        (lc / rel).mkdir(parents=True, exist_ok=True)
        (lc / rel / "package.json").write_text('{"name":"ws","version":"1.0.0"}\n', encoding="utf-8")
    (lc / "package.json").write_text('{"name":"LibreChat","version":"0.8.7"}\n', encoding="utf-8")
    lock = {
        "name": "LibreChat", "lockfileVersion": 3, "packages": {
            "": {"name": "LibreChat"},
            "api": {"name": "@librechat/backend"},
            "client": {"name": "@librechat/frontend"},
            "packages/api": {"name": "@librechat/api"},
            "node_modules/jest": {"version": "30.2.0"},
            "node_modules/vite": {"version": "8.1.6"},
            "node_modules/playwright-core": {"version": "1.56.1"},
            "node_modules/opt-only": {"version": "1.0.0", "optional": True},
            "node_modules/@librechat/api": {"resolved": "packages/api", "link": True},
            "api/node_modules/dep-a": {"version": "1.0.0"},
            "client/node_modules/dep-b": {"version": "2.0.0"},
        },
    }
    (lc / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    ext = base / "apps/browser-extension"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "package-lock.json").write_text('{"name":"ext","lockfileVersion":3,"packages":{"node_modules/playwright-core":{"version":"1.66.0"}}}\n', encoding="utf-8")
    for sub, ver, rev in ((lc, "1.56.1", "1194"), (ext, "1.66.0", "1259")):
        pw = sub / "node_modules/playwright-core"
        pw.mkdir(parents=True, exist_ok=True)
        (pw / "package.json").write_text(json.dumps({"name": "playwright-core", "version": ver}), encoding="utf-8")
        (pw / "browsers.json").write_text(json.dumps({"browsers": [{"name": "chromium", "revision": rev}, {"name": "chromium-headless-shell", "revision": rev}]}), encoding="utf-8")
    return base


def _mk_bin(path: Path, body: str = "echo ok") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _fake_pi(root: Path, ver: str = "0.84.4", rc: int = 0) -> None:
    pkg = root / "node_modules/@earendil-works/pi-coding-agent"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "package.json").write_text(json.dumps({"name": "@earendil-works/pi-coding-agent", "version": ver}), encoding="utf-8")
    _mk_bin(root / "node_modules/.bin/pi", f"echo {ver}; exit {rc}")


def _fake_librechat_nm(lc: Path, *, jest_ver: str = "30.2.0", jest_rc: int = 0, vite_rc: int = 0) -> None:
    nm = lc / "node_modules"
    nm.mkdir(parents=True, exist_ok=True)
    (nm / ".package-lock.json").write_text(json.dumps({
        "lockfileVersion": 3, "packages": {
            "node_modules/jest": {"version": jest_ver}, "node_modules/vite": {"version": "8.1.6"},
            "node_modules/playwright-core": {"version": "1.56.1"},
            "api/node_modules/dep-a": {"version": "1.0.0"}, "client/node_modules/dep-b": {"version": "2.0.0"},
        },
    }), encoding="utf-8")
    link = nm / "@librechat/api"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("../../packages/api")
    for sub in ("api", "client"):
        (lc / sub / "node_modules/x").mkdir(parents=True, exist_ok=True)
    for k in ("node_modules/jest", "node_modules/vite", "api/node_modules/dep-a", "client/node_modules/dep-b"):
        (lc / k).mkdir(parents=True, exist_ok=True)
        (lc / k / "package.json").write_text("{}", encoding="utf-8")
    _mk_bin(nm / ".bin/jest", f"echo {jest_ver}; exit {jest_rc}")
    _mk_bin(nm / ".bin/vite", f"echo 8.1.6; exit {vite_rc}")
    _mk_bin(nm / ".bin/playwright", "echo 1.56.1")
    pw = nm / "playwright-core"
    pw.mkdir(parents=True, exist_ok=True)
    (pw / "package.json").write_text('{"name":"playwright-core","version":"1.56.1"}', encoding="utf-8")
    (pw / "browsers.json").write_text('{"browsers":[{"name":"chromium","revision":"1194"},{"name":"chromium-headless-shell","revision":"1194"}]}', encoding="utf-8")


def _fake_pw(root: Path, rev: str, *, shell_name: str = "headless_shell", rc: int = 0) -> None:
    _mk_bin(root / f"chromium-{rev}/chrome-linux/chrome", f"echo Chromium; exit {rc}")
    _mk_bin(root / f"chromium_headless_shell-{rev}/chrome-linux/{shell_name}", f"echo Shell; exit {rc}")


def _fake_venv(root: Path, *, pip_check_rc: int = 0, ruff_out: str = "ruff 0.16.1",
               dists: tuple[tuple[str, str], ...] = (("fastapi", "0.115.0"), ("ruff", "0.16.1"))) -> Path:
    (root / "bin").mkdir(parents=True, exist_ok=True)
    exe = os.path.realpath(sys.executable)
    for n in ("python", "python3"):
        (root / "bin" / n).symlink_to(exe)
    sp = root / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    (root / "pyvenv.cfg").write_text(f"home = {Path(exe).parent}\ninclude-system-site-packages = false\n", encoding="utf-8")
    (sp / "pip").mkdir(exist_ok=True)
    (sp / "pip" / "__init__.py").write_text("", encoding="utf-8")
    (sp / "pip" / "__main__.py").write_text(f"import sys\nsys.exit({pip_check_rc})\n", encoding="utf-8")
    for name, ver in dists:
        (sp / f"{name}-{ver}.dist-info").mkdir()
        (sp / f"{name}-{ver}.dist-info/METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n", encoding="utf-8")
    for name, out in (("ruff", ruff_out), ("pytest", "pytest 8.4.2")):
        p = root / "bin" / name
        p.write_text(f"#!/usr/bin/env bash\necho '{out}'\n", encoding="utf-8")
        p.chmod(0o755)
    return sp


def test_env_key_tracks_lockfiles_epoch_and_rejects_missing(tmp_path: Path) -> None:
    repo, gh_out = _fake_repo(tmp_path / "repo"), tmp_path / "gh.out"
    e1 = {**os.environ, "PICO_CI_CACHE_EPOCH": "2026-12-20"}
    p = _run("env-key", "--kind", "python", "--github-output", str(gh_out), repo=repo, env=e1)
    spec = json.loads(p.stdout)
    assert p.returncode == 0 and spec["epoch"] == "2026-12-20" and "2026-12-20" in spec["key"]
    assert f"key={spec['key']}\n" in gh_out.read_text("utf-8")
    # Daily epoch rotation invalidates unpinned requirements ranges.
    e2 = {**os.environ, "PICO_CI_CACHE_EPOCH": "2026-12-21"}
    assert json.loads(_run("env-key", "--kind", "python", repo=repo, env=e2).stdout)["key"] != spec["key"]
    # Requirements content change invalidates key even on same day.
    (repo / "requirements.txt").write_text("fastapi>=0.116,<1\n", encoding="utf-8")
    assert json.loads(_run("env-key", "--kind", "python", repo=repo, env=e1).stdout)["key"] != spec["key"]
    assert _run("env-key", "--kind", "python", repo=tmp_path / "empty").returncode != 0


def test_restore_keys_pr_reuses_older_main_cache_until_lock_changes(tmp_path: Path) -> None:
    repo, out = _fake_repo(tmp_path / "repo"), tmp_path / "gh.out"

    def keys(ref: str, day: str = "2026-12-21") -> tuple[dict[str, str], list[str]]:
        out.write_text("", encoding="utf-8")
        p = _run("env-key", "--kind", "python", "--ref", ref, "--github-output", str(out), repo=repo, env={**os.environ, "PICO_CI_CACHE_EPOCH": day})
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout), re.search(r"^restore_keys<<EOF\n(.*?)\nEOF$", out.read_text("utf-8"), re.DOTALL | re.MULTILINE).group(1).split("\n")

    (main, main_keys), (_, pr_keys) = keys("refs/heads/main"), keys("refs/pull/1932/merge")
    assert main_keys == [f"{main['key']}-"]  # main misses daily, so the scheduled run refreshes the shared cache.
    assert pr_keys == [*main_keys, main["fallback_prefix"]] and f"{main['fallback_prefix']}2026-12-21" == main["key"]
    # Before main's daily run, a PR still matches yesterday's main cache; main itself does not.
    saved_yesterday = f"{keys('refs/heads/main', '2026-12-20')[0]['key']}-1-1"
    assert saved_yesterday.startswith(pr_keys[1]) and not saved_yesterday.startswith(main_keys[0])
    # Any lockfile change misses every older cache.
    (repo / "requirements.txt").write_text("fastapi>=0.116,<1\n", encoding="utf-8")
    assert not any(saved_yesterday.startswith(k) for k in keys("refs/pull/1932/merge")[1])


def test_unreadable_cache_dir_is_wiped_and_reinstalled(tmp_path: Path, monkeypatch) -> None:
    mod, repo = _load_mod(), _fake_repo(tmp_path / "repo")
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "env"))
    monkeypatch.setattr(mod, "_install", lambda _k, root, _r: _fake_pi(root))
    for label, rel in (("nested", "node_modules/bad"), ("root", ".")):
        pi, out = tmp_path / label, tmp_path / f"{label}.out"
        _fake_pi(pi)
        (pi / "node_modules/bad/deep").mkdir(parents=True)
        (pi / "node_modules/bad/deep/f").write_text("x", encoding="utf-8")
        try:
            for d in (pi / "node_modules/bad/deep", pi / rel):
                d.chmod(0o000)
            p = _run("verify", "--kind", "pi", "--root", str(pi), repo=repo)
            assert p.returncode == 1 and "cache-verify FAIL [pi]: unreadable cache entry: " in p.stderr, p.stderr
            assert mod._ensure("pi", pi, repo, str(out)) == 0 and out.read_text("utf-8") == "installed=true\n"
            assert not (pi / "node_modules/bad").exists()
        finally:  # Let pytest remove tmp_path even when an assertion failed.
            subprocess.run(["chmod", "-R", "u+rwX", str(pi)], check=True)


def test_verify_and_ensure_without_meta_or_hardcoded_imports(tmp_path: Path, monkeypatch) -> None:
    mod, repo, venv = _load_mod(), _fake_repo(tmp_path / "repo"), tmp_path / "venv"
    assert not hasattr(mod, "PY_IMPORTS") and not hasattr(mod, "META_NAME")
    assert mod._verify("python", venv, repo, False) != 0
    venv.mkdir()
    assert mod._verify("python", venv, repo, False) != 0
    # Valid venv passes without any metadata file or hardcoded import list.
    _fake_venv(venv)
    assert mod._verify("python", venv, repo, False) == 0
    gh_out, gh_path, gh_env = tmp_path / "out", tmp_path / "path", tmp_path / "env"
    env = {**os.environ, "GITHUB_PATH": str(gh_path), "GITHUB_ENV": str(gh_env)}
    assert _run("ensure", "--kind", "python", "--root", str(venv), "--github-output", str(gh_out), repo=repo, env=env).returncode == 0
    assert "installed=false\n" in gh_out.read_text("utf-8") and str(venv / "bin") in gh_path.read_text("utf-8")
    # Secret/runtime taint fails verification.
    (venv / ".env").write_text("SECRET=1\n", encoding="utf-8")
    assert mod._verify("python", venv, repo, False) != 0
    (venv / ".env").unlink()
    # Broken pip check fails verification.
    bad_pip = tmp_path / "bad-pip"
    _fake_venv(bad_pip, pip_check_rc=1)
    assert mod._verify("python", bad_pip, repo, False) != 0
    # Broken tool binary cleaned on verify --clean-on-fail.
    (venv / "bin/pytest").write_text("#!/nonexistent/python\n", encoding="utf-8")
    assert _run("verify", "--kind", "python", "--root", str(venv), "--clean-on-fail", repo=repo).returncode != 0 and not venv.exists()
    # Corrupt cache dir is wiped and freshly reinstalled by ensure (outputs installed=true).
    corrupt, out2 = tmp_path / "corrupt-venv", tmp_path / "out2"
    (corrupt / "junk").mkdir(parents=True)
    monkeypatch.setattr(mod, "_install_python", lambda root, _repo: _fake_venv(root))
    for k, f in (("GITHUB_PATH", "p2"), ("GITHUB_ENV", "e2")):
        monkeypatch.setenv(k, str(tmp_path / f))
    assert mod._ensure("python", corrupt, repo, str(out2)) == 0 and not (corrupt / "junk").exists()
    assert "installed=true\n" in out2.read_text("utf-8")
    # Offline fallback install failure propagates non-zero.
    broken = tmp_path / "broken-venv"
    (broken / "junk").mkdir(parents=True)
    assert _run("ensure", "--kind", "python", "--root", str(broken), repo=repo, env={**env, "PIP_NO_INDEX": "1"}).returncode != 0


def test_python_probe_requires_declared_deps_tools_and_pins(tmp_path: Path, monkeypatch) -> None:
    mod, repo = _load_mod(), _fake_repo(tmp_path / "repo")
    reqs = mod._req_specs(ROOT / "requirements-dev.txt")
    assert {"fastapi", "ruff", "uvicorn", "pyjwt", "sqlalchemy", "pytest", "pytest-xdist", "playwright", "pypdfium2"} <= set(reqs) and all(reqs.values())
    assert mod._req_specs(repo / "requirements-dev.txt") == {"fastapi": [(">=", "0.115"), ("<", "1")], "ruff": [("==", "0.16.1")]}
    # Real empty venv: pip check passes but nothing declared is installed -> fail, ensure wipes and reinstalls.
    empty, out = tmp_path / "empty-venv", tmp_path / "out"
    subprocess.run([sys.executable, "-m", "venv", str(empty)], check=True)
    assert _run("verify", "--kind", "python", "--root", str(empty), repo=repo).returncode == 1
    monkeypatch.setattr(mod, "_install_python", lambda root, _repo: _fake_venv(root))
    for k in ("GITHUB_PATH", "GITHUB_ENV"):
        monkeypatch.setenv(k, str(tmp_path / k))
    assert mod._ensure("python", empty, repo, str(out)) == 0 and "installed=true\n" in out.read_text("utf-8")
    ok = tmp_path / "ok-normalized"
    _fake_venv(ok, dists=(("FastAPI", "0.120.0"), ("ruff", "0.16.1")))
    assert _run("verify", "--kind", "python", "--root", str(ok), repo=repo).returncode == 0
    for label, kw, drop in (("no-ruff", {}, "bin/ruff"), ("no-pytest", {}, "bin/pytest"),
                            ("no-fastapi", {"dists": (("ruff", "0.16.1"),)}, None),
                            ("fastapi-1.0", {"dists": (("fastapi", "1.0.0"), ("ruff", "0.16.1"))}, None),
                            ("ruff-bin-0.15", {"ruff_out": "ruff 0.15.0"}, None),
                            ("ruff-dist-0.15", {"dists": (("fastapi", "0.115.0"), ("ruff", "0.15.0"))}, None)):
        _fake_venv(tmp_path / label, **kw)
        if drop:
            (tmp_path / label / drop).unlink()
        assert _run("verify", "--kind", "python", "--root", str(tmp_path / label), repo=repo).returncode == 1, label


def test_cache_subtree_taint_without_false_positives(tmp_path: Path) -> None:
    mod, repo = _load_mod(), _fake_repo(tmp_path / "repo")
    venv, lc, pi, pw = tmp_path / "venv", repo / "apps/librechat", tmp_path / "pi", tmp_path / "pw"
    sp = _fake_venv(venv)
    for rel in ("certifi/cacert.pem", "pkg/__pycache__/m.cpython-312.pyc", "pkg/.env.example"):
        (sp / rel).parent.mkdir(parents=True, exist_ok=True)
        (sp / rel).write_text("x", encoding="utf-8")
    _fake_librechat_nm(lc), _fake_pi(pi), _fake_pw(pw, "1194")
    for kind, root, rel in (("python", venv, "lib/.env"), ("python", venv, "lib/x/.env.local"),
                            ("librechat-npm", lc, "api/node_modules/x/.env"), ("pi", pi, "node_modules/.env"),
                            ("pi", pi, "node_modules/a/id_rsa"), ("pi", pi, "node_modules/a/s.sqlite"),
                            ("playwright-librechat", pw, "chromium-1194/storageState.json")):
        assert mod._verify(kind, root, repo, False) == 0, kind
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x", encoding="utf-8")
        assert _run("verify", "--kind", kind, "--root", str(root), repo=repo).returncode == 1, rel
        (root / rel).unlink()


def test_pi_and_playwright_caches(tmp_path: Path, monkeypatch) -> None:
    mod, repo = _load_mod(), _fake_repo(tmp_path / "repo")
    # 1) Pinned Pi: key tracks version/epoch/missing, verify catches mismatch/taint/broken bin, ensure installs & exports bin.
    e1 = {**os.environ, "PICO_CI_CACHE_EPOCH": "2026-12-21"}
    k_pi = json.loads(_run("env-key", "--kind", "pi", repo=repo, env=e1).stdout)["key"]
    assert json.loads(_run("env-key", "--kind", "pi", repo=repo, env={**e1, "PICO_TRUE_PI_PACKAGE": "@earendil-works/pi-coding-agent@0.85.0"}).stdout)["key"] != k_pi
    assert _run("env-key", "--kind", "pi", repo=tmp_path / "empty").returncode != 0
    pi_root = tmp_path / "pi"
    _fake_pi(pi_root)
    assert mod._verify("pi", pi_root, repo, False) == 0
    _fake_pi(pi_root, ver="0.84.3")
    assert mod._verify("pi", pi_root, repo, False) != 0
    _fake_pi(pi_root, rc=1)
    assert mod._verify("pi", pi_root, repo, False) != 0
    (pi_root / ".env").write_text("K=1\n", encoding="utf-8")
    assert mod._verify("pi", pi_root, repo, True) != 0 and not pi_root.exists()
    out_pi, env_pi = tmp_path / "out_pi", tmp_path / "env_pi"
    monkeypatch.setenv("GITHUB_ENV", str(env_pi))
    monkeypatch.setattr(mod, "_install", lambda kind, root, _r: _fake_pi(root) if kind == "pi" else None)
    assert mod._ensure("pi", pi_root, repo, str(out_pi)) == 0
    assert "installed=true\n" in out_pi.read_text("utf-8") and f"PICO_TRUE_PI_BIN={pi_root / 'node_modules/.bin/pi'}\n" in env_pi.read_text("utf-8")
    assert mod._ensure("pi", pi_root, repo, str(out_pi)) == 0 and "installed=false\n" in out_pi.read_text("utf-8")
    # Offline fallback install failure propagates non-zero for pi.
    assert _run("ensure", "--kind", "pi", "--root", str(tmp_path / "pi-offline"), repo=repo, env={**e1, "npm_config_offline": "true", "npm_config_cache": str(tmp_path / "empty-npm")}).returncode != 0
    # 2) Playwright (py / librechat / ext): revision key, both chromium + headless_shell probes, clean & fallback.
    py_pw_json = tmp_path / "py_browsers.json"
    py_pw_json.write_text(json.dumps({"browsers": [{"name": "chromium", "revision": "1259"}, {"name": "chromium-headless-shell", "revision": "1259"}]}), encoding="utf-8")
    monkeypatch.setattr(mod, "_pw_py_info", lambda: ("1.63.0", py_pw_json))
    for kind, rev, sname in (("playwright-py", "1259", "chrome-headless-shell"), ("playwright-librechat", "1194", "headless_shell"), ("playwright-ext", "1259", "chrome-headless-shell")):
        spec = mod._spec(kind, repo)
        assert f"c{rev}-hs{rev}" in spec["key"]
        lock_p = repo / ("requirements-dev.txt" if kind == "playwright-py" else f"{mod.PW_NODE_DIRS[kind]}/package-lock.json")
        old_lock = lock_p.read_text("utf-8")
        lock_p.write_text(old_lock + "\n", encoding="utf-8")
        assert mod._spec(kind, repo)["key"] != spec["key"]
        lock_p.write_text(old_lock, encoding="utf-8")
        pw_root = tmp_path / f"pw-{kind}"
        assert mod._verify(kind, pw_root, repo, False) != 0
        _fake_pw(pw_root, rev, shell_name=sname)
        assert mod._verify(kind, pw_root, repo, False) == 0
        (pw_root / "leak.sqlite").write_text("x", encoding="utf-8")
        assert mod._verify(kind, pw_root, repo, False) != 0
        (pw_root / "leak.sqlite").unlink()
        wrong_rev = tmp_path / f"wrong-{kind}"
        _fake_pw(wrong_rev, "9999", shell_name=sname)
        assert mod._verify(kind, wrong_rev, repo, False) != 0
        half_pw = tmp_path / f"half-{kind}"
        _mk_bin(half_pw / f"chromium-{rev}/chrome-linux/chrome", "echo Chromium")
        assert mod._verify(kind, half_pw, repo, False) != 0
        _fake_pw(pw_root, rev, shell_name=sname, rc=1)
        out_pw, env_pw = tmp_path / f"out-{kind}", tmp_path / f"env-{kind}"
        monkeypatch.setenv("GITHUB_ENV", str(env_pw))
        monkeypatch.setattr(mod, "_install", lambda _k, r, _repo, _rev=rev, _sn=sname: _fake_pw(r, _rev, shell_name=_sn))
        assert mod._ensure(kind, pw_root, repo, str(out_pw)) == 0
        assert "installed=true\n" in out_pw.read_text("utf-8") and f"PLAYWRIGHT_BROWSERS_PATH={pw_root}\n" in env_pw.read_text("utf-8")
        # Install returning unverified state fails non-zero.
        bad_pw = tmp_path / f"bad-{kind}"
        monkeypatch.setattr(mod, "_install", lambda _k, r, _repo: r.mkdir(parents=True, exist_ok=True))
        assert mod._ensure(kind, bad_pw, repo, None) != 0


def test_librechat_npm_cache(tmp_path: Path, monkeypatch) -> None:
    mod, repo = _load_mod(), _fake_repo(tmp_path / "repo")
    lc, e1 = repo / "apps/librechat", {**os.environ, "PICO_CI_CACHE_EPOCH": "2026-12-21"}
    k_lc = json.loads(_run("env-key", "--kind", "librechat-npm", repo=repo, env=e1).stdout)["key"]
    assert json.loads(_run("env-key", "--kind", "librechat-npm", repo=repo, env={**e1, "PICO_CI_CACHE_EPOCH": "2026-12-22"}).stdout)["key"] != k_lc
    old_lock = (lc / "package-lock.json").read_text("utf-8")
    (lc / "package-lock.json").write_text(old_lock + "\n", encoding="utf-8")
    assert json.loads(_run("env-key", "--kind", "librechat-npm", repo=repo, env=e1).stdout)["key"] != k_lc
    (lc / "package-lock.json").write_text(old_lock, encoding="utf-8")
    for ws_rel in ("api/package.json", "packages/api/package.json"):
        ws_pj = lc / ws_rel
        orig_ws = ws_pj.read_text("utf-8")
        ws_pj.write_text(orig_ws + "\n", encoding="utf-8")
        assert json.loads(_run("env-key", "--kind", "librechat-npm", repo=repo, env=e1).stdout)["key"] != k_lc
        ws_pj.write_text(orig_ws, encoding="utf-8")
    assert _run("env-key", "--kind", "librechat-npm", repo=tmp_path / "empty").returncode != 0
    _fake_librechat_nm(lc)
    assert mod._verify("librechat-npm", lc, repo, False) == 0
    # Package recorded in .package-lock.json but missing on disk must fail verify.
    shutil.rmtree(lc / "api/node_modules/dep-a")
    assert _run("verify", "--kind", "librechat-npm", "--root", str(lc), repo=repo).returncode == 1
    _fake_librechat_nm(lc)
    # Missing required nested package in .package-lock.json must fail verify.
    nm_lock_p = lc / "node_modules/.package-lock.json"
    nm_data = json.loads(nm_lock_p.read_text("utf-8"))
    del nm_data["packages"]["api/node_modules/dep-a"]
    nm_lock_p.write_text(json.dumps(nm_data), encoding="utf-8")
    assert mod._verify("librechat-npm", lc, repo, False) != 0
    # Non-dict JSON root or non-dict package entry must fail verify & clean without AttributeError.
    for bad_json in ("null", "[]", '{"lockfileVersion":3,"packages":{"node_modules/jest":"bad"}}'):
        _fake_librechat_nm(lc)
        nm_lock_p.write_text(bad_json, encoding="utf-8")
        assert mod._verify("librechat-npm", lc, repo, True) != 0
        assert not (lc / "node_modules").exists() and (lc / "package.json").is_file()
    _fake_librechat_nm(lc, jest_ver="29.0.0")
    assert mod._verify("librechat-npm", lc, repo, False) != 0
    _fake_librechat_nm(lc, vite_rc=1)
    assert mod._verify("librechat-npm", lc, repo, False) != 0
    _fake_librechat_nm(lc)
    (lc / "node_modules/@librechat/api").unlink()
    assert mod._verify("librechat-npm", lc, repo, False) != 0
    _fake_librechat_nm(lc)
    (lc / "api/node_modules/.env").write_text("SECRET=1\n", encoding="utf-8")
    assert mod._verify("librechat-npm", lc, repo, True) != 0
    assert not (lc / "node_modules").exists() and not (lc / "api/node_modules").exists()
    assert (lc / "package.json").is_file() and (lc / "api/package.json").is_file()
    out_lc = tmp_path / "out_lc"
    monkeypatch.setattr(mod, "_install", lambda k, r, _repo: _fake_librechat_nm(r) if k == "librechat-npm" else None)
    assert mod._ensure("librechat-npm", lc, repo, str(out_lc)) == 0 and "installed=true\n" in out_lc.read_text("utf-8")
    assert mod._ensure("librechat-npm", lc, repo, str(out_lc)) == 0 and "installed=false\n" in out_lc.read_text("utf-8")
    # Missing/corrupted install with offline npm ci fails non-zero and preserves source files.
    (lc / "node_modules/.package-lock.json").write_text("{bad", encoding="utf-8")
    assert _run("ensure", "--kind", "librechat-npm", "--root", str(lc), repo=repo, env={**e1, "npm_config_offline": "true", "npm_config_cache": str(tmp_path / "empty-npm")}).returncode != 0
    assert (lc / "package.json").is_file()


def test_ci_workflow_action_and_paths_contract() -> None:
    yml, act = (ROOT / ".github/workflows/ci.yml").read_text("utf-8"), (ROOT / ".github/actions/ci-cache/action.yml").read_text("utf-8")
    for tok in ("name: python-lint-test", "name: product-ui-librechat-shell", "name: product-ui-tests", "./.github/actions/ci-cache", "kind: python", "kind: pi", "kind: librechat-npm", "root: apps/librechat", "kind: playwright-py", "kind: playwright-librechat", "kind: playwright-ext", "pytest -n auto --dist loadfile --durations=20 tests/unit", "pytest -n auto --dist loadfile --durations=20 tests/integration", "pytest -q tests/security", "pytest -q tests/replay", "node scripts/night-sandbox/p-workbench-continue-local.mjs"):
        assert tok in yml, tok
    assert (ROOT / "apps/librechat/package-lock.json").is_file()
    _, ws_dirs, _ = _load_mod()._librechat_layout(ROOT)
    for sub in ("apps/librechat/node_modules", *(f"apps/librechat/{d}/node_modules" for d in ws_dirs)):
        assert sub in yml, sub
    paths_res = json.loads(subprocess.run([sys.executable, str(ROOT / "scripts/ci-paths.py"), "--event", "pull_request", "--repo", str(ROOT), "--from-stdin"], input="M\tapps/librechat/package-lock.json\n", capture_output=True, text=True, check=True).stdout)
    assert paths_res["python"] is True
    assert "uses: actions/cache@v4" not in yml
    for tok in ("scripts/ci-cache.py env-key", "actions/cache/restore@v4", '--ref "${{ github.ref }}"', "restore-keys: ${{ steps.key.outputs.restore_keys }}", "scripts/ci-cache.py ensure", "inputs.root || inputs.path", "actions/cache/save@v4", "${{ github.run_id }}-${{ github.run_attempt }}", "working-directory: ${{ github.workspace }}"):
        assert tok in act, tok
    # Corrupt cache hit that fell back to fresh install must still save under a fresh generation key.
    assert "cache-hit != 'true'" not in act
    # Only main writes the shared cache; one key per run (no per-job duplicates).
    assert "if: steps.ensure.outputs.installed == 'true' && github.ref == 'refs/heads/main'" in act
    assert "github.job" not in act and act.count("key: ${{ steps.key.outputs.key }}-${{ github.run_id }}-${{ github.run_attempt }}") == 2
    for rel in ("M\tscripts/ci-cache.py\n", "M\t.github/actions/ci-cache/action.yml\n"):
        assert all(json.loads(subprocess.check_output([sys.executable, str(ROOT / "scripts/ci-paths.py"), "--from-stdin"], input=rel, cwd=ROOT, text=True)).values()), rel


def _run_parallel(spec: object, repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), "run-parallel", "--repo", str(repo), "--spec", "-"], input=spec if isinstance(spec, str) else json.dumps(spec), capture_output=True, text=True, check=False)


def test_run_parallel_isolation_failure_and_workflow_spec(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    for d in ("dir_a", "dir_b", "dir_c", "dir_a/sub"):
        (repo / d).mkdir(parents=True)
    a_rdy, b_rdy = tmp_path / "a.ready", tmp_path / "b.ready"
    barrier = (
        "import os,pathlib,sys,time;me,peer,mb,tag=sys.argv[1:5];buf=bytearray(int(mb)*1024*1024);"
        "buf[::4096]=b'x'*len(buf[::4096]);pathlib.Path(me).write_text('1');end=time.monotonic()+5.0\n"
        "while not pathlib.Path(peer).exists():\n if time.monotonic()>end: raise SystemExit(2)\n time.sleep(0.02)\n"
        "time.sleep(0.2);print(tag,os.getcwd(),os.getenv('LANE_MARK'),os.getenv('OTHER_MARK'),len(buf))"
    )
    ok = _run_parallel([{"name": "lane-a", "cwd": "dir_a", "env": {"LANE_MARK": "A"}, "steps": [{"name": "a1", "cmd": [sys.executable, "-c", barrier, str(a_rdy), str(b_rdy), "40", "A"]}]}, {"name": "lane-b", "steps": [
        {"name": "b1", "cwd": "dir_b", "env": {"OTHER_MARK": "B"}, "cmd": [sys.executable, "-c", barrier, str(b_rdy), str(a_rdy), "40", "B1"]},
        {"name": "b2", "cwd": "dir_c", "env": {"OTHER_MARK": "C"}, "cmd": f"{sys.executable} -c \"import os;print('B2',os.getcwd(),os.getenv('OTHER_MARK'))\""},
    ]}], repo)
    assert ok.returncode == 0 and f"A {repo / 'dir_a'} A None" in ok.stdout and f"B1 {repo / 'dir_b'} None B" in ok.stdout and f"B2 {repo / 'dir_c'} C" in ok.stdout
    rss_m = re.search(r"parallel-summary .*peak_rss_mb=([0-9.]+)", ok.stdout)
    assert rss_m and float(rss_m.group(1)) >= 70.0, ok.stdout[-300:]

    marker, hit = tmp_path / "should_not_exist", tmp_path / "collision_ran"
    fail_b = _run_parallel([{"name": "ok-a", "cwd": "dir_a", "steps": [{"name": "a", "cmd": [sys.executable, "-c", "print('OK_A')"]}]}, {"name": "bad-b", "steps": [{"name": "b1", "cwd": "dir_b", "cmd": [sys.executable, "-c", "print('FAIL_B1'); raise SystemExit(7)"]}, {"name": "b2", "cwd": "dir_c", "cmd": [sys.executable, "-c", f"open({str(marker)!r},'w').write('x')"]}]}], repo)
    assert fail_b.returncode == 7 and "OK_A" in fail_b.stdout and "FAIL_B1" in fail_b.stdout and not marker.exists()
    fail_a = _run_parallel([{"name": "bad-a", "cwd": "dir_a", "steps": [{"name": "a", "cmd": [sys.executable, "-c", "print('FAIL_A'); raise SystemExit(5)"]}]}, {"name": "ok-b", "cwd": "dir_b", "steps": [{"name": "b", "cmd": [sys.executable, "-c", "print('OK_B')"]}]}], repo)
    assert fail_a.returncode == 5 and "FAIL_A" in fail_a.stdout and "OK_B" in fail_a.stdout

    mod, spec_f, orig_open = _load_mod(), tmp_path / "enospc.json", Path.open
    spec_f.write_text(json.dumps([{"name": "l1", "cwd": "dir_a", "steps": [{"name": "s1", "cmd": [sys.executable, "-c", "print('OK')"]}]}, {"name": "l2", "cwd": "dir_b", "steps": [{"name": "s2", "cmd": [sys.executable, "-c", "print('OK2')"]}]}]), "utf-8")
    for err_cls in (OSError, RuntimeError):
        monkeypatch.setattr(Path, "open", lambda self, *a, _e=err_cls, **kw: (_ for _ in ()).throw(_e("boom")) if "lane-1-step-0.log" in str(self) else orig_open(self, *a, **kw))
        assert mod._run_parallel(str(spec_f), repo) != 0
    monkeypatch.undo()

    child_pid_f, sig_spec_f = tmp_path / "grandchild.pid", tmp_path / "sig.json"
    gc_py = f"import os,pathlib,signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);pathlib.Path({str(child_pid_f)!r}).write_text(str(os.getpid()));time.sleep(30)"
    hang_py = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',{gc_py!r}]);print('PARTIAL_LOG_VISIBLE',flush=True);time.sleep(30)"
    sig_spec_f.write_text(json.dumps([{"name": "hang", "cwd": "dir_a", "steps": [{"name": "s1", "cmd": [sys.executable, "-c", hang_py]}]}]), "utf-8")
    proc = subprocess.Popen([sys.executable, str(SCRIPT), "run-parallel", "--repo", str(repo), "--spec", str(sig_spec_f)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    end = time.monotonic() + 5.0
    while not (child_pid_f.exists() and child_pid_f.read_text("utf-8").strip()) and time.monotonic() < end:
        time.sleep(0.02)
    gpid = int(child_pid_f.read_text("utf-8").strip())
    proc.send_signal(signal.SIGINT)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=5)
    assert proc.returncode != 0 and "PARTIAL_LOG_VISIBLE" in out
    try:
        os.kill(gpid, 0)
        os.kill(gpid, signal.SIGKILL)
        raise AssertionError(f"grandchild {gpid} survived SIGTERM")
    except OSError:  # swallow-ok: grandchild exited after process-group SIGTERM
        pass

    coll = _run_parallel([{"name": "l1", "cwd": "dir_a", "steps": [{"name": "s1", "cmd": [sys.executable, "-c", f"open({str(hit)!r},'w').write('1')"]}]}, {"name": "l2", "cwd": "dir_a", "steps": [{"name": "s2", "cmd": [sys.executable, "-c", f"open({str(hit)!r},'w').write('2')"]}]}], repo)
    assert coll.returncode == 1 and "cwd conflict" in coll.stderr and not hit.exists()
    # Only identical cwds conflict; layered parent/child cwds (apps/librechat vs its client/api) are allowed.
    nested = _run_parallel([{"name": "p", "cwd": "dir_a", "steps": [{"name": "s1", "cmd": ["true"]}]}, {"name": "c", "cwd": "dir_a/sub", "steps": [{"name": "s2", "cmd": ["true"]}]}], repo)
    assert nested.returncode == 0, nested.stderr
    for bad in ("[]", "{bad", [{"name": "empty", "cwd": "dir_a", "steps": []}], [{"name": "miss", "cwd": "no_such_dir", "steps": [{"name": "s", "cmd": ["true"]}]}]):
        assert _run_parallel(bad, repo).returncode != 0
    assert _run_parallel([{"name": "nobin", "cwd": "dir_a", "steps": [{"name": "s", "cmd": ["__no_such_pico_ci_bin__"]}]}], repo).returncode == 127

    yml = (ROOT / ".github/workflows/ci.yml").read_text("utf-8")
    assert _load_mod(ROOT / "scripts/accept-precheck.py").required_ci_entries(yml) == ({"pico-ux-plus-attach", "pico-ux-composer-type-icon", "pico-ux-visual-chat", "pico-ux-workbench-preview"}, {"p-workbench-continue-local.mjs"})
    lanes = json.loads(re.search(r"run-parallel --spec - <<'PICO_SUITE_EOF'\n(.*?)\n\s*PICO_SUITE_EOF", yml, re.DOTALL).group(1))
    assert len(lanes) == 2
    seen_cwds, cmds = set(), []
    for lane in lanes:
        lane_cwds = {(ROOT / s.get("cwd", lane.get("cwd", "."))).resolve() for s in lane["steps"]}
        assert all(c.is_dir() for c in lane_cwds) and not (seen_cwds & lane_cwds)
        seen_cwds |= lane_cwds
        cmds.extend(s["cmd"] if isinstance(s["cmd"], str) else " ".join(s["cmd"]) for s in lane["steps"])
    joined = "\n".join(cmds)
    for tok in ("e2e/playwright.config.mock.ts", "--retries=0", "pico-ux-plus-attach", "pico-ux-composer-type-icon", "pico-ux-visual-chat", "pico-ux-workbench-preview", "src/hooks/Pico/", "src/components/Projects/__tests__/ProjectWorkspace", r"Pico/usePicoTaskLedger\.cancel|picoSandboxSession\.test", "server/routes/pico.test|server/services/picoSteer.test|server/services/picoChatMask.test|server/services/picoTaskConversation.test"):
        assert tok in joined, tok
