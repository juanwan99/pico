#!/usr/bin/env bash
# Daily pico backup, local (#1735) or Google Drive (#1270).
#
#   backup-pico.sh run-local    publish a complete, unsplit backup on this host
#   backup-pico.sh drill-local  restore the newest local backup (also accepts --corrupt)
#   backup-pico.sh run     dump, upload, verify sizes, then clean local or keep failed uploads
#   backup-pico.sh drill   pull the newest backup and restore it into throwaway containers
#                          (both drills require --allow-daytime from 06:00 to 22:00 Beijing time)
#                          (--corrupt flips one byte first: proves a bad backup is stopped;
#                           CORRUPT_CAUGHT exits 0 and leaves the real drill status alone)
#   backup-pico.sh watch   alert when the last good backup is older than STALE_HOURS (26)
#
# What goes out (one folder per run, <stamp>/):
#   mongo.archive.gz        LibreChat conversations (mongodump --archive --gzip)
#   pico.db.gz              runs / ledger (sqlite online backup, quick_check before upload)
#   pico-data.tgz           rest of the pico_data volume (sessions, memory; no *.bak* copies)
#   teacher-disks.tgz       teachers' own files
#   librechat-files.tgz     LibreChat uploads + images
#   meili.dump              Meilisearch dump with vectors (a rebuild would re-embed the whole KB)
#   SHA256SUMS
#   COMPLETE                written last (after size check for remote): the drill only picks these
# Never restores onto live. Fails closed: status JSON + mail alert.
set -euo pipefail

REMOTE="${PICO_BACKUP_REMOTE:-gdrive:pico-backup}"
PROXY="${PICO_BACKUP_PROXY:-http://127.0.0.1:7893}"
KEEP_DAYS="${PICO_BACKUP_KEEP_DAYS:-15}"
WORK="${PICO_BACKUP_WORK:-/data/ops/pico-backup-work}"
KEEP_DIR="${PICO_BACKUP_KEEP_DIR:-/data/ops/pico-backup-keep}"
LOCAL_DIR="${PICO_BACKUP_LOCAL_DIR:-$(dirname -- "$WORK")/pico-backup-local}"
LOCAL_KEEP="${PICO_BACKUP_LOCAL_KEEP:-3}"
LOG_DIR="${PICO_BACKUP_LOG_DIR:-$HOME/logs}"
STATUS_JSON="${PICO_BACKUP_STATUS_JSON:-$LOG_DIR/pico-backup-status.json}"
LOCAL_STATUS_JSON="$LOG_DIR/pico-backup-local-status.json"
ALERT_BIN="${PICO_BACKUP_ALERT:-$HOME/scripts/edu-backup-alert.py}"
PICO_ENV="${PICO_BACKUP_ENV:-/opt/pico/.env}"
API="${PICO_BACKUP_API_CONTAINER:-}"
MONGO="${PICO_BACKUP_MONGO_CONTAINER:-pico-mongo-1}"
MEILI="${PICO_BACKUP_MEILI_CONTAINER:-pico-meilisearch-1}"
LIBRECHAT="${PICO_BACKUP_LIBRECHAT_CONTAINER:-pico-librechat-1}"
RCLONE_BIN="${PICO_BACKUP_RCLONE:-rclone}"
RETRY_MAX="${PICO_BACKUP_RETRY_MAX:-6}"
STALE_HOURS="${PICO_BACKUP_STALE_HOURS:-26}"
# The proxy drops a single upload after ~10 min (~250–500 MB at its speed) and
# rclone then restarts the whole file. Parts this size each finish in a couple of minutes.
PART_MB="${PICO_BACKUP_PART_MB:-128}"

umask 077
mkdir -p "$LOG_DIR"

# Report log write errors on exit so set -e cannot interrupt status updates or alerts.
log_rc=0
log() { printf '%s %s\n' "$(date -Iseconds)" "$*" >&2 || log_rc=$?; }

