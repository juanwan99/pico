#!/usr/bin/env bash
# Production update bootstrap. Fetch + checkout a main SHA, then exec the
# impl from that tree. Deploy behavior must not live here: bash keeps the
# old inode open across `git checkout`, so a monolith cannot apply its own
# changes in the same run.
# Usage: PICO_DEPLOY_SHA=<full-40-char-main-sha> bash /opt/pico/scripts/prod-update.sh
set -euo pipefail

ROOT="${PICO_ROOT:-/opt/pico}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.host.yml}"
DEPLOY_SHA="${PICO_DEPLOY_SHA:-}"
export PICO_DEPLOY_LATEST=0
export PICO_MAIN_SHA=""

if [[ ${1:-} != --latest && ! "$DEPLOY_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "[pico] BLOCKED: PICO_DEPLOY_SHA must be a full 40-character commit SHA" >&2
  exit 2
fi

try_nonimage_fastpath() {
  [ -d "$ROOT" ] || return 99
  local fp_py probe_out base_sha health_sha proof_lock st="" rc=0
  if ! st="$(git -C "$ROOT" status --porcelain --untracked-files=normal)"; then return 2; fi
  if [ -n "$st" ]; then
    echo "[pico] BLOCKED: production worktree has local changes; inspect them before deploy" >&2
    git -C "$ROOT" status --short >&2; return 2
  fi
  fp_py="$(mktemp)"
  cat >"$fp_py" <<'PY'
import json, os, re, subprocess, sys, tempfile
from pathlib import Path
SHA_RE, CI_RE = re.compile(r"^[0-9a-f]{40}$"), re.compile(r"^scripts/ci-[A-Za-z0-9_.-]+\.py$")
ok = lambda v: isinstance(v, str) and bool(SHA_RE.fullmatch(v))
run = lambda cmd, cwd=None, text=True: subprocess.run(cmd, cwd=cwd, capture_output=True, text=text, check=False)
def skip(m): print(f"[pico] fastpath skip: {m}", file=sys.stderr); raise SystemExit(99)
def rjson(p, lim=None):
    try:
        if lim and (not p.is_file() or not (0 < p.stat().st_size <= lim)): return None
        d = json.loads(p.read_text(encoding="utf-8")); return d if isinstance(d, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        print(f"[pico] fastpath read {p.name}: {e}", file=sys.stderr); return None
def awrite(p, data, pfx):
    p.parent.mkdir(parents=True, exist_ok=True); fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=pfx)
    try:
        with os.fdopen(fd, "wb") as f: f.write(data); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp, 0o644); os.replace(tmp, p)
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
def allowed(p):
    return bool(p and not p.startswith("/") and "\\" not in p and not any(s in ("", ".", "..") for s in p.split("/"))) and (
        p.startswith(("docs/", ".github/", "tests/", "scripts/night-sandbox/"))
        or p in ("scripts/acceptance-daily.txt", "scripts/accept-precheck.py", "scripts/catch_guard.py") or bool(CI_RE.fullmatch(p)))
def run_smoke(root, tgt):
    sm = root / "scripts/e2e-smoke.sh"
    return sm.is_file() and subprocess.run(["bash", str(sm), "--prod"], env={**os.environ, "PICO_SMOKE_EXPECT_SHA": tgt}, check=False).returncode == 0
def fail_smoke(tgt, prev, note):
    hint = f"PICO_DEPLOY_SHA={prev}" if ok(prev) and prev != tgt else "PICO_DEPLOY_SHA=<previous-main-sha>"
    print(f"[pico] FATAL: e2e smoke failed in non-image fastpath — {note}\n[pico] rollback: {hint} bash /opt/pico/scripts/prod-update.sh", file=sys.stderr); raise SystemExit(16)
mode, root = sys.argv[1], Path(sys.argv[2])
proof_p = Path(os.environ.get("PICO_RELEASE_PROOF") or (root / "data/pico-release/proof.json"))
marker_p = Path(os.environ.get("PICO_DEPLOY_MARKER") or (root / "data/pico-release/last-deploy.json"))
if mode == "probe":
    ps = run(["docker", "compose", "-f", sys.argv[3], "ps", "--quiet", "pico-api"], cwd=root)
    cids = [ln.strip() for ln in (ps.stdout or "").splitlines() if ln.strip()]
    if ps.returncode != 0 or len(cids) != 1: skip(f"running pico-api count={len(cids)}")
    ins = run(["docker", "inspect", cids[0], "--format", "{{json .}}"])
    try: obj = json.loads(ins.stdout or "") if ins.returncode == 0 else None
    except json.JSONDecodeError as e: skip(f"inspect json: {e}")
    if not isinstance(obj, dict): skip("docker inspect failed")
    running, envs, mounts = (obj.get("State") or {}).get("Running"), (obj.get("Config") or {}).get("Env"), obj.get("Mounts")
    emap = dict(e.split("=", 1) for e in (envs or []) if isinstance(e, str) and "=" in e)
    bsha, exp_dir = emap.get("PICO_GIT_SHA", ""), os.path.realpath(str(proof_p.parent))
    if running is not True or not ok(bsha) or emap.get("PICO_RELEASE_PROOF_PATH") != "/run/pico-release/proof.json": skip("container env/state")
    if not any(isinstance(m, dict) and m.get("Destination") == "/run/pico-release" and m.get("Source") and os.path.realpath(str(m["Source"])) == exp_dir for m in (mounts or [])): skip("container mount")
    api, pub = os.environ.get("PICO_SMOKE_API") or "http://127.0.0.1:18765", os.environ.get("PICO_SMOKE_PUBLIC") or "https://pico.aivia.asia"
    proxy = os.environ["PICO_SMOKE_TIP_PROXY"] if "PICO_SMOKE_TIP_PROXY" in os.environ else "http://127.0.0.1:7893"
    with tempfile.TemporaryDirectory() as td:
        hf, tf = Path(td) / "h", Path(td) / "t"
        hc = run(["curl", "-sS", "-o", str(hf), "-w", "%{http_code}", "--max-time", "5", f"{api}/health"])
        tc = run(["curl", "-sS", "-o", str(tf), "-w", "%{http_code}", "--max-time", "10"] + (["-x", proxy] if proxy else []) + [f"{pub}/api/pico/tip"])
        if hc.returncode != 0 or tc.returncode != 0 or hc.stdout.strip() != "200" or tc.stdout.strip() != "200": skip("live probe http")
        h, t = rjson(hf), rjson(tf)
    mk, hsha = rjson(marker_p), (h.get("git_sha") if h else None)
    if not (h and h.get("ok") is True and h.get("service") == "pico-api" and ok(hsha) and h.get("revision") == hsha and t and t.get("ok") is True and t.get("git_sha") == hsha and t.get("revision") == hsha and mk and mk.get("sha") == hsha): skip("live mismatch")
    if hsha != bsha:
        cur = rjson(proof_p, 4096)
        if not (cur and cur.get("base_sha") == bsha and cur.get("release_sha") == hsha): skip("existing proof mismatch")
    print(f"{bsha} {hsha}"); raise SystemExit(0)
bsha, hsha = sys.argv[3], sys.argv[4]
specs = (run(["git", "config", "--get-all", "remote.origin.fetch"], cwd=root).stdout or "").splitlines()
if not any(s.lstrip("+") in ("refs/heads/main:refs/remotes/origin/main", "refs/heads/*:refs/remotes/origin/*") for s in specs): skip("origin fetch refspec")
if run(["git", "fetch", "--no-write-fetch-head", "origin", "refs/heads/main:refs/pico-release/origin-main"], cwd=root).returncode != 0: skip("git fetch failed")
rev = run(["git", "rev-parse", "--verify", "refs/pico-release/origin-main^{commit}"], cwd=root); tgt = (rev.stdout or "").strip()
if rev.returncode != 0 or not ok(tgt): skip("invalid target sha")
anc = lambda a, b: run(["git", "merge-base", "--is-ancestor", a, b], cwd=root).returncode == 0
if not (anc(bsha, tgt) and anc(hsha, tgt)): skip("non-monotonic target")
try: orig = proof_p.read_bytes() if proof_p.is_file() else None
except OSError as e: skip(f"read proof: {e}")
cur, mk = (rjson(proof_p, 4096) if orig is not None else None), (rjson(marker_p) or {})
cur_rel = cur.get("release_sha") if (cur and cur.get("base_sha") == bsha and ok(cur.get("release_sha"))) else None
if cur_rel and not anc(cur_rel, tgt): skip("proof ahead of target")
if mk.get("sha") != (cur_rel or bsha) or (run(["git", "rev-parse", "HEAD"], cwd=root).stdout or "").strip() not in (bsha, hsha): skip("state changed under lock")
if tgt == hsha or (cur_rel == tgt and mk.get("sha") == tgt):
    if not run_smoke(root, tgt): fail_smoke(tgt, mk.get("prev_sha", ""), "live state unchanged")
    print(f"[pico] e2e smoke ok\n[pico] done — non-image fastpath already live at {tgt}"); raise SystemExit(0)
diff = run(["git", "diff", "--name-status", "-z", "-M", bsha, tgt], cwd=root, text=False)
if diff.returncode != 0: skip("git diff failed")
toks = diff.stdout.split(b"\x00"); (toks.pop() if toks and toks[-1] == b"" else None); paths, i = [], 0
try:
    while i < len(toks):
        st = toks[i].decode("utf-8"); i += 1
        if st in ("A", "M", "D", "T") and i < len(toks): paths.append(toks[i].decode("utf-8")); i += 1
        elif st[:1] in ("R", "C") and (len(st) == 1 or st[1:].isdigit()) and i + 1 < len(toks): paths.extend([toks[i].decode("utf-8"), toks[i + 1].decode("utf-8")]); i += 2
        else: skip(f"unsupported diff status {st!r}")
except UnicodeDecodeError: skip("non-utf8 path")
if not paths or not all(allowed(p) for p in paths): skip("non-whitelisted path")
try: awrite(proof_p, json.dumps({"base_sha": bsha, "release_sha": tgt}, sort_keys=True).encode("utf-8"), ".proof.")
except OSError as e: print(f"[pico] FATAL: failed to write release proof: {e}", file=sys.stderr); raise SystemExit(18)
prev = next((c for c in (mk.get("sha"), mk.get("prev_sha"), bsha) if ok(c) and c != tgt), "")
if not run_smoke(root, tgt):
    note = "restored prior release proof"
    try:
        if orig is not None: awrite(proof_p, orig, ".proof.")
        elif proof_p.exists(): proof_p.unlink()
    except OSError as e: note = f"failed to restore release proof: {e}"
    fail_smoke(tgt, prev, note)
try: awrite(marker_p, json.dumps({"sha": tgt, "prev_sha": prev}, sort_keys=True).encode("utf-8"), ".last-deploy.")
except OSError as e: print(f"[pico] FATAL: failed to write deploy marker: {e}", file=sys.stderr); raise SystemExit(18)
print(f"[pico] e2e smoke ok\n[pico] done — non-image fastpath live at {tgt} (base {bsha})")
PY
  probe_out="$(python3 "$fp_py" probe "$ROOT" "$COMPOSE_FILE")" || rc=$?; [ "$rc" -eq 0 ] || { rm -f "$fp_py"; return "$rc"; }
  read -r base_sha health_sha <<<"$probe_out"; proof_lock="${PICO_RELEASE_PROOF_LOCK:-/tmp/pico-release-proof.lock}"; mkdir -p "$(dirname "$proof_lock")"; rc=0
  ( if command -v flock >/dev/null 2>&1; then exec 8>>"$proof_lock"; flock -w "${PICO_RELEASE_PROOF_LOCK_WAIT_S:-300}" 8 || { echo "[pico] fastpath skip: proof lock busy" >&2; exit 99; }; fi
    python3 "$fp_py" apply "$ROOT" "$base_sha" "$health_sha" ) || rc=$?; rm -f "$fp_py"; return "$rc"
}
if [[ ${1:-} == --latest && -z "${PICO_DEPLOY_SHA:-}" ]]; then
  fp_rc=0; try_nonimage_fastpath || fp_rc=$?; case "$fp_rc" in 0) exit 0 ;; 2|16|18) exit "$fp_rc" ;; esac
