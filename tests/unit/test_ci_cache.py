"""Tests for scripts/ci-cache.py and CI Python venv caching (pico#1859 step 1)."""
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
    return base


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


def test_ci_workflow_action_and_paths_contract() -> None:
    yml, act = (ROOT / ".github/workflows/ci.yml").read_text("utf-8"), (ROOT / ".github/actions/ci-cache/action.yml").read_text("utf-8")
    for tok in ("name: python-lint-test", "name: product-ui-librechat-shell", "name: product-ui-tests", "./.github/actions/ci-cache", "kind: python", "pytest -n auto --dist loadfile --durations=20 tests/unit", "pytest -n auto --dist loadfile --durations=20 tests/integration", "pytest -q tests/security", "pytest -q tests/replay", "node scripts/night-sandbox/p-workbench-continue-local.mjs"):
        assert tok in yml, tok
    for tok in ("scripts/ci-cache.py env-key", "actions/cache/restore@v4", "restore-keys:", "scripts/ci-cache.py ensure", "actions/cache/save@v4", "${{ github.run_id }}-${{ github.run_attempt }}", "working-directory: ${{ github.workspace }}"):
        assert tok in act, tok
    # Corrupt cache hit that fell back to fresh install must still save under a fresh generation key.
    assert "cache-hit != 'true'" not in act
    for rel in ("M\tscripts/ci-cache.py\n", "M\t.github/actions/ci-cache/action.yml\n"):
        assert all(json.loads(subprocess.check_output([sys.executable, str(ROOT / "scripts/ci-paths.py"), "--from-stdin"], input=rel, cwd=ROOT, text=True)).values()), rel