write_status() {
  python3 - "$STATUS_JSON" "$1" "${2:-}" <<'PY'
import datetime, json, os, sys
path, state, msg = sys.argv[1:4]
now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
data = {}
if os.path.isfile(path):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        data = {}
data.update(state=state, updated=now, detail=msg[:400])
data["last_ok" if state == "OK" else "last_fail"] = now
with open(path, "w", encoding="utf-8") as status:
    json.dump(data, status, ensure_ascii=False)
PY
}

fail() {
  local why="$1"
  write_status FAIL "$why" || log "cannot write FAIL to $STATUS_JSON"
  if [[ -f "$ALERT_BIN" ]]; then
    python3 "$ALERT_BIN" --subject "[pico] 备份失败 $(hostname)" \
      --body "pico 每日备份失败：$why。看 $LOG_DIR/pico-backup.log 与 $STATUS_JSON。" >/dev/null 2>&1 || true
  fi
  log "FAIL $why"
  exit 1
}

# pico#1313: GNU tar exits 1 when a file changed while it was read. These are live
# trees, so that is normal and the archive is whole (sha256 after upload and the
# weekly drill still check it). 2 and up is a broken archive.
live_tar() {
  local rc=0
  "$@" || rc=$?
  if [[ "$rc" -eq 1 ]]; then
    log "tar: a file changed while read (archive is complete)"
    return 0
  fi
  return "$rc"
}

rclone_cmd() {
  local n=0
  export https_proxy="$PROXY" http_proxy="$PROXY" HTTPS_PROXY="$PROXY" HTTP_PROXY="$PROXY"
  until "$RCLONE_BIN" --retries 3 --low-level-retries 10 --retries-sleep 20s \
      --contimeout 30s --timeout 300s --stats 0 "$@" 2>"$WORK/rclone.err"; do
    n=$((n + 1))
    [[ "$n" -ge "$RETRY_MAX" ]] && return 1
    log "rclone retry $n/$RETRY_MAX"
    sleep 60
  done
}

nonempty() { [[ -s "$1" ]] || fail "empty $(basename "$1")"; }

meili_key() { grep -E '^MEILI_MASTER_KEY=' "$PICO_ENV" | tail -1 | cut -d= -f2-; }

# Meilisearch dump through its own API, from inside the api container (it reads PICO_MEILI_URL).
dump_meili() {
  local out="$1" key uid
  key="$(meili_key)"
  [[ -n "$key" ]] || fail "MEILI_MASTER_KEY missing"
  # -e K without a value: docker copies it from our env, so the key is not on the command line.
  uid="$(K="$key" docker exec -i -e K "$API" python3 - <<'PY'
import json, os, time, urllib.request
base, key = os.environ.get("PICO_MEILI_URL") or "http://127.0.0.1:7700", os.environ["K"]
def call(method, path):
    req = urllib.request.Request(base + path, method=method, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)
task = call("POST", "/dumps")["taskUid"]
for _ in range(600):
    t = call("GET", f"/tasks/{task}")
    if t["status"] in ("succeeded", "failed", "canceled"):
        break
    time.sleep(2)
if t["status"] != "succeeded":
    raise SystemExit(f"dump {t['status']}")
print(t["details"]["dumpUid"])
PY
)" || fail "meili dump"
  docker exec "$MEILI" cat "/meili_data/dumps/$uid.dump" >"$out" || fail "meili dump copy"
  docker exec "$MEILI" rm -f "/meili_data/dumps/$uid.dump" || true
  nonempty "$out"
}

keep_failed_backup() {
  local dir="$1" stamp="$2"
  mkdir -p "$KEEP_DIR"
  mv -T -- "$dir" "$KEEP_DIR/$stamp"
  log "backup kept at $KEEP_DIR/$stamp"
  find "$KEEP_DIR" -regextype posix-extended -mindepth 1 -maxdepth 1 -type d \
    -regex '.*/20[0-9]{6}T[0-9]{6}[+-][0-9]{4}' -print0 \
    | LC_ALL=C sort -zr | tail -z -n +8 | xargs -0 -r rm -rf --
}

