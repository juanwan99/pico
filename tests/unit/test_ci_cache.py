"""Tests for scripts/ci-cache.py and CI verified caches (pico#1859 steps 1-2a)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci-cache.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("_ci_cache_mod", SCRIPT)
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
    (base / "requirements.txt").write_text("fastapi>=0.115,<1\n", encoding="utf-8")
    (base / "requirements-dev.txt").write_text("-r requirements.txt\nruff==0.16.1 # lint\n", encoding="utf-8")
    pi_cfg = base / "services/orchestrator/pico_orchestrator/true_pi/config.py"
    pi_cfg.parent.mkdir(parents=True, exist_ok=True)
    pi_cfg.write_text('PINNED_PI_PACKAGE = "@earendil-works/pi-coding-agent@0.84.4"\n', encoding="utf-8")
    for sub, ver, rev in (("apps/librechat", "1.56.1", "1194"), ("apps/browser-extension", "1.66.0", "1259")):
        root = base / sub
        root.mkdir(parents=True, exist_ok=True)
        (root / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {"node_modules/playwright-core": {"version": ver}}}), encoding="utf-8")
        pw = root / "node_modules/playwright-core"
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


def _fake_pw(root: Path, rev: str, *, shell_name: str = "headless_shell", rc: int = 0) -> None:
    _mk_bin(root / f"chromium-{rev}/chrome-linux/chrome", f"echo Chromium; exit {rc}")
    _mk_bin(root / f"chromium_headless_shell-{rev}/chrome-linux/{shell_name}", f"echo Shell; exit {rc}")


def _fake_venv(root: Path, *, pip_check_rc: int = 0) -> Path:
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
    for name, out in (("ruff", "ruff 0.16.1"), ("pytest", "pytest 8.4.2")):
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


def test_ci_workflow_action_and_paths_contract() -> None:
    yml, act = (ROOT / ".github/workflows/ci.yml").read_text("utf-8"), (ROOT / ".github/actions/ci-cache/action.yml").read_text("utf-8")
    for tok in ("name: python-lint-test", "name: product-ui-librechat-shell", "name: product-ui-tests", "./.github/actions/ci-cache", "kind: python", "kind: pi", "kind: playwright-py", "kind: playwright-librechat", "kind: playwright-ext", "pytest -n auto --dist loadfile --durations=20 tests/unit", "pytest -n auto --dist loadfile --durations=20 tests/integration", "pytest -q tests/security", "pytest -q tests/replay", "node scripts/night-sandbox/p-workbench-continue-local.mjs"):
        assert tok in yml, tok
    assert "uses: actions/cache@v4" not in yml
    for tok in ("scripts/ci-cache.py env-key", "actions/cache/restore@v4", "restore-keys:", "scripts/ci-cache.py ensure", "actions/cache/save@v4", "${{ github.run_id }}-${{ github.run_attempt }}", "working-directory: ${{ github.workspace }}"):
        assert tok in act, tok
    # Corrupt cache hit that fell back to fresh install must still save under a fresh generation key.
    assert "cache-hit != 'true'" not in act
    for rel in ("M\tscripts/ci-cache.py\n", "M\t.github/actions/ci-cache/action.yml\n"):
        assert all(json.loads(subprocess.check_output([sys.executable, str(ROOT / "scripts/ci-paths.py"), "--from-stdin"], input=rel, cwd=ROOT, text=True)).values()), rel
