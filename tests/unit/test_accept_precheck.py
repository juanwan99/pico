"""Unit tests for scripts/accept-precheck.py (pico#1856)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


def _commit(repo: Path, files: dict[str, str | None], msg: str, date: str | None = None) -> str:
    for rel, content in files.items():
        p = repo / rel
        p.unlink() if content is None else (p.parent.mkdir(parents=True, exist_ok=True), p.write_text(content, "utf-8"))
    env = GENV if date is None else {**GENV, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    subprocess.check_call(["git", "add", "-A"], cwd=repo, env=env)
    subprocess.check_call(["git", "commit", "-q", "-m", msg], cwd=repo, env=env)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env, text=True).strip()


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


@pytest.mark.parametrize(("gates", "expected"), [
    (None, "custom-e2e.sh"),
    ("E2E-EXTRA: bash scripts/new-e2e.sh\n", "new-e2e.sh"),
    ("", None),
])
def test_precheck_reads_gates_at_accept_head(tmp_path: Path, gates: str | None, expected: str | None) -> None:
    repo = tmp_path / "repo"
    subprocess.check_call(["git", "init", "-q", "-b", "main", str(repo)])
    files = {"AGENTS.md": AGENTS}
    if gates is not None:
        files[".ap-gates"] = gates
    head = _commit(repo, files, "accepted")
    tip = _commit(repo, {".ap-gates": "E2E-EXTRA: bash scripts/later.sh\n", "AGENTS.md": "index\n"}, "later")
    prs = [_pr(1, head, "2026-12-20T08:00:00Z")]
    result = _run(tmp_path, repo, head, prs, _md(1815, "E2E: E2E-EXTRA"), tip={"ok": True, "git_sha": tip})
    assert result.returncode == (1 if expected else 0), result.stdout + result.stderr
    if expected:
        assert f"非冒烟 E2E {expected} 缺合入后通过证据" in result.stdout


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


def test_precheck_tracks_script_renames_and_distinguishes_deletions(tmp_path: Path) -> None:
    (repo := tmp_path / "repo-rename").mkdir()
    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo)
    body_live = "\n".join(f"const step{i} = {i};" for i in range(1, 12)) + "\n"
    body_mock = "\n".join(f"test('case {i}', () => expect({i}).toBe({i}));" for i in range(1, 12)) + "\n"
    _commit(repo, {"AGENTS.md": AGENTS, ".github/workflows/ci.yml": CI_BASE, "scripts/acceptance-daily.txt": DAILY}, "base")

    # 1. 改脚本后后续 PR 改名到未登记新名 -> 明确拦截并指向新路径（含同 PR 直接改名）
    c1 = _commit(repo, {"scripts/night-sandbox/p-temp-live.mjs": body_live}, "add p-temp-live")
    c2 = _commit(repo, {"scripts/night-sandbox/p-temp-live.mjs": None, "scripts/night-sandbox/p-unreg-live.mjs": body_live}, "mv to unreg")
    r1 = _run(tmp_path, repo, c2, [_pr(201, c1, "2026-12-20T01:00:00Z")], _md(1894), card=1894)
    assert r1.returncode == 1 and "p-unreg-live.mjs" in r1.stdout
    r1_same = _run(tmp_path, repo, c2, [_pr(2011, c2, "2026-12-20T01:05:00Z")], _md(1894), card=1894)
    assert r1_same.returncode == 1 and "p-unreg-live.mjs" in r1_same.stdout

    # 1b. 多步连续改名链（并经合并提交）仍追到最终新名，登记且有合入后 PASS（评论或整跑）才放行
    subprocess.check_call(["git", "checkout", "-q", "-b", "rename-branch"], cwd=repo)
    _commit(repo, {"scripts/night-sandbox/p-unreg-live.mjs": None, "scripts/night-sandbox/p-workbench-rename-live.mjs": body_live + "// tweak\n"}, "mv to reg")
    subprocess.check_call(["git", "checkout", "-q", "main"], cwd=repo)
    _commit(repo, {"docs/unrelated.md": "x\n"}, "main advance")
    subprocess.check_call(["git", "merge", "-q", "--no-ff", "rename-branch", "-m", "merge rename"], cwd=repo, env=GENV)
    c3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=GENV, text=True).strip()
    p_chain = [_pr(201, c1, "2026-12-20T01:00:00Z"), _pr(202, c3, "2026-12-20T02:00:00Z")]
    # 仅有改名前旧名评论 -> 拦截；补上改名后新名合入后 PASS -> 放行（验收条 3）
    assert _run(tmp_path, repo, c3, p_chain, _md(1815, "", ("2026-12-20T01:30:00Z", "p-temp-live → PASS")), card=1815).returncode == 1
    assert _run(tmp_path, repo, c3, p_chain, _md(1815, "", ("2026-12-20T01:30:00Z", "p-workbench-rename-live → PASS")), card=1815).returncode == 1
    r3 = _run(tmp_path, repo, c3, p_chain, _md(1815, "", ("2026-12-20T02:10:00Z", "p-workbench-rename-live → 5/5 PASS")), card=1815)
    assert r3.returncode == 0 and "p-workbench-rename-live" in r3.stdout
    # 跨卡改名（c3 不在 AP_ACCEPT_PRS）：改名前的每日整跑不放行，包含改名提交的整跑才放行
    dd = tmp_path / "daily-rename/20261220-070000-daily"
    dd.mkdir(parents=True)
    (dd / "summary.txt").write_text(f"PASS p-workbench-rename-live · #1815\nacceptance 1/1 PASS · {c1}\n", "utf-8")
    assert _run(tmp_path, repo, c3, [_pr(201, c1, "2026-12-20T01:00:00Z")], _md(1815), card=1815, ddir=dd.parent).returncode == 1
    (dd / "summary.txt").write_text(f"PASS p-workbench-rename-live · #1815\nacceptance 1/1 PASS · {c3}\n", "utf-8")
    assert _run(tmp_path, repo, c3, [_pr(201, c1, "2026-12-20T01:00:00Z")], _md(1815), card=1815, ddir=dd.parent).returncode == 0

    # 2. 改脚本后后续 PR 改名移出 scripts/night-sandbox/p-*.mjs -> 明确拦截（不静默跳过）
    c4 = _commit(repo, {"scripts/night-sandbox/p-escape-live.mjs": body_live + "// esc\n"}, "add escape")
    c5 = _commit(repo, {"scripts/night-sandbox/p-escape-live.mjs": None, "scripts/night-sandbox/manual/p-escape-live.mjs": body_live + "// esc\n"}, "move to manual")
    r2_follow = _run(tmp_path, repo, c5, [_pr(203, c4, "2026-12-20T03:00:00Z")], _md(1894), card=1894)
    assert r2_follow.returncode == 1 and "scripts/night-sandbox/manual/p-escape-live.mjs" in r2_follow.stdout
    assert "免界面浏览器核验" not in r2_follow.stdout
    # 单 PR 直接改名移出也要拦截
    r2_direct = _run(tmp_path, repo, c5, [_pr(204, c5, "2026-12-20T03:10:00Z")], _md(1894), card=1894)
    assert r2_direct.returncode == 1 and "scripts/night-sandbox/manual/p-escape-live.mjs" in r2_direct.stdout
    # 改名为 .test.mjs 伪装单测同样拦截
    c6 = _commit(repo, {"scripts/night-sandbox/p-fake-live.mjs": body_live + "// fake\n"}, "add fake")
    c7 = _commit(repo, {"scripts/night-sandbox/p-fake-live.mjs": None, "scripts/night-sandbox/p-fake-live.test.mjs": body_live + "// fake\n"}, "mv to test")
    r2_test = _run(tmp_path, repo, c7, [_pr(205, c6, "2026-12-20T04:00:00Z")], _md(1894), card=1894)
    assert r2_test.returncode == 1 and "p-fake-live.test.mjs" in r2_test.stdout

    # 2b. MOCK_RE 改名追踪：改名到未接入 CI 的新 spec -> 拦截；改名到已接入 CI 的 spec -> 放行；移出 mock 目录 -> 拦截
    c8 = _commit(repo, {"apps/librechat/e2e/specs/mock/tmp-case.spec.ts": body_mock}, "add mock")
    c9 = _commit(repo, {"apps/librechat/e2e/specs/mock/tmp-case.spec.ts": None, "apps/librechat/e2e/specs/mock/unwired-case.spec.ts": body_mock}, "mv mock unwired")
    r_m1 = _run(tmp_path, repo, c9, [_pr(206, c8, "2026-12-20T05:00:00Z")], _md(1894), card=1894)
    assert r_m1.returncode == 1 and "unwired-case.spec.ts" in r_m1.stdout
    c10 = _commit(repo, {"apps/librechat/e2e/specs/mock/unwired-case.spec.ts": None, "apps/librechat/e2e/specs/mock/pico-ux-visual-chat.spec.ts": body_mock}, "mv mock wired")
    assert _run(tmp_path, repo, c10, [_pr(206, c8, "2026-12-20T05:00:00Z")], _md(1894), card=1894).returncode == 0
    c11 = _commit(repo, {"apps/librechat/e2e/specs/mock/pico-ux-visual-chat.spec.ts": None, "apps/librechat/e2e/specs/other/pico-ux-visual-chat.spec.ts": body_mock}, "mv mock out")
    r_m2 = _run(tmp_path, repo, c11, [_pr(206, c8, "2026-12-20T05:00:00Z")], _md(1894), card=1894)
    assert r_m2.returncode == 1 and "apps/librechat/e2e/specs/other/pico-ux-visual-chat.spec.ts" in r_m2.stdout

    # 4. 真实删除废弃检查脚本（非改名）-> 正常跳过（含后续删除与单 PR 删除）
    c12 = _commit(repo, {"scripts/night-sandbox/p-obsolete-live.mjs": body_live + "// obsolete\n"}, "add obsolete")
    c13 = _commit(repo, {"scripts/night-sandbox/p-obsolete-live.mjs": None}, "del obsolete")
    assert _run(tmp_path, repo, c13, [_pr(207, c12, "2026-12-20T06:00:00Z")], _md(1894), card=1894).returncode == 0
    assert _run(tmp_path, repo, c13, [_pr(208, c13, "2026-12-20T06:05:00Z")], _md(1894), card=1894).returncode == 0
    # 移出后再真实删除 -> 终点已不存在，正常跳过
    c14 = _commit(repo, {"scripts/night-sandbox/manual/p-escape-live.mjs": None}, "del escaped")
    assert _run(tmp_path, repo, c14, [_pr(203, c4, "2026-12-20T03:00:00Z")], _md(1894), card=1894).returncode == 0


def _merge(repo: Path, branch: str, msg: str, date: str) -> str:
    env = {**GENV, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    subprocess.check_call(["git", "merge", "-q", "--no-ff", branch, "-m", msg], cwd=repo, env=env)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env, text=True).strip()


def test_precheck_rename_review_regressions(tmp_path: Path, monkeypatch) -> None:
    import importlib.util
    import io
    from contextlib import redirect_stdout

    (repo := tmp_path / "repo-rev").mkdir()
    subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=repo)
    live = "\n".join(f"const step{i} = {i};" for i in range(1, 12)) + "\n"
    _commit(repo, {"AGENTS.md": AGENTS, ".github/workflows/ci.yml": CI_BASE, "scripts/acceptance-daily.txt": DAILY}, "base", "2026-12-20T00:00:00Z")

    # R1: --no-ff 合并提交只看相对第一父 diff，不漏第二父的未登记脚本/界面改动
    subprocess.check_call(["git", "checkout", "-q", "-b", "doc-only"], cwd=repo)
    _commit(repo, {"docs/only.md": "hello\n"}, "doc only", "2026-12-20T00:10:00Z")
    subprocess.check_call(["git", "checkout", "-q", "main"], cwd=repo)
    _commit(repo, {"scripts/night-sandbox/p-main-only-live.mjs": live, "apps/librechat/client/src/mainOnly.tsx": "export {}\n"}, "main", "2026-12-20T00:20:00Z")
    m_doc = _merge(repo, "doc-only", "merge doc-only", "2026-12-20T00:30:00Z")
    r_m = _run(tmp_path, repo, m_doc, [_pr(301, m_doc, "2026-12-20T00:30:00Z")], _md(1894), card=1894)
    assert r_m.returncode == 0 and "免界面浏览器核验" in r_m.stdout

    # R2: track_oid != oid 更新时间门槛（跨卡取 max(mts, track_ct)；同卡取该 PR mergedAt）
    c_add = _commit(repo, {"scripts/night-sandbox/p-cross-live.mjs": live + "// r2\n"}, "add", "2026-12-20T10:00:00Z")
    c_ren = _commit(repo, {"scripts/night-sandbox/p-cross-live.mjs": None, "scripts/night-sandbox/p-workbench-rename-live.mjs": live + "// r2\n"}, "ren", "2026-12-20T12:00:00Z")
    for prs_in, ts_bad, ts_ok in (([_pr(302, c_add, "2026-12-20T10:00:00Z")], "2026-12-20T11:00:00Z", "2026-12-20T12:05:00Z"), ([_pr(302, c_add, "2026-12-20T10:00:00Z"), _pr(303, c_ren, "2026-12-20T13:00:00Z")], "2026-12-20T12:30:00Z", "2026-12-20T13:05:00Z")):
        assert _run(tmp_path, repo, c_ren, prs_in, _md(1815, "", (ts_bad, "p-workbench-rename-live → 5/5 PASS")), card=1815).returncode == 1
        assert _run(tmp_path, repo, c_ren, prs_in, _md(1815, "", (ts_ok, "p-workbench-rename-live → 5/5 PASS")), card=1815).returncode == 0

    # R3: ui_t 合并保留 max(cut, uts) 与更新的 track_oid（旧 UI 提交的较晚 mergedAt 不覆盖 track_oid）
    c_ui = _commit(repo, {"apps/librechat/client/src/r3.tsx": "export {}\n"}, "ui", "2026-12-20T13:10:00Z")
    c_sc = _commit(repo, {"scripts/night-sandbox/p-r3-old-live.mjs": live + "// r3\n"}, "sc", "2026-12-20T13:20:00Z")
    c_r3 = _commit(repo, {"scripts/night-sandbox/p-r3-old-live.mjs": None, "scripts/night-sandbox/p-workbench-composer-live.mjs": live + "// r3\n"}, "r3", "2026-12-20T13:30:00Z")
    (dd := tmp_path / "daily-r3/20261220-150000-daily").mkdir(parents=True)
    p_r3 = [_pr(304, c_ui, "2026-12-20T14:00:00Z"), _pr(305, c_sc, "2026-12-20T13:20:00Z")]
    (dd / "summary.txt").write_text(f"PASS p-workbench-composer-live · #1728\nacceptance 1/1 PASS · {c_ui}\n", "utf-8")
    assert _run(tmp_path, repo, c_r3, p_r3, _md(1728), card=1728, ddir=dd.parent).returncode == 1
    assert _run(tmp_path, repo, c_r3, p_r3, _md(1728, "", ("2026-12-20T13:45:00Z", "p-workbench-composer-live → 5/5 PASS")), card=1728).returncode == 1
    assert _run(tmp_path, repo, c_r3, p_r3, _md(1728, "", ("2026-12-20T14:05:00Z", "p-workbench-composer-live → 5/5 PASS")), card=1728).returncode == 0
    (dd / "summary.txt").write_text(f"PASS p-workbench-composer-live · #1728\nacceptance 1/1 PASS · {c_r3}\n", "utf-8")
    assert _run(tmp_path, repo, c_r3, p_r3, _md(1728), card=1728, ddir=dd.parent).returncode == 0

    # R4a: oid 不在 head 第一父链时走 git diff -M oid head 追踪改名与删除
    for br, f1, f2, want, needle in (("side-track", "scripts/night-sandbox/p-side-live.mjs", "scripts/night-sandbox/p-side-unreg-live.mjs", 1, "p-side-unreg-live.mjs"), ("side-del", "scripts/night-sandbox/p-sdel-live.mjs", None, 0, "")):
        subprocess.check_call(["git", "checkout", "-q", "-b", br], cwd=repo)
        cs = _commit(repo, {f1: live + f"// {br}\n"}, f"{br} add", "2026-12-20T15:00:00Z")
        _commit(repo, {f1: None, **({f2: live + f"// {br}\n"} if f2 else {})}, f"{br} step", "2026-12-20T15:10:00Z")
        subprocess.check_call(["git", "checkout", "-q", "main"], cwd=repo)
        _commit(repo, {f"docs/{br}.md": "1\n"}, f"main {br}", "2026-12-20T15:15:00Z")
        hm = _merge(repo, br, f"merge {br}", "2026-12-20T15:20:00Z")
        rs = _run(tmp_path, repo, hm, [_pr(306, cs, "2026-12-20T15:00:00Z")], _md(1894), card=1894)
        assert rs.returncode == want and (not needle or (needle in rs.stdout and "免界面浏览器核验" not in rs.stdout))

    # R4b: 非 D 缺失不静默跳过，必须拦截且不输出免检
    spec = importlib.util.spec_from_file_location("accept_precheck_mod", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    orig_has = mod.git_has
    monkeypatch.setattr(mod, "git_has", lambda r, rev, p: False if p == "scripts/night-sandbox/p-workbench-rename-live.mjs" else orig_has(r, rev, p))
    (tmp_path / "p.json").write_text(json.dumps([_pr(302, c_add, "2026-12-20T10:00:00Z")]), "utf-8")
    (tmp_path / "c.md").write_text(_md(1815), "utf-8")
    (tmp_path / "t.json").write_text(json.dumps({"ok": True, "git_sha": c_ren}), "utf-8")
    for k, v in (("AP_ACCEPT_HEAD", c_ren), ("AP_ACCEPT_PRS", str(tmp_path / "p.json")), ("AP_ACCEPT_CARD_MD", str(tmp_path / "c.md")), ("AP_ACCEPT_CARD", "https://example.test/issues/1815"), ("ACCEPT_PRECHECK_GIT_DIR", str(repo)), ("ACCEPT_PRECHECK_TIP_JSON", str(tmp_path / "t.json"))):
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ACCEPT_PRECHECK_DAILY_DIR", raising=False)
    with redirect_stdout(buf := io.StringIO()):
        rc = mod.run_precheck()
    assert rc == 1 and "不存在" in buf.getvalue() and "免界面浏览器核验" not in buf.getvalue()