resolve_api_container() {
  if [[ -n "$API" ]]; then
    printf '%s\n' "$API"
    return 0
  fi
  local out line
  out="$(docker ps --filter "label=com.docker.compose.project=pico" \
    --filter "label=com.docker.compose.service=pico-api" --filter "status=running" \
    --format '{{.Names}}')" || return 1
  while IFS= read -r line; do
    if [[ -n "$line" ]]; then
      printf '%s\n' "$line"
      return 0
    fi
  done <<< "$out"
  return 1
}

cmd_run() {
  local stamp dir
  if [[ "$1" == run-local ]]; then
    STATUS_JSON="$LOCAL_STATUS_JSON"
    [[ "$LOCAL_KEEP" =~ ^[1-9][0-9]*$ ]] || fail "PICO_BACKUP_LOCAL_KEEP must be a positive integer"
    # Route unhandled errors (e.g. SHA256SUMS or rename) through fail once, in the parent.
    set -E
    trap '(( BASH_SUBSHELL )) || fail "local backup failed at line $LINENO"' ERR
  fi
  package_backup "$1"
  if [[ "$1" == run-local ]]; then
    publish_local
  else
    upload_backup
  fi
}

# Set the caller's stamp and dir under the shared run lock.
package_backup() {
  local f
  mkdir -p "$WORK" || fail "cannot create $WORK"
  API="$(resolve_api_container)" || fail "no running pico-api container"
  trap 'fail "超时或被停（SIGTERM）"' TERM
  exec 9>"$WORK/run.lock"
  flock -n 9 || fail "another run holds the lock"
  if [[ "$1" == run ]]; then
    curl -sS -o /dev/null --max-time 8 -x "$PROXY" https://www.googleapis.com/ || fail "proxy ${PROXY} cannot reach googleapis"
  fi
  # Packaging-stage failures (no trap yet) and SIGKILL leave a stamp dir in $WORK: drop it (we hold the lock; KEEP_DIR untouched).
  find "$WORK" -mindepth 1 -maxdepth 1 -type d -name '20*' -exec rm -rf {} +
  stamp="$(date +%Y%m%dT%H%M%S%z)"
  dir="$WORK/$stamp"
  if [[ "$1" == run-local ]]; then
    trap "$(printf 'rm -rf -- %q' "$dir")" EXIT
  fi
  mkdir -p "$dir"

  log "mongo"
  docker exec "$MONGO" mongodump --archive --gzip --quiet >"$dir/mongo.archive.gz" || fail "mongodump"
  nonempty "$dir/mongo.archive.gz"

  log "pico.db"
  # Use the compose image directly so an API container replacement can't interrupt the copy.
  # The WAL volume must allow SQLite to create its shared-memory file.
  docker run --rm -i --pull=never --network none --entrypoint python3 \
    --mount type=volume,source=pico_pico_data,target=/data \
    --mount "type=bind,source=$dir,target=/backup" pico-api:v13 - <<'PY' || fail "pico.db backup"
import os
import sqlite3
from contextlib import closing

os.umask(0o077)
snapshot = "/backup/pico.db"
with (
    closing(sqlite3.connect("file:/data/pico.db?mode=ro", uri=True)) as source,
    closing(sqlite3.connect(snapshot)) as target,
):
    source.backup(target)
    check = target.execute("PRAGMA quick_check").fetchone()[0]
    if check != "ok":
        raise SystemExit(f"pico.db quick_check: {check}")

owner = os.stat("/backup")
os.chown(snapshot, owner.st_uid, owner.st_gid)
PY
  gzip -1 "$dir/pico.db" || fail "pico.db gzip"
  nonempty "$dir/pico.db.gz"

  log "pico-data / teacher-disks / librechat files"
  live_tar docker exec "$API" tar -C /app/data --exclude='./pico.db' --exclude='./pico.db-*' \
    --exclude='./*.bak*' -czf - . >"$dir/pico-data.tgz" || fail "pico-data tar"
  live_tar docker exec "$API" tar -C /var/lib/pico/teacher-disks -czf - . >"$dir/teacher-disks.tgz" || fail "teacher-disks tar"
  live_tar docker exec "$LIBRECHAT" tar -C /app -czf - uploads client/public/images >"$dir/librechat-files.tgz" || fail "librechat tar"
  for f in pico-data.tgz teacher-disks.tgz librechat-files.tgz; do nonempty "$dir/$f"; done

  log "meili"
  dump_meili "$dir/meili.dump"

  (cd "$dir" && sha256sum -- * >SHA256SUMS)
}

