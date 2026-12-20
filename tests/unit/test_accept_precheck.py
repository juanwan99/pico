"""Unit tests for scripts/accept-precheck.py (pico#1856)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/accept-precheck.py"
CI_BASE = (
    "jobs:\n  product-ui:\n    name: product-ui-librechat-shell\n    steps: []\n"
    "  product-ui-build:\n    steps:\n      - run: |\n          npx playwright test --retries=0 pico-ux-visual-chat\n          echo chat\n"
    "  product-ui-suite:\n    needs: product-ui-build\n    steps:\n      - run: >\n          npx playwright test --config=mock.ts\n          pico-ux-visual-chat\n        env:\n          X: chat\n"
    "  workbench-continue:\n    needs: product-ui-build\n    steps:\n      - run: node scripts/night-sandbox/p-workbench-continue-local.mjs\n"
    "  product-ui-tests:\n    needs: [product-ui-suite, workbench-continue]\n"
)
AGENTS = "E2E-SMOKE: bash scripts/e2e-smoke.sh --prod\nE2E-EXTRA: bash scripts/custom-e2e.sh\n"
DAILY = "".join(f"{n} · {c} · node scripts/night-sandbox/{n}.mjs\n" for n, c in (("p-workbench-rename-live", "#1815"), ("p-workbench-composer-live", "#1728"), ("p-workbench-continue-live", "#1607"), ("p-workbench-ui-live", "#1728/#1733"), ("p-workbench-i18n", "#1689"), ("p-workbench-i18n-live", "#1689")))
GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def _commit(repo: Path, files: dict[str, str | None], msg: str) -> str:
    for rel, content in files.items():
        p = repo / rel
        p.unlink() if content is None else (p.parent.mkdir(parents=True, exist_ok=True), p.write_text(content, "utf-8"))
    subprocess.check_call(["git", "add", "-A"], cwd=repo, env=GENV)
    subprocess.check_call(["git", "commit", "-q", "-m", msg], cwd=repo, env=GENV)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=GENV, text=True).strip()


def _pr(n: int, oid: str, ts: str) -> dict:
    return {"url": f"https://example.test/pull/{n}", "mergedAt": ts, "mergeCommit": {"oid": oid}}


def _md(c: int, body: str = "", *cmts: tuple[str, str]) -> str:
    return f"# #{c}\n{body}\n" + ("## 卡上评论（新的在后）\n" + "\n".join(f"### {t}\n{x}" for t, x in cmts) if cmts else "")


def _run(tmp: Path, repo: Path, head: str, prs: list[dict], md: str = "# #1815\n", tip: str | dict | None = None, card: int = 1815, ddir: Path | None = None):
    (tmp / "prs.json").write_text(json.dumps(prs), "utf-8")
    (tmp / "CARD.md").write_text(md, "utf-8")
    (tmp / "tip.json").write_text(tip if isinstance(tip, str) else json.dumps({"ok": True, "git_sha": head} if tip is None else tip), "utf-8")
    env = {k: v for k, v in os.environ.items() if k != "ACCEPT_PRECHECK_DAILY_DIR"} | {"AP_ACCEPT_HEAD": head, "AP_ACCEPT_PRS": str(tmp / "prs.json"), "AP_ACCEPT_CARD_MD": str(tmp / "CARD.md"), "AP_ACCEPT_CARD": f"https://example.test/issues/{card}", "ACCEPT_PRECHECK_GIT_DIR": str(repo), "ACCEPT_PRECHECK_TIP_JSON": str(tmp / "tip.json")} | ({"ACCEPT_PRECHECK_DAILY_DIR": str(ddir)} if ddir is not None else {})
    return subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, env=env, check=False)


def test_precheck_matrix_and_review_regressions(tmp_path: Path) -> None:
    (repo := tmp_path / "repo").mkdir()
    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo)
    base = _commit(repo, {"AGENTS.md": AGENTS, ".github/workflows/ci.yml": CI_BASE}, "base")
    c0, c1 = _commit(repo, {"docs/PRE.md": "1\n"}, "pre"), _commit(repo, {"apps/librechat/client/src/components/Chat/Title.tsx": "export {}\n"}, "1")
    c2 = _commit(repo, {"scripts/acceptance-daily.txt": DAILY, "scripts/night-sandbox/p-workbench-rename-live.mjs": "//\n"}, "2")
    p15 = [_pr(1817, c1, "2026-12-19T00:09:01Z"), _pr(1818, c2, "2026-12-19T18:47:07Z")]
    assert _run(tmp_path, repo, c0, [_pr(10, c0, "2026-12-18T00:00:00Z")], _md(10), card=10).returncode == 0 and _run(tmp_path, repo, c1, [p15[0]]).returncode == 1
    for bad in ("## 不过清单\np-workbench-rename-live → PASS", "p-workbench-rename-live → 1/5 pass, 4 fail", "p-workbench-rename-live 离线单测通过，待发版后跑现网", "p-workbench-rename-live 通过", "node --test scripts/night-sandbox/p-workbench-rename-live.test.mjs → 12/12 PASS", "p-workbench-rename-live.test.mjs → PASS"):
        assert _run(tmp_path, repo, c2, p15, _md(1815, "", ("2026-12-19T20:00:00Z", bad))).returncode == 1
    r2 = _run(tmp_path, repo, c2, p15, _md(1815, "", ("2026-12-19T21:04:26Z", "p-workbench-rename-live → 5/5 PASS（保存失败弹提示，不出红框，0 失败）")))
    assert r2.returncode == 0 and "不签 PASS" in r2.stdout
    c3, c4 = _commit(repo, {"apps/librechat/client/src/hooks/Files/u.ts": "export {}\n"}, "3"), _commit(repo, {"apps/librechat/e2e/specs/mock/pico-ux-plus-attach.spec.ts": "//\n", "scripts/night-sandbox/p-workbench-composer-live.mjs": "//\n"}, "4")
    c5 = _commit(repo, {".github/workflows/ci.yml": CI_BASE.replace("pico-ux-visual-chat", "pico-ux-plus-attach", 1)}, "5")
    p28, ok28 = [_pr(1739, c3, "2026-12-16T09:00:32Z"), _pr(1772, c4, "2026-12-18T08:08:30Z")], _md(1728, "", ("2026-12-19T00:46:39Z", "p-workbench-composer-live → 5/5 PASS"))
    assert _run(tmp_path, repo, c4, p28, ok28, card=1728).returncode == 1 and _run(tmp_path, repo, c5, [*p28, _pr(1832, c5, "2026-12-20T00:56:16Z")], ok28, card=1728).returncode == 0
    c6, d1, d2 = _commit(repo, {"apps/librechat/client/src/a.ts": "1\n", "scripts/night-sandbox/p-workbench-continue-local.mjs": "//\n"}, "6"), tmp_path / "daily/20261220-050000-daily", tmp_path / "daily/20261220-060000-daily"
    for d, st in ((d1, "PASS"), (d2, "FAIL")):
        d.mkdir(parents=True)
        (d / "summary.txt").write_text(f"{st} p-workbench-continue-live · #1607\nacceptance 1/1 {st} · {c6}\n", "utf-8")
    p07 = [_pr(1846, c6, "2026-12-20T04:30:52Z")]
    assert _run(tmp_path, repo, c6, p07, _md(1607), card=1607).returncode == 1 and _run(tmp_path, repo, c6, p07, _md(1607), card=1607, ddir=d1.parent).returncode == 1
    (d2 / "summary.txt").write_text(f"PASS p-workbench-continue-live · #1607\nacceptance 1/1 PASS · {c6}\n", "utf-8")
    c7, c8, c9 = _commit(repo, {"apps/librechat/client/index.html": "<html/>\n", "scripts/night-sandbox/p-workbench-ui-live.mjs": "//\n"}, "7"), _commit(repo, {"apps/librechat/e2e/specs/mock/chat.spec.ts": "//\n", "apps/librechat/client/src/a.ts": None}, "8"), _commit(repo, {"apps/librechat/packages/client/src/x.ts": "1\n"}, "9")
    assert _run(tmp_path, repo, c6, p07, _md(1607), card=1607, ddir=d1.parent).returncode == 0 and _run(tmp_path, repo, c7, [_pr(1820, c7, "2026-12-20T05:00:00Z")], _md(1819, "", ("2026-12-20T05:10:00Z", "p-workbench-ui-live → 8/8 PASS")), card=1819).returncode == 0 and _run(tmp_path, repo, c8, [_pr(1880, c8, "2026-12-20T06:00:00Z")], _md(1689, "", ("2026-12-20T06:10:00Z", "p-workbench-i18n → PASS")), card=1689).returncode == 1
    for line, want in (("p-workbench-i18n-live → PASS", 1), ("p-workbench-i18n → PASS\np-workbench-i18n-live → PASS", 0)):
        assert _run(tmp_path, repo, c9, [_pr(1881, c9, "2026-12-20T07:00:00Z")], _md(1689, "", ("2026-12-20T07:10:00Z", line)), card=1689).returncode == want
    cd = _commit(repo, {"docs/NOTE.md": "hi\n"}, "docs")
    p1, e2e = [_pr(1, cd, "2026-12-20T08:00:00Z")], "## 授权与 E2E\nE2E: bash scripts/custom-e2e.sh --prod（只读，不改现网数据）"
    for md_in, want in ((_md(9, "## 授权与 E2E\n限改 scripts/accept-precheck.py，禁止改 scripts/prod-update.sh"), 0), (_md(9, e2e), 1), (_md(9, e2e, ("2026-12-20T08:10:00Z", "E2E: scripts/custom-e2e.sh → PASS @临时栈（待合入发版）")), 1), (_md(9, e2e, ("2026-12-20T08:10:00Z", "E2E: scripts/custom-e2e.sh → PASS")), 0)):
        assert _run(tmp_path, repo, cd, p1, md_in, card=9).returncode == want
    for r, t, prs_in, want in ((repo, {"ok": True, "git_sha": base}, p1, 1), (repo, {"ok": True, "git_sha": "0" * 40}, p1, 2), (tmp_path / "no-git", None, p1, 2), (repo, None, [], 1), (repo, "{bad", p1, 2)):
        assert _run(tmp_path, r, cd, prs_in, _md(9), t, 9).returncode == want
