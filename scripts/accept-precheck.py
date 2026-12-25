#!/usr/bin/env python3
"""Pre-queue acceptance check for pico (pico#1856). Exit 0 queues only (never signs PASS)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib import error as uerr
from urllib import request as ureq

SHA_RE, SCRIPT_RE = re.compile(r"^[0-9a-f]{40}$"), re.compile(r"[\w./-]+\.(?:sh|mjs|py)\b")
CMD_SCRIPT_RE = re.compile(r"(?:^|[\s`\"'(])(?:bash|sh|python3?|node)\s+(?:-[^\s]+\s+)*([\w./-]+\.(?:sh|mjs|py))\b")
HARD_BAD_RE = re.compile(r"不过|没过|未过|没通过|未通过|不通过|(?<!\b0\s)(?<!0)\bFAIL(?:ED)?\b|未执行|没跑|未跑|待跑|待补|待发版|待验证|待合入|离线|单测|临时栈|[1-9]\d*\s*失败|失败\s*[1-9]|\.test\.mjs\b|node\s+--test", re.IGNORECASE)
MAIN_BAD_RE, PASS_RE = re.compile(r"失败|红"), re.compile(r"\bPASS\b|通过", re.IGNORECASE)
UI_RE = re.compile(r"^apps/librechat/(?:client/(?:src/|index\.html$)|api/server/|packages/(?:client|data-provider|api)/src/)")
TEST_RE = re.compile(r"(?:/__tests__/|\.(?:spec|test)\.[^/]+$|^apps/librechat/e2e/)")
LIVE_RE, MOCK_RE = re.compile(r"^scripts/night-sandbox/(p-[^/]+)\.mjs$"), re.compile(r"^apps/librechat/e2e/specs/mock/([^/]+)\.spec\.ts$")


class ReadError(RuntimeError): ...


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)
    if check and p.returncode:
        raise ReadError(f"git {' '.join(args[:3])} 失败：{p.stderr.strip()[-200:]}")
    return p


def git_has(repo: str, rev: str, path: str) -> bool:
    return bool(git(repo, "ls-tree", "--name-only", rev, "--", path).stdout.strip())


def git_show(repo: str, rev: str, path: str, required: bool = False) -> str | None:
    if git_has(repo, rev, path):
        return git(repo, "show", f"{rev}:{path}").stdout
    if required:
        raise ReadError(f"缺少必需仓库文件：{rev[:12]}:{path}")
    return None


def is_anc(repo: str, anc: str, desc: str) -> bool:
    for sha in (anc, desc):
        if not SHA_RE.fullmatch(sha) or git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            raise ReadError(f"仓库缺少或非法提交：{sha[:12]!r}（请先 fetch）")
    if (p := git(repo, "merge-base", "--is-ancestor", anc, desc, check=False)).returncode in (0, 1):
        return p.returncode == 0
    raise ReadError(f"git merge-base 失败（rc={p.returncode}）：{p.stderr.strip()[-200:]}")


def utc_ts(stamp: str) -> float:
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError as exc:
        raise ReadError(f"时间格式无效：{stamp}") from exc


def read_tip() -> str:
    ov = os.environ.get("ACCEPT_PRECHECK_TIP_JSON")
    try:
        if ov:
            raw = ov if ov.lstrip().startswith("{") else Path(ov).read_text("utf-8")
        else:
            with ureq.urlopen(os.environ.get("ACCEPT_PRECHECK_TIP_URL", "https://pico.aivia.asia/api/pico/tip"), timeout=15) as r:
                if getattr(r, "status", 200) != 200:
                    raise ReadError(f"tip 返回 HTTP {r.status}")
                raw = r.read().decode("utf-8")
        data = json.loads(raw)
    except (OSError, uerr.URLError, ValueError) as exc:
        raise ReadError(f"读取运行版本失败：{exc}") from exc
    sha, rev = (data.get("git_sha") or data.get("revision"), data.get("revision")) if isinstance(data, dict) else (None, None)
    if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or (isinstance(rev, str) and rev != sha):
        raise ReadError(f"运行版本响应无效：git_sha={sha!r} revision={rev!r}")
    return sha


def _ci_lines(blk: str) -> list[str]:
    out, buf, base = [], [], None
    for ln in [*re.sub(r"(?m)^[ \t]*#.*$", "", blk).splitlines(), ""]:
        if base is not None and ln.strip() and len(ln) - len(ln.lstrip(" \t")) > base:
            buf.append(ln.strip())
            continue
        if buf:
            out.append(" ".join(buf))
            buf.clear()
        if not ln.strip():
            continue
        base = len(m.group(1)) if (m := re.match(r"^([ \t]*(?:-[ \t]+)?)run:[ \t]*>[+-]?[ \t]*$", ln)) else None
        if base is None:
            out.append(ln)
    return re.sub(r"\\\n[ \t]*", " ", "\n".join(out)).splitlines()


def required_ci_entries(ci_yaml: str) -> tuple[set[str], set[str]]:
    by_id, by_name, want, q = {}, {}, set(), ["product-ui-tests", "product-ui-librechat-shell"]
    for m in re.finditer(r"(?ms)^  ([\w-]+):\n.*?(?=^  [\w-]+:|\Z)", ci_yaml):
        by_id[m.group(1)] = blk = m.group(0)
        if nm := re.search(r"(?m)^    name:\s*['\"]?([^'\"#\n]+?)['\"]?\s*$", blk):
            by_name[nm.group(1).strip()] = blk
    while q:
        if (blk := by_id.get(cur := q.pop()) or by_name.get(cur)) and blk not in want:
            want.add(blk)
            if m := re.search(r"(?m)^    needs:[ \t]*(?:\[([^\]]+)\]|((?:\n[ \t]+-[ \t]+[\w-]+)+)|['\"]?([\w-]+)['\"]?)[ \t]*(?:#.*)?$", blk):
                q.extend(re.findall(r"[\w-]+", m.group(1) or m.group(2) or m.group(3)))
    lines = [ln for blk in want for ln in _ci_lines(blk)]
    scripts = set(re.findall(r"scripts/night-sandbox/(p-[\w.-]+\.mjs)\b", "\n".join(lines)))
    specs = {re.sub(r"\.spec\.ts$", "", os.path.basename(t)) for line in lines for seg in re.split(r"&&|\|\||[;|]", line) if (m := re.search(r"\bplaywright\s+test\b(.*)$", seg)) for t in re.findall(r"[^\s'\"`]+", m.group(1)) if not t.startswith("-")}
    return specs, scripts


def comment_ok(cmts: list[tuple[float, str]], cut: float, needles: tuple[str, ...], e2e: bool = False) -> bool:
    pats = [re.compile(rf"(?<![\w.-]){re.escape(n)}(?![\w.-])") for n in needles if n]
    for ts, body in cmts:
        if ts >= cut and "## 不过清单" not in body and "不过 · " not in body:
            for line in body.splitlines():
                parts = re.split(r"→|->", clean := re.sub(r"~~.*?~~", " ", line), maxsplit=1)
                if len(parts) == 2 and any(p.search(parts[0]) for p in pats) and (not e2e or "E2E" in parts[0]) and not HARD_BAD_RE.search(clean) and PASS_RE.search(rhs := re.sub(r"[（(][^）)]*[）)]", " ", parts[1])) and not MAIN_BAD_RE.search(rhs):
                    return True
    return False


def daily_ok(repo: str, ddir: str | None, name: str, oid: str) -> bool:
    for summary in sorted(Path(ddir).glob("*-daily/summary.txt"), reverse=True) if ddir else []:
        try:
            text = summary.read_text("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ReadError(f"读取每日整跑汇总失败：{summary.name}（{exc}）") from exc
        if (foot := re.search(r"(?m)^acceptance\s+\d+/\d+\s+(?:PASS|FAIL)\s+·\s+([0-9a-f]{40})\s*$", text)) and not git(repo, "cat-file", "-e", f"{foot.group(1)}^{{commit}}", check=False).returncode and is_anc(repo, oid, foot.group(1)) and (m := re.search(rf"(?m)^(PASS|FAIL)\s+{re.escape(name)}\s+·", text)):
            return m.group(1) == "PASS"
    return False


def non_smoke_e2e(gates: str, body: str) -> list[str]:
    reg = {k: os.path.basename(m.group(0)) for k, cmd in re.findall(r"(?m)^(E2E-[A-Z0-9_-]+):[ \t]*(.+)$", gates) if k not in {"E2E-PATHS", "E2E-SMOKE"} and (m := SCRIPT_RE.search(cmd))}
    e2e_re, depth, want = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?E2E\b[^:：\n]{0,20}[:：]"), None, []
    for line in body.splitlines():
        if h := re.match(r"(#{1,6})\s", line):
            depth = len(h.group(1)) if "E2E" in line else (None if depth and len(h.group(1)) <= depth else depth)
        is_e2e = bool(e2e_re.match(line))
        if (depth is None and not is_e2e) or re.search(r"不命中|无需|免跑|不涉及|无（", line) or (not is_e2e and re.search(r"禁止|不动|不改", line)):
            continue
        want.extend(sc for k, sc in reg.items() if sc not in want and (sc in line or re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", line)))
        want.extend(b for hit in (SCRIPT_RE if is_e2e else CMD_SCRIPT_RE).findall(line) if (b := os.path.basename(hit)) != "e2e-smoke.sh" and not b.startswith("p-") and b not in want)
    return want


def _check_kind(path: str) -> tuple[str, str] | None:
    if (ml := LIVE_RE.match(path)) and not path.endswith(".test.mjs"):
        return ("live", ml.group(1))
    return ("mock", mm.group(1)) if (mm := MOCK_RE.match(path)) else None


def _parse_z_commits(raw: str) -> list[tuple[str, float, list[str], list[tuple[str, str, str | None]]]]:
    commits, cur_oid, cur_ct, cur_parents, cur_ops, toks, i = [], "", 0.0, [], [], raw.split("\0"), 0
    while i < len(toks):
        st = toks[i].lstrip("\n")
        if not st:
            i += 1
            continue
        if st.startswith("COMMIT:"):
            if cur_oid or cur_ops:
                commits.append((cur_oid, cur_ct, cur_parents, cur_ops))
            parts = st[7:].split(":", 2)
            cur_oid = parts[0]
            cur_ct = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
            cur_parents = parts[2].split() if len(parts) > 2 and parts[2] else []
            cur_ops, i = [], i + 1
            continue
        need = 3 if st[:1] in ("R", "C") else 2
        if i + need > len(toks):
            raise ReadError(f"git --name-status -z 输出截断：{st!r}")
        cur_ops.append((st[:1], toks[i + 1], toks[i + 2] if need == 3 else None))
        i += need
    if cur_oid or cur_ops:
        commits.append((cur_oid, cur_ct, cur_parents, cur_ops))
    return commits


def _follow_to_head(
    commits: list[tuple[str, float, list[str], list[tuple[str, str, str | None]]]],
    path: str,
    start_oid: str,
    start_ct: float,
) -> tuple[str | None, str, float]:
    cur, last_oid, last_ct = path, start_oid, start_ct
    for cid, ct, _, ops in commits:
        for op, p1, p2 in ops:
            if p1 != cur:
                continue
            if op == "R" and p2 is not None:
                cur, last_oid, last_ct = p2, cid or last_oid, ct if cid else last_ct
                break
            if op == "D":
                return None, cid or last_oid, ct if cid else last_ct
    return cur, last_oid, last_ct


def run_precheck() -> int:
    repo, head, ddir = os.environ.get("ACCEPT_PRECHECK_GIT_DIR", "."), os.environ.get("AP_ACCEPT_HEAD", "").strip(), os.environ.get("ACCEPT_PRECHECK_DAILY_DIR")
    git(repo, "rev-parse", "--git-dir")
    if ddir and not Path(ddir).is_dir():
        raise ReadError(f"每日整跑目录不存在：{ddir}")
    try:
        prs, card_md = json.loads(Path(os.environ["AP_ACCEPT_PRS"]).read_text("utf-8")), Path(os.environ["AP_ACCEPT_CARD_MD"]).read_text("utf-8")
    except (KeyError, OSError, ValueError) as exc:
        raise ReadError(f"读取 PR 或卡面文件失败：{exc}") from exc
    if not isinstance(prs, list) or not prs:
        return print("自检未过（缺 1 项）：AP_ACCEPT_PRS 为空，缺少已合入 PR") or 1
    head_md, _, rest = card_md.partition("\n## 卡上评论（新的在后")
    body, ms = (head_md.split("\n", 1)[1] if "\n" in head_md else ""), list(re.finditer(r"(?m)^### (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", rest))
    cmts = [(utc_ts(m.group(1)), rest[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(rest)]) for i, m in enumerate(ms)]
    mc = re.search(r"(\d+)$", os.environ.get("AP_ACCEPT_CARD", "")) or re.search(r"#(\d+)", card_md[:80])
    card_num, ok, miss, live = (mc.group(1) if mc else ""), [], [], read_tip()
    (ok if (has_live := is_anc(repo, head, live)) else miss).append(f"运行版本 {live[:12]} {'包含' if has_live else '不包含'}合入提交 {head[:12]}")
    ui_t, ch_live, ch_mock, escaped, missing_paths, latest = [], {}, set(), {}, {}, 0.0
    parsed_prs: list[tuple[str, float]] = []
    for pr in prs:
        try:
            parsed_prs.append((pr["mergeCommit"]["oid"], utc_ts(pr["mergedAt"])))
        except (KeyError, TypeError) as exc:
            raise ReadError(f"PR 记录缺字段：{exc}") from exc
    pr_mts: dict[str, float] = {}
    for oid, mts in parsed_prs:
        pr_mts[oid] = max(pr_mts.get(oid, -1.0), mts)
    follow_cache: dict[str, list[tuple[str, float, list[str], list[tuple[str, str, str | None]]]]] = {}
    for oid, mts in parsed_prs:
        if not is_anc(repo, oid, head):
            miss.append(f"合入版本 {head[:12]} 不包含 PR 提交 {oid[:12]}")
            continue
        latest = max(latest, mts)
        parsed = _parse_z_commits(git(repo, "diff-tree", "--no-commit-id", "--name-status", "-z", "-r", "--diff-merges=first-parent", "--root", "-M", oid).stdout)
        pr_ops = [op for _, _, _, ops in parsed for op in ops]
        tracked: list[tuple[str, str, str]] = []
        for op, p1, p2 in pr_ops:
            if any(p and UI_RE.match(p) and not TEST_RE.search(p) for p in (p1, p2)):
                ui_t.append((mts, oid))
            if op == "D":
                continue
            if op == "R" and p2 is not None:
                if k1 := _check_kind(p1):
                    tracked.append((p1, k1[0], p2))
                elif k2 := _check_kind(p2):
                    tracked.append((p2, k2[0], p2))
            else:
                target = p2 if op == "C" and p2 is not None else p1
                if k := _check_kind(target):
                    tracked.append((target, k[0], target))
        if tracked:
            if oid not in follow_cache:
                if oid == head:
                    follow_cache[oid] = []
                else:
                    log_commits = _parse_z_commits(
                        git(repo, "log", "--first-parent", "--reverse", "--diff-merges=first-parent", "-M", "--name-status", "-z", "--format=%x00COMMIT:%H:%ct:%P%x00", f"{oid}..{head}").stdout
                    )
                    if log_commits and log_commits[0][2] and log_commits[0][2][0] == oid:
                        follow_cache[oid] = log_commits
                    else:
                        head_ct = float(git(repo, "show", "-s", "--format=%ct", head).stdout.strip())
                        diff_parsed = _parse_z_commits(git(repo, "diff", "--name-status", "-z", "-M", oid, head).stdout)
                        diff_ops = [op for _, _, _, ops in diff_parsed for op in ops]
                        follow_cache[oid] = [(head, head_ct, [], diff_ops)]
            for orig_path, orig_kind, start_path in tracked:
                final_path, track_oid, track_ct = _follow_to_head(follow_cache[oid], start_path, oid, mts)
                if final_path is None:
                    continue
                if not git_has(repo, head, final_path):
                    missing_paths.setdefault(final_path, orig_path)
                    continue
                fk = _check_kind(final_path)
                if fk and fk[0] == orig_kind:
                    if orig_kind == "live":
                        eff_ts = max(mts, pr_mts.get(track_oid, track_ct)) if track_oid != oid else mts
                        if prev := ch_live.get(fk[1]):
                            ch_live[fk[1]] = (max(prev[0], eff_ts), track_oid if is_anc(repo, prev[1], track_oid) else prev[1])
                        else:
                            ch_live[fk[1]] = (eff_ts, track_oid)
                    else:
                        ch_mock.add(fk[1])
                else:
                    escaped.setdefault(final_path, orig_path)
    if not ui_t and not ch_live and not ch_mock and not escaped and not missing_paths:
        ok.append("本次未改界面源码或浏览器检查脚本，按适用范围免界面浏览器核验")
    else:
        for final_path, orig_path in sorted(escaped.items()):
            miss.append(f"浏览器检查脚本 {orig_path} 已改名移出检查路径为 {final_path}（不可借改名跳过登记检查）")
        for final_path, orig_path in sorted(missing_paths.items()):
            miss.append(f"浏览器检查脚本 {orig_path} 追踪路径 {final_path} 在 {head[:12]} 中不存在（未见删除记录）")
        d_rows = [(p[0], set(re.findall(r"#(\d+)", p[1])), (m.group(1) if (m := re.search(r"scripts/night-sandbox/(p-[\w.-]+\.mjs)\b", p[2])) else "")) for raw in (git_show(repo, head, "scripts/acceptance-daily.txt") or "").splitlines() if len(p := [x.strip() for x in raw.strip().split("·", 2)]) == 3 and not p[0].startswith("#")]
        ci_specs, ci_scripts = required_ci_entries(git_show(repo, head, ".github/workflows/ci.yml", required=True) or "")
        d_names, targets = {r[0] for r in d_rows}, {}
        for spec in sorted(ch_mock):
            (ok if spec in ci_specs else miss).append(f"mock 浏览器检查 {spec}.spec.ts {'已接入' if spec in ci_specs else '未接入'}必过 CI")
        for name, (mts, oid) in ch_live.items():
            sc = f"{name}.mjs"
            (ok.append(f"浏览器检查 {sc} 已接入必过 CI") if sc in ci_scripts else targets.__setitem__(name, (mts, oid, sc)) if name in d_names else miss.append(f"浏览器检查 {sc} 未登记在 scripts/acceptance-daily.txt 或必过 CI"))
        if ui_t:
            uts, uoid = max(ui_t, key=lambda x: x[0])
            c_daily = [r for r in d_rows if card_num and card_num in r[1]]
            if not c_daily and not targets and not any(s in ci_specs for s in ch_mock) and not any(f"{n}.mjs" in ci_scripts for n in ch_live):
                miss.append(f"界面改动未登记浏览器检查：#{card_num or '?'} 不在每日清单或必过 CI")
            for n, _, sc in (own if (own := [r for r in c_daily if r[1] == {card_num}]) or targets else c_daily):
                targets.setdefault(n, (uts, uoid, sc))
            targets = {n: (max(cut, uts), uoid if is_anc(repo, o, uoid) else o, sc) for n, (cut, o, sc) in targets.items()}
        for name, (cut, oid, sc) in sorted(targets.items()):
            p = comment_ok(cmts, cut, (name, sc)) or daily_ok(repo, ddir, name, oid)
            (ok if p else miss).append(f"浏览器检查 {name} {'已登记且有合入后通过证据' if p else '缺合入后现网通过证据'}")
    gates = git_show(repo, head, ".ap-gates")
    if gates is None:
        gates = git_show(repo, head, "AGENTS.md", required=True) or ""
    for sc in non_smoke_e2e(gates, body):
        (ok if (p := comment_ok(cmts, latest, (sc,), e2e=True)) else miss).append(f"非冒烟 E2E {sc} {'有合入后通过证据' if p else '缺合入后通过证据'}")
    print("\n".join([*(f"  ✓ {x}" for x in ok), *(f"  ✗ {x}" for x in miss)]))
    return (print(f"自检未过（缺 {len(miss)} 项）：{'；'.join(miss)}") or 1) if miss else (print("自检通过：仅允许进入独立验收，不签 PASS") or 0)


if __name__ == "__main__":
    try:
        sys.exit(run_precheck())
    except ReadError as exc:
        sys.exit(print(f"自检读取失败：{exc}", file=sys.stderr) or 2)