fi

# Single-flight per host. Two windows deploying at once left half-recreated
# `Created` containers and a compose name conflict (2026-09-13, #994 stage 0).
# fd 9 is inherited by the exec'd impl, so the lock lives until the deploy ends.
holder=
LOCK_FILE="${PICO_DEPLOY_LOCK:-/tmp/pico-prod-update.lock}"
if command -v flock >/dev/null 2>&1; then
  exec 9>>"$LOCK_FILE"
  if ! flock -w 1800 9; then
    echo "[pico] BLOCKED: another prod-update is running on this host" >&2
    echo "[pico] holder: $(cat "$LOCK_FILE" 2>/dev/null || echo unknown)" >&2
    echo "[pico] 已等待发版锁 1800 秒，仍未拿到锁。" >&2
    exit 5
  fi
  holder="user=$(id -un) since=$(date -Is)"
  if [[ ${1:-} == --latest ]]; then DEPLOY_SHA=latest; fi
  echo "pid=$$ sha=$DEPLOY_SHA $holder" >"$LOCK_FILE"
else
  echo "[pico] WARN flock not found — no single-flight guard on this host" >&2
fi

cd "$ROOT"
echo "[pico] update $(hostname) $(date -Is)"
echo "[pico] before: $(git rev-parse HEAD 2>/dev/null || echo none)"
# Rollback hint target for the impl's E2E smoke gate (#1095).
export PICO_PREV_SHA="$(git rev-parse HEAD 2>/dev/null || true)"

