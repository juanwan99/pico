#!/usr/bin/env python3
"""Select CI jobs for pico PRs by changed paths (pico#1857). Unknown/error => run all."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

KEYS = ("python", "replay", "ui_suite", "workbench_continue", "browser_extension")
ALL_TRUE = {k: True for k in KEYS}
PATH_REF_RE = re.compile(r"(?:apps/librechat|docs)/[A-Za-z0-9_./-]+")
DOCS_JOIN_RE = re.compile(r'/\s*["\']docs["\']((?:\s*/\s*["\'][A-Za-z0-9_.-]+["\'])+)')
LIBRECHAT_JOIN_RE = re.compile(r'/\s*["\']apps["\']\s*/\s*["\']librechat["\']((?:\s*/\s*["\'][A-Za-z0-9_.-]+["\'])+)')
ROOT_MD_RE = re.compile(r'["\']([A-Za-z0-9_.-]+\.md)["\']')
REPLAY_EXTRA = frozenset({"scripts/pico-fault-upstream.py", "tests/conftest.py", "testdata/deep-eval/checkers.py", "testdata/deep-eval/checkers_rest.py"})
CONTINUE_SCRIPTS = frozenset({"scripts/night-sandbox/p-workbench-continue-local.mjs", "scripts/night-sandbox/p-workbench-ui-live.mjs"})
DOC_FILES = frozenset({"apps/README.md", "apps/librechat/UPSTREAM.md", "apps/browser-extension/README.md", "scripts/acceptance-daily.txt"})


def python_guarded(repo: Path) -> frozenset[str] | None:
    if not (tests_dir := repo / "tests").is_dir():
        return None
    root_mds, refs = {p.name for p in repo.glob("*.md")}, set()
    for p in tests_dir.rglob("*.py"):
        if p.name == "test_ci_paths.py":
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        refs.update(r.rstrip("/") for r in PATH_REF_RE.findall(text))
        refs.update("docs/" + "/".join(re.findall(r'["\']([A-Za-z0-9_.-]+)["\']', m.group(1))) for m in DOCS_JOIN_RE.finditer(text))
        refs.update("apps/librechat/" + "/".join(re.findall(r'["\']([A-Za-z0-9_.-]+)["\']', m.group(1))) for m in LIBRECHAT_JOIN_RE.finditer(text))
        refs.update(m for m in ROOT_MD_RE.findall(text) if m in root_mds)
    return frozenset(refs)


def _is_guarded(path: str, guarded: frozenset[str]) -> bool:
    return path in guarded or any(path.startswith(f"{g}/") for g in guarded)


def classify_path(path: str, guarded: frozenset[str]) -> set[str]:
    if path in {"scripts/ci-paths.py", "scripts/ci-cache.py"}:
        return set(KEYS)
    if (path.startswith("docs/") or "/" not in path) and (path.startswith("docs/contracts/") or _is_guarded(path, guarded)):
        return {"python"}
    if path.startswith("docs/") or path in DOC_FILES or (
        path.endswith("/README.md") and path.startswith(("services/", "packages/"))
    ):
        return set()
    if path in REPLAY_EXTRA or path.startswith(("tests/replay/", "testdata/replay/")):
        return {"python", "replay"}
    if path == "scripts/night-sandbox/lib.mjs":
        return {"python", "workbench_continue"}
    if path in CONTINUE_SCRIPTS:
        return {"workbench_continue"}
    if path.startswith("scripts/night-sandbox/p-workbench-") and path.endswith(("-live.mjs", ".test.mjs")):
        return set()
    if path.startswith("scripts/night-sandbox/"):
        return {"python", "workbench_continue"} if path.endswith(".py") else {"workbench_continue"}
    if (path.startswith("scripts/") and path.endswith((".py", ".sh"))) or path.startswith(("tests/", "testdata/")):
        return {"python"}
    if path.startswith(("services/api/", "services/orchestrator/", "services/true_pi_bridge/")):
        return {"python", "replay", "workbench_continue"}
    # packages/ is imported by services/api/app/exam_super_import.py; python+replay both boot app.main:app
    if path.startswith(("services/sandbox_worker/", "services/pi_runner/", "services/pi_workspace/", "packages/")):
        return {"python", "replay"}
    if path.startswith("apps/librechat/"):
        if _is_guarded(path, guarded) or path.startswith(("apps/librechat/Dockerfile", "apps/librechat/skill/")):
            return {"python", "ui_suite", "workbench_continue"}
        name = path.rsplit("/", 1)[-1]
        is_test = path.startswith("apps/librechat/e2e/") or "/__tests__/" in path or ".spec." in name or ".test." in name
        return {"ui_suite"} if is_test else {"ui_suite", "workbench_continue"}
    return {"browser_extension"} if path.startswith("apps/browser-extension/") else set(KEYS)


def parse_name_status(raw: str) -> list[str]:
    return [p for line in raw.splitlines() for parts in [[x for x in line.split("\t") if x]]
            if len(parts) >= 2 for p in (parts[1:3] if parts[0][:1] in {"R", "C"} and len(parts) >= 3 else parts[1:2])]


def classify_paths(paths: list[str], guarded: frozenset[str] | None) -> dict[str, bool]:
    if not paths or guarded is None:
        return dict(ALL_TRUE)
    selected = set().union(*(classify_path(p, guarded) for p in paths))
    return {k: k in selected for k in KEYS}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def diff_paths(repo: Path, base: str | None, head: str) -> list[str] | None:
    if not repo.is_dir():
        return None
    if base is None:
        toks = _git(repo, "rev-list", "--parents", "-n", "1", head).stdout.strip().split()
        if len(toks) < 3:
            return None
        base = toks[1]
    d = _git(repo, "-c", "core.quotepath=false", "diff", "--name-status", "-M", base, head)
    return parse_name_status(d.stdout) if d.returncode == 0 else None


def select_jobs(event: str, repo: Path, base: str | None, head: str, stdin_raw: str | None = None) -> dict[str, bool]:
    if event != "pull_request":
        return dict(ALL_TRUE)
    paths = parse_name_status(stdin_raw) if stdin_raw is not None else diff_paths(repo, base, head)
    return dict(ALL_TRUE) if paths is None else classify_paths(paths, python_guarded(repo))


def _pick(*on: str) -> dict[str, bool]:
    return {k: k in on for k in KEYS}


def self_test(repo: Path) -> int:
    guarded = python_guarded(repo)
    if guarded is None:
        print("FAIL: tests/ missing", file=sys.stderr)
        return 1
    synth = [
        ("docs", "M\tdocs/NEW.md\n", _pick()), ("contracts", "M\tdocs/contracts/tools.md\n", _pick("python")),
        ("rename-in", "R100\tdocs/a.md\tservices/api/app/x.py\n", _pick("python", "replay", "workbench_continue")),
        ("delete-ext", "D\tapps/browser-extension/src/x.ts\n", _pick("browser_extension")),
        ("mixed", "A\tapps/librechat/client/src/A.tsx\nM\tapps/browser-extension/a.ts\n", _pick("ui_suite", "workbench_continue", "browser_extension")),
        ("unknown-root", "A\tNEW-ROOT.cfg\n", ALL_TRUE), ("workflow", "M\t.github/workflows/ci.yml\n", ALL_TRUE),
        ("deps", "M\trequirements-dev.txt\n", ALL_TRUE), ("empty", "", ALL_TRUE),
        ("common-ci-paths", "M\tscripts/ci-paths.py\n", ALL_TRUE),
        ("common-lib-mjs", "M\tscripts/night-sandbox/lib.mjs\n", _pick("python", "workbench_continue")),
        ("common-fault-upstream", "M\tscripts/pico-fault-upstream.py\n", _pick("python", "replay")),
        ("common-deep-eval-browser", "M\tscripts/pico_deep_eval_browser.mjs\n", ALL_TRUE),
        ("common-prod-update", "M\tscripts/prod-update.sh\n", _pick("python")),
        ("common-e2e-smoke", "M\tscripts/e2e-smoke.sh\n", _pick("python")),
    ]
    real = [
        ("f714d957", _pick()), ("46eda02e", _pick("python")), ("4ba10c7f", _pick("ui_suite")), ("2cefd638", _pick("ui_suite", "workbench_continue")),
        ("62ee0d92", _pick("python")), ("d9c574a7", _pick("python", "replay")), ("47a2acd0", _pick("python", "replay", "workbench_continue")),
        ("852e9a64", _pick("python", "ui_suite", "workbench_continue")), ("039688e4", _pick("browser_extension")),
        ("fdb45fc1", _pick("python", "browser_extension")), ("faf500bb", ALL_TRUE), ("0c8a348b", ALL_TRUE),
        ("9afe8d5c", _pick("python")), ("902972e7", _pick("python")), ("5be7d47a", _pick("python", "workbench_continue")),
        ("f8659b0a", _pick("python", "replay")), ("24ad3a4e", ALL_TRUE), ("efd0ec7d", ALL_TRUE),
    ]
    for name, raw, want in synth:
        if (got := classify_paths(parse_name_status(raw), guarded)) != want:
            print(f"FAIL synth {name}: got={got} want={want}", file=sys.stderr)
            return 1
    no_diff = [
        ("bad-base", repo, "0" * 40, "HEAD"),
        ("missing-repo", repo / "__missing_repo_for_selftest__", "HEAD~1", "HEAD"),
        ("bad-merge-head", repo, None, "0" * 40),
    ]
    if not _git(repo, "cat-file", "-e", "f714d957").returncode:
        no_diff.append(("single-parent-head", repo, None, "f714d957"))
    for name, rpath, base, head in no_diff:
        if diff_paths(rpath, base, head) is not None or select_jobs("pull_request", rpath, base, head) != ALL_TRUE:
            print(f"FAIL no-diff {name}", file=sys.stderr)
            return 1
    checked = 0
    for sha, want in real:
        if _git(repo, "cat-file", "-e", f"{sha}^1").returncode:
            continue
        if (got := classify_paths(diff_paths(repo, f"{sha}^1", sha) or [], guarded)) != want:
            print(f"FAIL real {sha}: got={got} want={want}", file=sys.stderr)
            return 1
        checked += 1
    if _git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() != "true" and checked != len(real):
        print(f"FAIL real coverage: checked={checked} want={len(real)}", file=sys.stderr)
        return 1
    print(f"self-test PASS: synth={len(synth)} real={checked} no_diff={len(no_diff)} guarded={len(guarded)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    for f, k in (("--event", {"default": "pull_request"}), ("--repo", {"default": "."}), ("--base", {"default": None}), ("--head", {"default": "HEAD"}), ("--from-stdin", {"action": "store_true"}), ("--github-output", {"default": None}), ("--self-test", {"action": "store_true"})):
        ap.add_argument(f, **k)
    ns = ap.parse_args()
    repo = Path(ns.repo)
    if ns.self_test:
        return self_test(repo)
    stdin_raw = sys.stdin.read() if ns.event == "pull_request" and ns.from_stdin else None
    res = select_jobs(ns.event, repo, ns.base, ns.head, stdin_raw)
    if ns.github_output:
        with Path(ns.github_output).open("a", encoding="utf-8") as fh:
            fh.writelines(f"{k}={'true' if res[k] else 'false'}\n" for k in KEYS)
    print(json.dumps(res, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