upload_backup() {
  # Sums are of the whole files; big ones go up as NAME.part-000, -001, … (drill joins them).
  local f
  for f in "$dir"/*; do
    [[ "$(basename "$f")" == SHA256SUMS ]] && continue
    if [[ "$(stat -c %s "$f")" -gt $((PART_MB * 1048576)) ]]; then
      split -b "${PART_MB}M" -d -a 3 "$f" "$f.part-" && rm -f "$f"
    fi
  done
  log "upload $(du -sh "$dir" | cut -f1) → $REMOTE/$stamp"
  # Capture local paths now because EXIT can run after the function returns.
  trap "$(printf 'keep_failed_backup %q %q' "$dir" "$stamp")" EXIT
  rclone_cmd copy "$dir" "$REMOTE/$stamp" || fail "upload (see $WORK/rclone.err)"
  # Off-host means the remote has every file at the right size.
  rclone_cmd check "$dir" "$REMOTE/$stamp" --size-only --one-way || fail "remote size check"
  printf '%s\n' "$stamp" >"$dir/COMPLETE"
  rclone_cmd copyto "$dir/COMPLETE" "$REMOTE/$stamp/COMPLETE" || fail "upload COMPLETE"
  trap "$(printf 'rm -rf -- %q' "$dir")" EXIT
  rclone_cmd delete "$REMOTE" --min-age "${KEEP_DAYS}d" --drive-use-trash=false || log "prune skipped"
  rclone_cmd rmdirs "$REMOTE" --leave-root || true
  write_status OK "$stamp $(du -sb "$dir" | cut -f1) bytes"
  log "OK $stamp"
}

# Only completed timestamp directories participate in both rotation and restore.
local_complete() {
  find "$LOCAL_DIR" -regextype posix-extended -mindepth 2 -maxdepth 2 -type f \
    -regex '.*/20[0-9]{6}T[0-9]{6}[+-][0-9]{4}/COMPLETE' -printf '%h\n' | LC_ALL=C sort -r
}

publish_local() {
  local bytes
  mkdir -p "$LOCAL_DIR"
  printf '%s\n' "$stamp" >"$dir/COMPLETE"
  bytes="$(du -sb "$dir" | cut -f1)"
  # rename fails across filesystems instead of exposing a partial copy with COMPLETE.
  python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$dir" "$LOCAL_DIR/$stamp"
  trap - EXIT
  write_status OK "$stamp $bytes bytes" || fail "cannot write OK to $STATUS_JSON"
  local_complete | sed "1,${LOCAL_KEEP}d" | xargs -r -d '\n' rm -rf --
  log "OK $stamp"
}

# Restore drill: newest backup → throwaway containers, no network, nothing live touched.
# Every check fails the drill (status JSON + mail); only a clean pass prints DRILL_OK.
DRILL_STATUS="${PICO_BACKUP_DRILL_STATUS:-$LOG_DIR/pico-backup-drill-status.json}"