# Production checkouts are immutable inputs. Never hide local edits in an automatic stash.
if [ -n "$(git status --porcelain --untracked-files=normal)" ]; then
  echo "[pico] BLOCKED: production worktree has local changes; inspect them before deploy" >&2
  git status --short >&2
  exit 2
fi

print_main_refspec_help() {
  echo "[pico] configured remote.origin.fetch:" >&2
  git config --get-all remote.origin.fetch 2>/dev/null | sed 's/^/[pico]   /' >&2 || true
  echo "[pico] fix: git config --replace-all remote.origin.fetch '+refs/heads/main:refs/remotes/origin/main'" >&2
  echo "[pico] then rerun: git fetch origin main" >&2
}

git fetch origin main
if ! FETCH_SHA="$(git rev-parse --verify 'FETCH_HEAD^{commit}' 2>/dev/null)"; then
  echo "[pico] BLOCKED: fetch completed but FETCH_HEAD is not a commit" >&2
  print_main_refspec_help
  exit 3
fi
if ! MAIN_SHA="$(git rev-parse --verify 'refs/remotes/origin/main^{commit}' 2>/dev/null)"; then
  echo "[pico] BLOCKED: origin/main is missing after fetching main" >&2
  print_main_refspec_help
  exit 3
fi
if [ "$MAIN_SHA" != "$FETCH_SHA" ]; then
  echo "[pico] BLOCKED: origin/main did not advance to the fetched main tip" >&2
  echo "[pico] FETCH_HEAD=$FETCH_SHA" >&2
  echo "[pico] origin/main=$MAIN_SHA" >&2
  print_main_refspec_help
  exit 3
