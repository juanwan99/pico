"""Tests for scripts/ci-paths.py and .github/workflows/ci.yml path routing (pico#1857)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT, CI_YML = ROOT / "scripts/ci-paths.py", ROOT / ".github/workflows/ci.yml"
KEYS = ("python", "replay", "ui_suite", "workbench_continue", "browser_extension")
ALL_TRUE = {k: True for k in KEYS}


def _pick(*on: str) -> dict[str, bool]:
    return {k: k in on for k in KEYS}


def _run(*args: str, stdin: str | None = None, repo: Path = ROOT) -> tuple[int, dict]:
    p = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), *args],
                       input=stdin, capture_output=True, text=True, check=False)
    return p.returncode, json.loads(p.stdout)


def test_ci_paths_classification_matrix(tmp_path: Path) -> None:
    cases = [
        ("M\tdocs/NOTE-ONLY.md\nM\tapps/librechat/UPSTREAM.md\n", _pick()),
        ("M\tAGENTS.md\n", _pick("python")), ("M\tdocs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md\n", _pick("python")),
        ("M\tdocs/contracts/tools.md\n", _pick("python")), ("M\ttests/unit/test_example.py\n", _pick("python")),
        ("M\tscripts/pico-fault-upstream.py\n", _pick("python", "replay")), ("M\ttests/conftest.py\n", _pick("python", "replay")),
        ("M\ttestdata/deep-eval/checkers.py\n", _pick("python", "replay")), ("M\ttestdata/deep-eval/checkers_rest.py\n", _pick("python", "replay")),
        ("M\tscripts/night-sandbox/lib.mjs\n", _pick("python", "workbench_continue")), ("M\tscripts/night-sandbox/helper.py\n", _pick("python", "workbench_continue")),
        ("M\tapps/librechat/client/src/utils/__tests__/picoI18nOverlay.spec.ts\n", _pick("ui_suite")),
        ("M\tapps/librechat/client/src/components/Chat/ChatTitleEditor.tsx\n", _pick("ui_suite", "workbench_continue")),
        ("M\tapps/librechat/client/src/components/Chat/ChatView.tsx\n", _pick("python", "ui_suite", "workbench_continue")),
        ("M\tapps/librechat/Dockerfile.pico-fast\n", _pick("python", "ui_suite", "workbench_continue")),
        ("M\tapps/librechat/skill/skill-chat/SKILL.md\n", _pick("python", "ui_suite", "workbench_continue")),
        ("M\tservices/sandbox_worker/external_browser.py\n", _pick("python", "replay")),
        ("M\tservices/orchestrator/pico_orchestrator/true_pi/runner.py\n", _pick("python", "replay", "workbench_continue")),
        ("M\tscripts/night-sandbox/p-workbench-continue-local.mjs\n", _pick("workbench_continue")), ("M\tscripts/night-sandbox/p-workbench-rename-live.mjs\n", _pick()),
        ("A\tapps/browser-extension/src/bg.ts\n", _pick("browser_extension")), ("D\tapps/browser-extension/src/old.ts\n", _pick("browser_extension")),
        ("R100\tdocs/a.md\tservices/api/app/x.py\n", _pick("python", "replay", "workbench_continue")), ("R100\tservices/sandbox_worker/a.py\tdocs/a.md\n", _pick("python", "replay")),
        ("M\tapps/librechat/client/src/components/Chat/ChatTitleEditor.tsx\nM\tapps/browser-extension/src/bg.ts\n", _pick("ui_suite", "workbench_continue", "browser_extension")),
        ("M\trequirements-dev.txt\n", ALL_TRUE), ("M\t.github/workflows/ci.yml\n", ALL_TRUE),
        ("M\tscripts/ci-paths.py\n", ALL_TRUE), ("A\tUNKNOWN-ROOT-FILE.txt\n", ALL_TRUE), ("", ALL_TRUE),
    ]
    for diff_in, want in cases:
        assert _run("--from-stdin", stdin=diff_in) == (0, want), diff_in
    for ev in ("schedule", "workflow_dispatch"):
        assert _run("--event", ev, "--from-stdin", stdin="M\tdocs/NOTE-ONLY.md\n") == (0, ALL_TRUE)
    gh_out = tmp_path / "gh.out"
    assert _run("--from-stdin", "--github-output", str(gh_out), stdin="M\tdocs/NOTE-ONLY.md\n")[0] == 0
    assert "python=false\n" in gh_out.read_text(encoding="utf-8") and _run("--base", "HEAD~1", "--head", "HEAD", repo=tmp_path / "missing") == (0, ALL_TRUE)
    assert _run("--base", "0" * 40, "--head", "HEAD") == (0, ALL_TRUE)
    assert _run("--head", "f714d957") == (0, ALL_TRUE)
    dyn = tmp_path / "dyn"
    (dyn / "tests/unit").mkdir(parents=True)
    (dyn / "tests/unit/test_dyn.py").write_text(
        'p = ROOT / "docs" / "DYN.md"\n'
        'q = (\n    ROOT\n    / "apps"\n    / "librechat"\n    / "client"\n    / "src"\n    / "Dyn.tsx"\n)\n',
        encoding="utf-8",
    )
    assert _run("--from-stdin", stdin="M\tdocs/DYN.md\n", repo=dyn) == (0, _pick("python")) and _run("--from-stdin", stdin="M\tdocs/OTHER.md\n", repo=dyn) == (0, _pick())
    assert _run("--from-stdin", stdin="M\tapps/librechat/client/src/Dyn.tsx\n", repo=dyn) == (0, _pick("python", "ui_suite", "workbench_continue"))
    assert _run("--from-stdin", stdin="M\tapps/librechat/client/src/Other.tsx\n", repo=dyn) == (0, _pick("ui_suite", "workbench_continue"))


def test_self_test_and_ci_workflow_contract() -> None:
    p = subprocess.run([sys.executable, str(SCRIPT), "--self-test"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "no_diff=" in p.stdout, p.stdout
    src = SCRIPT.read_text(encoding="utf-8")
    st_body = src.split("def self_test(", 1)[1].split("\ndef main(", 1)[0]
    for common in (
        "scripts/ci-paths.py",
        "scripts/night-sandbox/lib.mjs",
        "scripts/pico-fault-upstream.py",
        "scripts/pico_deep_eval_browser.mjs",
        "scripts/prod-update.sh",
        "scripts/e2e-smoke.sh",
    ):
        assert common in st_body, f"self_test missing common script {common}"
    yml = CI_YML.read_text(encoding="utf-8")
    on_block = yml.split("\njobs:", 1)[0]
    assert all(s in on_block for s in ("schedule:", "37 9 * * *", "workflow_dispatch:")) and "\n  push:" not in on_block
    assert all(s in yml for s in ("name: python-lint-test", "name: product-ui-librechat-shell",
                                  "name: product-ui-tests", "scripts/ci-paths.py",
                                  "node scripts/night-sandbox/p-workbench-continue-local.mjs"))
    gate = yml.split("  product-ui-tests:", 1)[1].split("\n  browser-extension:", 1)[0]
    assert all(d in gate for d in ("changes", "product-ui-build", "product-ui-suite", "workbench-continue", "replay", "browser-extension"))
