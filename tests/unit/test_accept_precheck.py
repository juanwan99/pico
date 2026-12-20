"""Unit tests for scripts/accept-precheck.py (pico#1856)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "accept-precheck.py"
CI_BASE = (
    "jobs:\n  product-ui-build:\n    steps: []\n  product-ui-suite:\n    steps:\n"
    "      - run: npx playwright test pico-ux-visual-chat\n  workbench-continue:\n    steps:\n"
    "      - run: node scripts/night-sandbox/p-workbench-continue-local.mjs\n"
    "  product-ui-tests:\n    needs: [product-ui-build, product-ui-suite, workbench-continue]\n"
)
AGENTS = "E2E-SMOKE: bash scripts/e2e-smoke.sh --prod\nE2E-EXTRA: bash scripts/custom-e2e.sh\n"
DAILY = (
    "p-workbench-rename-live · #1815 · node scripts/night-sandbox/p-workbench-rename-live.mjs\n"
    "p-workbench-composer-live · #1728 · node scripts/night-sandbox/p-workbench-composer-live.mjs\n"
    "p-workbench-continue-live · #1607 · node scripts/night-sandbox/p-workbench-continue-live.mjs\n"
)
GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content, encoding="utf-8")
    subprocess.check_call(["git", "add", "."], cwd=repo, env=GENV)
    subprocess.check_call(["git", "commit", "-q", "-m", msg], cwd=repo, env=GENV)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=GENV, text=True).strip()


def _pr(num: int, oid: str, ts: str) -> dict:
    return {"url": f"https://example.test/pull/{num}", "mergedAt": ts, "mergeCommit": {"oid": oid}}


def _md(card: int, body: str = "", *cmts: tuple[str, str]) -> str:
    return f"# #{card}\n{body}\n" + ("## 卡上评论（新的在后）\n" + "\n".join(f"### {t}\n{c}" for t, c in cmts) if cmts else "")


def _run(tmp: Path, repo: Path, head: str, prs: list[dict], md: str = "# #1815\n", tip: str | dict | None = None, card: int = 1815, ddir: Path | None = None):
    p_pr, p_md, p_tip = tmp / "prs.json", tmp / "CARD.md", tmp / "tip.json"
    p_pr.write_text(json.dumps(prs), encoding="utf-8")
    p_md.write_text(md, encoding="utf-8")
    tv = {"ok": True, "git_sha": head} if tip is None else tip
    p_tip.write_text(tv if isinstance(tv, str) else json.dumps(tv), encoding="utf-8")
    env = {**os.environ, "AP_ACCEPT_HEAD": head, "AP_ACCEPT_PRS": str(p_pr), "AP_ACCEPT_CARD_MD": str(p_md),
           "AP_ACCEPT_CARD": f"https://example.test/issues/{card}", "ACCEPT_PRECHECK_GIT_DIR": str(repo), "ACCEPT_PRECHECK_TIP_JSON": str(p_tip)}
    env.pop("ACCEPT_PRECHECK_DAILY_DIR", None)
    if ddir is not None:
        env["ACCEPT_PRECHECK_DAILY_DIR"] = str(ddir)
    return subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, env=env, check=False)


def test_1815_1728_1607_scope_e2e_and_errors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo)
    base = _commit(repo, {"AGENTS.md": AGENTS, ".github/workflows/ci.yml": CI_BASE, "scripts/acceptance-daily.txt": ""}, "base")
    c1 = _commit(repo, {"apps/librechat/client/src/components/Chat/Title.tsx": "export {}\n"}, "1")
    r1 = _run(tmp_path, repo, c1, [_pr(1817, c1, "2026-12-19T00:09:01Z")])
    assert r1.returncode == 1 and "未登记" in r1.stdout
    c2 = _commit(repo, {"scripts/acceptance-daily.txt": DAILY, "scripts/night-sandbox/p-workbench-rename-live.mjs": "//\n"}, "2")
    p15 = [_pr(1817, c1, "2026-12-19T00:09:01Z"), _pr(1818, c2, "2026-12-19T18:47:07Z")]
    for bad in ("## 不过清单\np-workbench-rename-live PASS", "p-workbench-rename-live 没通过"):
        assert _run(tmp_path, repo, c2, p15, _md(1815, "", ("2026-12-19T20:00:00Z", bad))).returncode == 1
    r2 = _run(tmp_path, repo, c2, p15, _md(1815, "", ("2026-12-19T21:04:26Z", "p-workbench-rename-live → 5/5 PASS")))
    assert r2.returncode == 0 and "不签 PASS" in r2.stdout
    c3 = _commit(repo, {"apps/librechat/client/src/hooks/Files/u.ts": "export {}\n"}, "3")
    c4 = _commit(repo, {"apps/librechat/e2e/specs/mock/pico-ux-plus-attach.spec.ts": "//\n", "scripts/night-sandbox/p-workbench-composer-live.mjs": "//\n"}, "4")
    p28 = [_pr(1739, c3, "2026-12-16T09:00:32Z"), _pr(1772, c4, "2026-12-18T08:08:30Z")]
    ok28 = _md(1728, "", ("2026-12-19T00:46:39Z", "p-workbench-composer-live PASS"))
    assert _run(tmp_path, repo, c4, p28, ok28, card=1728).returncode == 1
    c5 = _commit(repo, {".github/workflows/ci.yml": CI_BASE.replace("pico-ux-visual-chat", "pico-ux-plus-attach")}, "5")
    assert _run(tmp_path, repo, c5, [*p28, _pr(1832, c5, "2026-12-20T00:56:16Z")], ok28, card=1728).returncode == 0
    c6 = _commit(repo, {"scripts/night-sandbox/p-workbench-continue-live.mjs": "// v2\n"}, "6")
    assert _run(tmp_path, repo, c6, [_pr(1846, c6, "2026-12-20T04:30:52Z")], _md(1607), card=1607).returncode == 1
    ddir = tmp_path / "daily" / "20261220-050000-daily"
    ddir.mkdir(parents=True)
    (ddir / "summary.txt").write_text(f"PASS p-workbench-continue-live · #1607\nacceptance 1/1 PASS · {c6}\n", "utf-8")
    assert _run(tmp_path, repo, c6, [_pr(1846, c6, "2026-12-20T04:30:52Z")], _md(1607), card=1607, ddir=ddir.parent).returncode == 0
    cd = _commit(repo, {"docs/NOTE.md": "hi\n", "tests/unit/test_x.py": "assert 1\n"}, "docs")
    p1 = [_pr(1, cd, "2026-12-20T01:00:00Z")]
    assert _run(tmp_path, repo, cd, p1, _md(9), {"ok": True, "git_sha": base}, 9).returncode == 1
    assert _run(tmp_path, repo, cd, p1, _md(9), card=9).returncode == 0
    e2e = "## E2E\nE2E: bash scripts/custom-e2e.sh --prod"
    assert _run(tmp_path, repo, cd, p1, _md(9, e2e), card=9).returncode == 1
    assert _run(tmp_path, repo, cd, p1, _md(9, e2e, ("2026-12-20T02:00:00Z", "E2E: scripts/custom-e2e.sh → PASS")), card=9).returncode == 0
    assert _run(tmp_path, repo, cd, [], _md(9), card=9).returncode == 1
    assert _run(tmp_path, repo, cd, p1, _md(9), "{bad", 9).returncode == 2
    assert _run(tmp_path, repo, cd, p1, _md(9), card=9, ddir=tmp_path / "no").returncode == 2