fi

ORIGIN_FETCH_REFSPECS="$(git config --get-all remote.origin.fetch 2>/dev/null || true)"
FETCH_TRACKS_MAIN=0
while IFS= read -r refspec; do
  normalized_refspec="${refspec#+}"
  if [ "$normalized_refspec" = 'refs/heads/main:refs/remotes/origin/main' ] || \
    [ "$normalized_refspec" = 'refs/heads/*:refs/remotes/origin/*' ]; then
    FETCH_TRACKS_MAIN=1
    break
  fi
done <<<"$ORIGIN_FETCH_REFSPECS"
if [ "$FETCH_TRACKS_MAIN" -ne 1 ]; then
  echo "[pico] BLOCKED: remote.origin.fetch does not track main as origin/main" >&2
  print_main_refspec_help
  exit 3
fi

# Automatic releases may have queued behind a newer deployment. Pin only
# after taking the lock and verifying origin/main. Explicit rollback stays pinned.
if [[ ${1:-} == --latest ]]; then
  DEPLOY_SHA="$MAIN_SHA"
  export PICO_DEPLOY_SHA="$DEPLOY_SHA"
  export PICO_DEPLOY_LATEST=1
  export PICO_MAIN_SHA="$MAIN_SHA"
  if [[ -n ${holder:-} ]]; then
    echo "pid=$$ sha=$DEPLOY_SHA $holder" >"$LOCK_FILE"
  fi
fi

if ! git cat-file -e "${DEPLOY_SHA}^{commit}" 2>/dev/null; then
  echo "[pico] BLOCKED: requested SHA is not in this clone after fetching main" >&2
  echo "[pico] requested=$DEPLOY_SHA" >&2
  exit 3
fi
if ! git merge-base --is-ancestor "$DEPLOY_SHA" "$MAIN_SHA"; then
  echo "[pico] BLOCKED: requested SHA is not on origin/main" >&2
  echo "[pico] 旁支不准部。先 squash 合进 origin/main。" >&2
  echo "[pico] requested=$DEPLOY_SHA" >&2
  echo "[pico] origin/main=$MAIN_SHA" >&2
  exit 3
fi
if [ "$DEPLOY_SHA" != "$MAIN_SHA" ]; then
  echo "[pico] NOTE: deploying older main SHA (rollback), not tip" >&2
  echo "[pico] requested=$DEPLOY_SHA origin/main=$MAIN_SHA" >&2
fi

# Detached checkout prevents a server-local branch from becoming a second release source.
git checkout --detach "$DEPLOY_SHA"
CURRENT_SHA="$(git rev-parse HEAD)"
if [ "$CURRENT_SHA" != "$DEPLOY_SHA" ]; then
  echo "[pico] FATAL: checkout mismatch got=$CURRENT_SHA want=$DEPLOY_SHA" >&2
  exit 3
fi
echo "[pico] deploying: $CURRENT_SHA"
git log -1 --oneline

IMPL="$ROOT/scripts/prod-update.impl.sh"
if [ ! -f "$IMPL" ]; then
  echo "[pico] FATAL: $IMPL missing after checkout — this SHA is not a valid deploy tree" >&2
  exit 3
fi
echo "[pico] exec impl from $CURRENT_SHA"
exec bash "$IMPL"