# --corrupt is a probe of the drill itself: it never touches the real drill status
# (watch and pico_ops_watch read it) and only mails when the bad backup got through.
CORRUPT=""  # "" | armed (asked, byte not flipped yet) | flipped

drill_alert() {
  STATUS_JSON="$DRILL_STATUS" write_status FAIL "$1" || log "cannot write FAIL to $DRILL_STATUS"
  if [[ -f "$ALERT_BIN" ]]; then
    python3 "$ALERT_BIN" --subject "[pico] 备份恢复演练失败 $(hostname)" \
      --body "pico 备份恢复演练失败：$1。看 $LOG_DIR/pico-backup.log。" >/dev/null 2>&1 || true
  fi
}

drill_fail() {
  if [[ "$CORRUPT" == flipped ]]; then
    log "CORRUPT_CAUGHT $1"  # the flipped byte was stopped: what --corrupt is meant to prove
    exit "$log_rc"
  fi
  if [[ "$CORRUPT" == armed ]]; then
    log "CORRUPT_PROBE_ERROR $1"  # failed before the flip: proves nothing, status untouched
    exit 1
  fi
  drill_alert "$1"
  log "DRILL_FAIL $1"
  exit 1
}

# Newest folder that got its COMPLETE marker; a folder still uploading (or cut off) has none.
latest_complete() {
  "$RCLONE_BIN" lsf "$REMOTE" --max-depth 2 --files-only --include '/*/COMPLETE' | sort | tail -1 | cut -d/ -f1
}

