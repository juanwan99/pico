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
BAD_RE = re.compile(r"红|不过|没过|未过|没通过|未通过|不通过|失败|\bFAIL\b|未执行|没跑|未跑")
PASS_RE = re.compile(r"\bPASS\b|通过", re.IGNORECASE)


class ReadError(RuntimeError):
    """Metadata or running-version read/parse error."""


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)
    if check and p.returncode:
        raise ReadError(f"git {' '.join(args[:3])} 失败：{p.stderr.strip()[-200:]}")
    return p


def git_show(repo: str, spec: str) -> str | None:
    return None if git(repo, "cat-file", "-e", spec, check=False).returncode else git(repo, "show", spec).stdout


def is_anc(repo: str, anc: str, desc: str) -> bool:
    return not git(repo, "cat-file", "-e", f"{desc}^{{commit}}", check=False).returncode and not git(repo, "merge-base", "--is-ancestor", anc, desc, check=False).returncode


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


def required_ci_text(ci_yaml: str) -> str:
    blocks = {m.group(1): m.group(0) for m in re.finditer(r"(?ms)^  ([\w-]+):\n.*?(?=^  [\w-]+:|\Z)", ci_yaml)}
    want = {"product-ui-tests", "product-ui-librechat-shell"}
    if m := re.search(r"needs:\s*(?:\[([^\]]+)\]|((?:\n\s+-\s+[\w-]+)+))", blocks.get("product-ui-tests", "")):
        want.update(re.findall(r"[\w-]+", m.group(1) or m.group(2)))
    return "\n".join(blocks.get(n, "") for n in want)


def comment_ok(cmts: list[tuple[float, str]], cut: float, needles: tuple[str, ...], e2e: bool = False) -> bool:
    for ts, body in cmts:
        if ts < cut or "## 不过清单" in body or "不过 · " in body:
            continue
        for line in body.splitlines():
            if any(n and n in line for n in needles) and (not e2e or "E2E" in line):
                parts = re.split(r"→|->", re.sub(r"~~.*?~~", " ", line), maxsplit=1)
                target = parts[1] if len(parts) == 2 else ("" if e2e else parts[0])
                if PASS_RE.search(target) and not BAD_RE.search(target):
                    return True
    return False


def daily_ok(repo: str, ddir: str | None, name: str, oid: str) -> bool:
    for summary in sorted(Path(ddir).glob("*-daily/summary.txt"), reverse=True) if ddir else []:
        try:
            text = summary.read_text("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ReadError(f"读取每日整跑汇总失败：{summary.name}（{exc}）") from exc
        if (foot := re.search(r"(?m)^acceptance\s+\d+/\d+\s+(?:PASS|FAIL)\s+·\s+([0-9a-f]{40})\s*$", text)) and is_anc(repo, oid, foot.group(1)) and re.search(rf"(?m)^PASS\s+{re.escape(name)}\s+·", text):
            return True
    return False


def non_smoke_e2e(agents: str, body: str) -> list[str]:
    reg = {k: os.path.basename(m.group(0)) for k, cmd in re.findall(r"(?m)^(E2E-[A-Z0-9_-]+):[ \t]*(.+)$", agents) if k not in {"E2E-PATHS", "E2E-SMOKE"} and (m := SCRIPT_RE.search(cmd))}
    e2e_re, depth, want = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?E2E\b[^:：\n]{0,20}[:：]"), None, []
    for line in body.splitlines():
        if h := re.match(r"(#{1,6})\s", line):
            lvl = len(h.group(1))
            depth = lvl if "E2E" in line else (None if depth and lvl <= depth else depth)
        if (depth is None and not e2e_re.match(line)) or re.search(r"不命中|无需|免跑|不涉及|无（", line):
            continue
        for k, sc in reg.items():
            if sc not in want and (sc in line or re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", line)):
                want.append(sc)
        for hit in SCRIPT_RE.findall(line):
            if (b := os.path.basename(hit)) != "e2e-smoke.sh" and not b.startswith("p-") and b not in want:
                want.append(b)
    return want


def run_precheck() -> int:
    repo, head = os.environ.get("ACCEPT_PRECHECK_GIT_DIR", "."), os.environ.get("AP_ACCEPT_HEAD", "").strip()
    ddir = os.environ.get("ACCEPT_PRECHECK_DAILY_DIR")
    if not SHA_RE.fullmatch(head):
        raise ReadError(f"AP_ACCEPT_HEAD 缺失或非法：{head!r}")
    if ddir and not Path(ddir).is_dir():
        raise ReadError(f"每日整跑目录不存在：{ddir}")
    try:
        prs = json.loads(Path(os.environ["AP_ACCEPT_PRS"]).read_text("utf-8"))
        card_md = Path(os.environ["AP_ACCEPT_CARD_MD"]).read_text("utf-8")
    except (KeyError, OSError, ValueError) as exc:
        raise ReadError(f"读取 PR 或卡面文件失败：{exc}") from exc
    if not isinstance(prs, list) or not prs:
        return print("自检未过（缺 1 项）：AP_ACCEPT_PRS 为空，缺少已合入 PR") or 1
    head_md, _, rest = card_md.partition("\n## 卡上评论（新的在后")
    body = head_md.split("\n", 1)[1] if "\n" in head_md else ""
    ms = list(re.finditer(r"(?m)^### (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", rest))
    cmts = [(utc_ts(m.group(1)), rest[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(rest)]) for i, m in enumerate(ms)]
    mc = re.search(r"(\d+)$", os.environ.get("AP_ACCEPT_CARD", "")) or re.search(r"#(\d+)", card_md[:80])
    card_num, ok, miss, live = (mc.group(1) if mc else ""), [], [], read_tip()
    has_live = is_anc(repo, head, live)
    (ok if has_live else miss).append(f"运行版本 {live[:12]} {'包含' if has_live else '不包含'}合入提交 {head[:12]}")
    ui_re, test_re = re.compile(r"^apps/librechat/(?:client/src|api/server)/"), re.compile(r"(?:/__tests__/|\.(?:spec|test)\.[^/]+$|^apps/librechat/e2e/)")
    live_re, mock_re = re.compile(r"^scripts/night-sandbox/(p-[^/]+)\.mjs$"), re.compile(r"^apps/librechat/e2e/specs/mock/([^/]+)\.spec\.ts$")
    ui_t, ch_live, ch_mock, latest = [], {}, set(), 0.0
    for pr in prs:
        try:
            oid, mts = pr["mergeCommit"]["oid"], utc_ts(pr["mergedAt"])
        except (KeyError, TypeError) as exc:
            raise ReadError(f"PR 记录缺字段：{exc}") from exc
        if not is_anc(repo, oid, head):
            miss.append(f"合入版本 {head[:12]} 不包含 PR 提交 {oid[:12]}")
            continue
        latest = max(latest, mts)
        for path in git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", "--root", "-M", "--diff-filter=AMR", oid).stdout.splitlines():
            if ui_re.match(path) and not test_re.search(path):
                ui_t.append((mts, oid))
            if (ml := live_re.match(path)) and not path.endswith(".test.mjs") and git_show(repo, f"{head}:{path}") is not None and (ml.group(1) not in ch_live or mts > ch_live[ml.group(1)][0]):
                ch_live[ml.group(1)] = (mts, oid)
            if (mm := mock_re.match(path)) and git_show(repo, f"{head}:{path}") is not None:
                ch_mock.add(mm.group(1))
    d_rows = [(p[0], set(re.findall(r"#(\d+)", p[1])), (m.group(1) if (m := re.search(r"scripts/night-sandbox/(p-[\w.-]+\.mjs)\b", p[2])) else ""))
              for raw in (git_show(repo, f"{head}:scripts/acceptance-daily.txt") or "").splitlines()
              if len(p := [x.strip() for x in raw.strip().split("·", 2)]) == 3 and not p[0].startswith("#")]
    ci_req, d_map = required_ci_text(git_show(repo, f"{head}:.github/workflows/ci.yml") or ""), {r[0]: r for r in d_rows}
    if not ui_t and not ch_live and not ch_mock:
        ok.append("本次未改界面源码或浏览器检查脚本，按适用范围免界面浏览器核验")
    else:
        targets: dict[str, tuple[float, str, str]] = {}
        for spec in sorted(ch_mock):
            (ok if spec in ci_req else miss).append(f"mock 浏览器检查 {spec}.spec.ts {'已接入' if spec in ci_req else '未接入'}必过 CI")
        for name, (mts, oid) in ch_live.items():
            sc = f"{name}.mjs"
            if sc in ci_req:
                ok.append(f"浏览器检查 {sc} 已接入必过 CI")
            elif name in d_map:
                targets[name] = (mts, oid, sc)
            else:
                miss.append(f"浏览器检查 {sc} 未登记在 scripts/acceptance-daily.txt 或必过 CI")
        if ui_t:
            uts, uoid = max(ui_t, key=lambda x: x[0])
            c_daily = [r for r in d_rows if card_num and card_num in r[1]]
            ci_hit = any(s in ci_req for s in ch_mock) or any(f"{n}.mjs" in ci_req for n in ch_live)
            if not c_daily and not ci_hit:
                miss.append(f"界面改动未登记浏览器检查：#{card_num or '?'} 不在每日清单或必过 CI")
            for name in list(targets):
                if uts > targets[name][0]:
                    targets[name] = (uts, uoid, targets[name][2])
            if c_daily and not targets and not ci_hit:
                p = any(comment_ok(cmts, uts, (n, sc)) or daily_ok(repo, ddir, n, uoid) for n, _, sc in c_daily)
                (ok if p else miss).append(f"界面改动对应的每日浏览器检查（#{card_num}）{'已有合入后通过证据' if p else '缺合入后现网通过证据'}")
        for name, (cut, oid, sc) in sorted(targets.items()):
            p = comment_ok(cmts, cut, (name, sc)) or daily_ok(repo, ddir, name, oid)
            (ok if p else miss).append(f"浏览器检查 {name} {'已登记且有合入后通过证据' if p else '缺合入后现网通过证据'}")
    for sc in non_smoke_e2e(git_show(repo, f"{head}:AGENTS.md") or "", body):
        p = comment_ok(cmts, latest, (sc,), e2e=True)
        (ok if p else miss).append(f"非冒烟 E2E {sc} {'有合入后通过证据' if p else '缺合入后通过证据'}")
    print("\n".join([*(f"  ✓ {x}" for x in ok), *(f"  ✗ {x}" for x in miss)]))
    if miss:
        return print(f"自检未过（缺 {len(miss)} 项）：{'；'.join(miss)}") or 1
    return print("自检通过：仅允许进入独立验收，不签 PASS") or 0


if __name__ == "__main__":
    try:
        sys.exit(run_precheck())
    except ReadError as exc:
        print(f"自检读取失败：{exc}", file=sys.stderr)
        sys.exit(2)