cmd_drill() {
  local source="$1" latest dir img_api img_meili out n f part base api_container
  local root_gb work_gb min_root min_work arg hour allow_daytime="" device disk target disk_seen=" "
  local drill_io_bps drill_io_iops drill_blkio_weight drill_memory meili_index_mem meili_index_threads
  local drill_child="" src_dev dst_dev
  local -a limits drill_disks=()
  shift
  for arg; do
    case "$arg" in
      --corrupt) CORRUPT=armed ;;
      --allow-daytime) allow_daytime=1 ;;
    esac
  done
  hour="$(TZ=Asia/Shanghai date +%H)"
  if (( 10#$hour >= 6 && 10#$hour < 22 )); then
    if [[ -z "$allow_daytime" ]]; then
      log "$source: 北京时间 06:00–22:00 拒绝启动恢复演练，确需放行请加 --allow-daytime"
      exit 1
    fi
    log "$source: --allow-daytime 放行白天恢复演练"
  fi
  if [[ "$source" == drill-local ]]; then
    DRILL_STATUS="$LOG_DIR/pico-backup-local-drill-status.json"
  fi
  ionice -c3 -p "$$" || drill_fail "ionice"
  renice +10 -p "$$" >/dev/null || drill_fail "renice"
  mkdir -p "$WORK" || drill_fail "cannot create $WORK"
  resolve_api_container >/dev/null || drill_fail "no running pico-api container"
  min_root="${PICO_BACKUP_DRILL_MIN_ROOT_GB:-20}"
  min_work="${PICO_BACKUP_DRILL_MIN_WORK_GB:-30}"
  root_gb="$(df -BG --output=avail / | tail -1 | tr -d '[:space:]G')" || drill_fail "df /"
  [[ "$root_gb" -ge "$min_root" ]] || drill_fail "/: available ${root_gb}GB < minimum ${min_root}GB"
  work_gb="$(df -BG --output=avail "$WORK" | tail -1 | tr -d '[:space:]G')" || drill_fail "df $WORK"
  [[ "$work_gb" -ge "$min_work" ]] || drill_fail "$WORK: available ${work_gb}GB < minimum ${min_work}GB"
  # Docker's io.max needs the whole disk, even when a mount is on a partition.
  for target in / "$WORK"; do
    device="$(findmnt -nr --nofsroot -o SOURCE -T "$target")" || drill_fail "findmnt $target"
    disk="$(lsblk -snrpo NAME,TYPE "$device" | awk '$2 == "disk" {print $1; exit}')" \
      || drill_fail "lsblk $device for $target"
    [[ -n "$disk" ]] || drill_fail "no disk for $target ($device)"
    if [[ "$disk_seen" != *" $disk "* ]]; then
      disk_seen+="$disk "
      drill_disks+=("$disk")
    fi
  done
  drill_io_bps="${PICO_BACKUP_DRILL_IO_BPS:-20mb}"
  drill_io_iops="${PICO_BACKUP_DRILL_IO_IOPS:-400}"
  drill_blkio_weight="${PICO_BACKUP_DRILL_BLKIO_WEIGHT:-100}"
  drill_memory="${PICO_BACKUP_DRILL_MEMORY:-2g}"
  meili_index_mem="${PICO_BACKUP_DRILL_MEILI_INDEX_MEMORY:-512Mb}"
  meili_index_threads="${PICO_BACKUP_DRILL_MEILI_INDEX_THREADS:-1}"
  limits=(
    --cpus "${PICO_BACKUP_DRILL_CPUS:-1}"
    --memory "$drill_memory"
    --memory-swap "$drill_memory"
    --blkio-weight "$drill_blkio_weight"
  )
  for disk in "${drill_disks[@]}"; do
    limits+=(
      --device-read-bps "$disk:$drill_io_bps"
      --device-write-bps "$disk:$drill_io_bps"
      --device-read-iops "$disk:$drill_io_iops"
      --device-write-iops "$disk:$drill_io_iops"
    )
  done
  if [[ "$source" == drill-local ]]; then
    latest="$(local_complete | sed -n '1p')" || drill_fail "list $LOCAL_DIR"
    [[ -n "$latest" ]] || drill_fail "no complete backup on $LOCAL_DIR"
    latest="${latest##*/}"
  else
    export https_proxy="$PROXY" HTTPS_PROXY="$PROXY"
    latest="$(latest_complete 2>/dev/null)" || true
    [[ -n "$latest" ]] || drill_fail "no complete backup on $REMOTE"
  fi
  dir="$WORK/drill-$latest"
  rm -rf "$WORK"/drill-* && mkdir -p "$dir"
  trap "docker rm -fv pico-drill-mongo pico-drill-meili >/dev/null 2>&1 || true; $(printf 'rm -rf -- %q' "$dir")" EXIT
  trap 'trap "" INT TERM; [[ -n "${drill_child:-}" ]] && { kill "$drill_child" 2>/dev/null || true; wait "$drill_child" 2>/dev/null || true; }; exit 130' INT
  trap 'trap "" INT TERM; [[ -n "${drill_child:-}" ]] && { kill "$drill_child" 2>/dev/null || true; wait "$drill_child" 2>/dev/null || true; }; exit 143' TERM
  if [[ "$source" == drill-local ]]; then
    src_dev="$(stat -c %d "$LOCAL_DIR/$latest")" || drill_fail "stat $latest"
    dst_dev="$(stat -c %d "$dir")" || drill_fail "stat $dir"
    if [[ "$src_dev" == "$dst_dev" ]]; then
      cp -al "$LOCAL_DIR/$latest/." "$dir/" || drill_fail "link $latest"
    else
      cp -a "$LOCAL_DIR/$latest/." "$dir/" || drill_fail "copy $latest"
    fi
  else
    rclone_cmd copy "$REMOTE/$latest" "$dir" || drill_fail "download $latest"
  fi
  for part in "$dir"/*.part-000; do
    [[ -e "$part" ]] || continue
    base="${part%.part-000}"
    cat "$base".part-* >"$base" || drill_fail "join $(basename "$base")"
    rm -f "$base".part-*
  done
  if [[ "$CORRUPT" == armed ]]; then
    # Break any hard link before mutating in place so the source backup stays untouched.
    cp -p "$dir/mongo.archive.gz" "$dir/mongo.archive.gz.corrupt" &&
      mv -f "$dir/mongo.archive.gz.corrupt" "$dir/mongo.archive.gz" \
      || drill_fail "isolate mongo.archive.gz"
    # invert byte 1000 (a fixed value would be no change when the byte already held it)
    n="$(dd if="$dir/mongo.archive.gz" bs=1 skip=1000 count=1 status=none | od -An -tu1 | tr -d ' ')"
    printf "\\x$(printf %02x $((n ^ 255)))" | dd of="$dir/mongo.archive.gz" bs=1 seek=1000 conv=notrunc status=none
    log "drill: flipped one byte of mongo.archive.gz on purpose"
    CORRUPT=flipped
  fi
  (cd "$dir" && sha256sum -c --quiet SHA256SUMS) || drill_fail "sha256 mismatch in $latest"
  log "drill $latest: sha256 ok"

  mkdir -p "$dir/mongo-db"
  docker run -d --rm --name pico-drill-mongo --network none "${limits[@]}" \
    -v "$dir/mongo-db:/data/db" --user "$(id -u):$(id -g)" mongo:7 >/dev/null || drill_fail "start mongo"
  for _ in $(seq 1 30); do
    docker exec pico-drill-mongo mongosh --quiet --eval 'db.runCommand({ping:1}).ok' 2>/dev/null | grep -qx 1 && break
    sleep 2
  done
  docker exec -i pico-drill-mongo mongorestore --archive --gzip --quiet <"$dir/mongo.archive.gz" \
    || drill_fail "mongorestore"
  out="$(docker exec pico-drill-mongo mongosh --quiet LibreChat --eval \
    'const c = db.getCollectionNames().sort(); c.map(x => x + "=" + db[x].countDocuments()).join(" ")')" \
    || drill_fail "mongo count"
  [[ "$out" =~ conversations=[1-9] && "$out" =~ messages=[1-9] ]] || drill_fail "mongo empty: $out"
  log "drill mongo: $out"

  gunzip -c "$dir/pico.db.gz" >"$dir/pico.db" || drill_fail "gunzip pico.db"
  api_container="$(resolve_api_container)" || drill_fail "no running pico-api container"
  img_api="$(docker inspect -f '{{.Config.Image}}' "$api_container")"
  out="$(docker run --rm --network none -v "$dir/pico.db:/x.db:ro" "$img_api" python3 -c '
import sqlite3
c = sqlite3.connect("file:/x.db?mode=ro", uri=True)
qc = c.execute("pragma quick_check").fetchone()[0]
runs = c.execute("select count(*) from runs").fetchone()[0]
print("quick_check=%s runs=%d" % (qc, runs))
raise SystemExit(0 if qc == "ok" and runs > 0 else 1)')" || drill_fail "pico.db: ${out:-unreadable}"
  log "drill pico.db: $out"

  for f in pico-data.tgz teacher-disks.tgz librechat-files.tgz; do
    n="$(tar -tzf "$dir/$f" | wc -l)" || drill_fail "tar $f"
    [[ "$n" -gt 0 ]] || drill_fail "tar $f empty"
    log "drill $f: entries=$n"
  done

  img_meili="$(docker inspect -f '{{.Config.Image}}' "$MEILI")"
  mkdir -p "$dir/meili-db/tmp"
  docker run -d --rm --name pico-drill-meili --network none "${limits[@]}" \
    -e TMPDIR=/meili_data/tmp \
    -v "$dir/meili.dump:/d.dump:ro" -v "$dir/meili-db:/meili_data" --user "$(id -u):$(id -g)" \
    "$img_meili" meilisearch --import-dump /d.dump --db-path /meili_data/db \
    --max-indexing-memory "$meili_index_mem" --max-indexing-threads "$meili_index_threads" \
    --master-key drill-only-key >/dev/null \
    || drill_fail "start meili"
  # One deadline covers docker exec, every health check and the pauses between checks.
  timeout 90m docker exec pico-drill-meili sh -c '
    until wget -T 5 -qO- http://127.0.0.1:7700/health | grep -q available; do
      sleep 3
    done
  ' &
  drill_child=$!
  if ! wait "$drill_child"; then
    drill_child=""
    drill_fail "meili import did not come up"
  fi
  drill_child=""
  out="$(docker exec pico-drill-meili sh -c 'wget -qO- --header "Authorization: Bearer drill-only-key" http://127.0.0.1:7700/stats' \
    | python3 -c 'import json,sys; s=json.load(sys.stdin)["indexes"]; print(" ".join("%s=%s" % (k, v["numberOfDocuments"]) for k, v in s.items())); raise SystemExit(0 if sum(v["numberOfDocuments"] for v in s.values()) else 1)')" \
    || drill_fail "meili empty: $out"
  log "drill meili: $out"
  if [[ -n "$CORRUPT" ]]; then
    drill_alert "--corrupt: a flipped byte in mongo.archive.gz passed every check"
    log "CORRUPT_MISSED $latest"
    exit 1
  fi
  STATUS_JSON="$DRILL_STATUS" write_status OK "$latest" || drill_fail "cannot write OK to $DRILL_STATUS"
  log "DRILL_OK $latest"
}

# A run that never starts (timer off, host down, script gone) writes no FAIL: watch the age.
cmd_watch() {
  local verdict rc=0
  verdict="$(python3 - "$STATUS_JSON" "$STALE_HOURS" <<'PY'
import datetime, json, os, sys
path, hours = sys.argv[1], float(sys.argv[2])
now = datetime.datetime.now().astimezone()
data = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
ok = data.get("last_ok")
age = (now - datetime.datetime.fromisoformat(ok)).total_seconds() / 3600 if ok else None
if age is not None and age <= hours:
    print("FRESH %.1fh" % age)
    raise SystemExit
last_alert = data.get("last_stale_alert")
if last_alert and (now - datetime.datetime.fromisoformat(last_alert)).total_seconds() < 12 * 3600:
    print("STALE_ALERTED")  # one mail per 12 h, not one per hour
    raise SystemExit
# Deliver the alert even if recording its timestamp fails.
print("STALE " + ("never" if age is None else "%.1fh" % age))
data["last_stale_alert"] = now.isoformat(timespec="seconds")
with open(path, "w", encoding="utf-8") as status:
    json.dump(data, status, ensure_ascii=False)
PY
)" || rc=$?
  log "watch $verdict"
  if [[ "$verdict" == STALE\ * ]] && [[ -f "$ALERT_BIN" ]]; then
    local timer=pico-backup.timer
    [[ "$STATUS_JSON" == "$LOCAL_STATUS_JSON" ]] && timer=pico-backup-local.timer
    python3 "$ALERT_BIN" --subject "[pico] 备份超过 ${STALE_HOURS} 小时没有成功 $(hostname)" \
      --body "pico 上次成功备份：${verdict#STALE }前。看 $LOG_DIR/pico-backup.log、$STATUS_JSON 和 systemctl --user status $timer。" \
      >/dev/null 2>&1 || log "alert mail failed"
  fi
  return "$rc"
}

case "${1:-}" in
  run|run-local) exec >>"$LOG_DIR/pico-backup.log" 2>&1; cmd_run "$1" ;;
  drill|drill-local) exec >>"$LOG_DIR/pico-backup.log" 2>&1; cmd_drill "$@" ;;
  watch) exec >>"$LOG_DIR/pico-backup.log" 2>&1; cmd_watch ;;
  *) echo "usage: $0 run|run-local|drill [--allow-daytime] [--corrupt]|drill-local [--allow-daytime] [--corrupt]|watch" >&2; exit 2 ;;
esac
exit "$log_rc"
