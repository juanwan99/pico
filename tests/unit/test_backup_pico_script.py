"""Daily backup, restore drill, and local retention on upload failure."""

import fcntl
import gzip
import hashlib
import json
import os
import signal
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup-pico.sh"


def _live_tar(rc: int) -> subprocess.CompletedProcess[str]:
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("log() {")
    log_fn = text[start : text.index("\n", start)]
    body = text[text.index("live_tar() {") :]
    body = body[: body.index("\n}\n") + 3]
    script = f"set -euo pipefail\n{log_fn}\n{body}\nlive_tar sh -c 'echo data; exit {rc}' >/dev/null || exit 9\necho passed"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def test_tar_ok_passes() -> None:
    out = _live_tar(0)
    assert out.returncode == 0 and out.stdout.strip() == "passed"
    assert "changed while read" not in out.stderr


def test_tar_file_changed_is_logged_not_failed() -> None:
    out = _live_tar(1)
    assert out.returncode == 0 and out.stdout.strip() == "passed"
    assert "changed while read" in out.stderr


def test_broken_tar_still_fails() -> None:
    out = _live_tar(2)
    assert out.returncode == 9


def test_every_backup_tar_goes_through_live_tar() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    run = text[text.index("cmd_run()") : text.index("cmd_drill()")]
    lines = [ln for ln in run.splitlines() if " tar -C " in ln]
    assert len(lines) == 3
    assert all(ln.strip().startswith("live_tar ") for ln in lines)


def _fn(text: str, name: str) -> str:
    body = text[text.index(f"{name}() {{") :]
    return body[: body.index("\n}\n") + 3]


def test_drill_picks_newest_complete_backup(tmp_path: Path) -> None:
    """pico#1376: a newer folder still uploading (no COMPLETE) must not be drilled."""
    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/bash\n"
        '[[ "$*" == *"--include /*/COMPLETE"* ]] || exit 3\n'
        "printf '%s\\n' 20261029T111000-0700/COMPLETE 20261101T063518-0800/COMPLETE 20261030T111008-0700/COMPLETE\n"
    )
    fake.chmod(0o755)
    text = SCRIPT.read_text(encoding="utf-8")
    script = f"set -euo pipefail\nRCLONE_BIN={fake}\nREMOTE=gdrive:x\n{_fn(text, 'latest_complete')}\nlatest_complete"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert out.returncode == 0 and out.stdout.strip() == "20261101T063518-0800"


def test_complete_marker_goes_up_after_the_size_check() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    run = text[text.index("cmd_run()") : text.index("cmd_drill()")]
    assert run.index("--size-only") < run.index('"$REMOTE/$stamp/COMPLETE"') < run.index("write_status OK")
    drill = text[text.index("cmd_drill()") : text.index("cmd_watch()")]
    assert "latest_complete" in drill and "--dirs-only" not in drill


def test_leftovers_of_a_killed_run_are_cleaned() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    run = text[text.index("cmd_run()") : text.index("cmd_drill()")]
    assert run.index("flock -n 9") < run.index("-name '20*' -exec rm -rf") < run.index('mkdir -p "$dir"')
    drill = text[text.index("cmd_drill()") : text.index("cmd_watch()")]
    assert 'rm -rf "$WORK"/drill-*' in drill


def test_backup_timeout_leaves_room() -> None:
    unit = (SCRIPT.parents[1] / "deploy" / "systemd" / "pico-backup.service").read_text(encoding="utf-8")
    assert "TimeoutStartSec=6h" in unit


def _run_backup(
    tmp_path: Path, fail_step: str = "", *, command="run", names="pico-pico-api-26\n",
    override="", ps_rc=0, disk_gb=(100, 100), min_gb=None,
    names_after_download=None, corrupt=False, stamp="", status_path=None,
    beijing="23:30", allow_daytime=False,
) -> subprocess.CompletedProcess[str]:
    commands = {
        "curl": 'echo curl >>"$BACKUP_TEST_EVENTS"\n',
        "split": 'echo split >>"$BACKUP_TEST_EVENTS"\ncommand -p split "$@"\n',
        "date": """
if [[ "$1" == +%Y%m%dT%H%M%S%z && -n "$BACKUP_TEST_STAMP" ]]; then
  echo "$BACKUP_TEST_STAMP"
elif [[ "$1" == +%H ]]; then
  command -p date -d "2026-07-12 $BACKUP_TEST_BEIJING +0800" "$@"
else
  command -p date "$@"
fi
""",
        "ionice": """
[[ "$*" == "-c3 -p $PPID" ]] || exit 1
echo ionice >>"$BACKUP_TEST_EVENTS"
""",
        "renice": """
[[ "$*" == "+10 -p $PPID" ]] || exit 1
echo renice >>"$BACKUP_TEST_EVENTS"
""",
        "findmnt": """
case "${!#}" in
  /)
    [[ "$BACKUP_TEST_FAIL_STEP" != findmnt-root ]] || exit 1
    echo "${BACKUP_TEST_ROOT_DEVICE:-${BACKUP_TEST_DEVICE:-/dev/nvme0n1p1}}" ;;
  "$PICO_BACKUP_WORK")
    [[ "$BACKUP_TEST_FAIL_STEP" != findmnt ]] || exit 1
    echo "${BACKUP_TEST_DEVICE:-/dev/nvme0n1p1}" ;;
  *) exit 1 ;;
esac
""",
        "lsblk": """
case "${!#}" in
  /dev/nvme0n1p1)
    echo '/dev/nvme0n1p1 part'
    if [[ "$BACKUP_TEST_FAIL_STEP" != lsblk ]]; then echo '/dev/nvme0n1 disk'; fi ;;
  /dev/vda1)
    echo '/dev/vda1 part'
    if [[ "$BACKUP_TEST_FAIL_STEP" != lsblk-root ]]; then echo '/dev/vda disk'; fi ;;
  /dev/vdb) echo '/dev/vdb disk' ;;
  *) exit 1 ;;
esac
""",
        "sha256sum": """
[[ "$BACKUP_TEST_FAIL_STEP" != sha256sum ]] || exit 1
command -p sha256sum "$@"
""",
        "timeout": """
if [[ "$1" == 90m && "$2 $3 $4" == "docker exec pico-drill-meili" &&
      "$BACKUP_TEST_FAIL_STEP" == meili-deadline ]]; then
  exit 124
fi
exec "$(PATH="$(getconf PATH)" command -v timeout)" "$@"
""",
        "wget": """
echo "wget $*" >>"$BACKUP_TEST_EVENTS"
if [[ "$BACKUP_TEST_FAIL_STEP" == meili-hang ]]; then
  touch "$PICO_BACKUP_WORK/meili-waiting"
  exit 1
fi
if [[ "$BACKUP_TEST_FAIL_STEP" == meili-retry && ! -e "$PICO_BACKUP_WORK/probed" ]]; then
  touch "$PICO_BACKUP_WORK/probed"
  exit 1
fi
echo available
""",
        "sleep": """
echo "sleep $*" >>"$BACKUP_TEST_EVENTS"
if [[ "$BACKUP_TEST_FAIL_STEP" == meili-hang ]]; then
  exec "$(PATH="$(getconf PATH)" command -v sleep)" 30
fi
""",
        "docker": """
set -eu
printf '%s\n' "$*" >>"$BACKUP_TEST_DOCKER_LOG"
printf 'docker %s\n' "$*" >>"$BACKUP_TEST_EVENTS"
if [[ -n "$BACKUP_TEST_FAIL_STEP" && "$*" == *"$BACKUP_TEST_FAIL_STEP"* ]]; then exit 2; fi
if [[ "$*" == *mongodump* && -n "$BACKUP_TEST_STAMP" ]]; then
  head -c 1048577 /dev/zero
  exit 0
fi
if [[ "$*" == *" tar -C "* ]]; then
  cat "$BACKUP_TEST_RESTORE/pico-data.tgz"
  exit 0
fi
if [[ "$BACKUP_TEST_FAIL_STEP" == empty && "$*" == *" cat /meili_data/"* ]]; then exit 0; fi
if [[ "$1" == ps ]]; then
  if [[ -f "$BACKUP_TEST_CURRENT_NAMES" ]]; then
    cat "$BACKUP_TEST_CURRENT_NAMES"
  else
    printf '%s' "$BACKUP_TEST_NAMES"
  fi
  exit "$BACKUP_TEST_PS_RC"
fi
if [[ "$1" == inspect ]]; then echo fixture-image; exit 0; fi
if [[ "$*" == *"mongorestore --archive --gzip --quiet"* ]]; then exit 0; fi
if [[ "$*" == *'quick_check='* ]]; then echo 'quick_check=ok runs=1'; exit 0; fi
if [[ "$*" == *'countDocuments'* ]]; then echo 'conversations=1 messages=1'; exit 0; fi
if [[ "$*" == *'ping:1'* ]]; then echo 1; exit 0; fi
if [[ "$*" == *'/health'* ]]; then shift 2; exec "$@"; fi
if [[ "$*" == *'/stats'* ]]; then echo '{"indexes":{"fixture":{"numberOfDocuments":1}}}'; exit 0; fi
if [[ "$1" == run ]]; then
  for arg; do
    case "$arg" in
      */mongo-db:/data/db)
        test -d "${arg%%:*}"
        ;;
      */meili-db:/meili_data)
        test -d "${arg%%:*}"
        test -d "${arg%%:*}/tmp"
        if [[ -n "${BACKUP_TEST_HARDLINK_CHECK:-}" ]]; then
          dump_in_drill="$(dirname "${arg%%:*}")/meili.dump"
          [[ "$(stat -c %i "$dump_in_drill")" == "$(stat -c %i "$BACKUP_TEST_HARDLINK_CHECK")" ]]
          [[ "$(stat -c %h "$BACKUP_TEST_HARDLINK_CHECK")" -ge 2 ]]
        fi
        if [[ -n "${BACKUP_TEST_CROSS_DEV_CHECK:-}" ]]; then
          dump_in_drill="$(dirname "${arg%%:*}")/meili.dump"
          [[ "$(stat -c %i "$dump_in_drill")" != "$(stat -c %i "$BACKUP_TEST_CROSS_DEV_CHECK")" ]]
          [[ "$(stat -c %h "$BACKUP_TEST_CROSS_DEV_CHECK")" -eq 1 ]]
        fi
        ;;
      type=bind,source=*,target=/backup)
        dir="${arg#type=bind,source=}"
        printf 'snapshot\n' >"${dir%,target=/backup}/pico.db"
        ;;
    esac
  done
else
  printf 'fixture\n'
fi
""",
        "df": """
printf '%s\n' "$*" >>"$BACKUP_TEST_DF_LOG"
[[ "$1 $2" == '-BG --output=avail' ]] || exit 3
if [[ "$3" == / ]]; then available="$BACKUP_TEST_ROOT_GB"; else
  [[ "$3" == "$PICO_BACKUP_WORK" ]] || exit 4
  available="$BACKUP_TEST_WORK_GB"
fi
printf 'Avail\n%6sG\n' "$available"
""",
        "rm": """
printf 'rm %s\n' "$*" >>"$BACKUP_TEST_EVENTS"
command -p rm "$@"
""",
        "rclone": """
printf '%s\n' "$*" >>"$BACKUP_TEST_RCLONE_LOG"
if [[ "$1" == lsf ]]; then echo fixture/COMPLETE; exit 0; fi
shift 12
if [[ "$1" == copy && "$2" == gdrive:* ]]; then
  cp "$BACKUP_TEST_RESTORE/"* "$3/"
  if [[ "$BACKUP_TEST_SWITCH_API" == 1 ]]; then
    printf '%s' "$BACKUP_TEST_NAMES_AFTER_DOWNLOAD" >"$BACKUP_TEST_CURRENT_NAMES"
  fi
fi
if [[ "$1" == "$BACKUP_TEST_FAIL_STEP" ]]; then
  exit 1
fi
if [[ "$1" == copyto ]]; then
  test -s "$2"
fi
""",
    }
    for name, body in commands.items():
        fake = tmp_path / name
        fake.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        fake.chmod(0o755)
    env_file = tmp_path / "pico.env"
    env_file.write_text("MEILI_MASTER_KEY=test\n", encoding="utf-8")
    restore = tmp_path / "restore"
    restore.mkdir(exist_ok=True)
    for name in ("mongo.archive.gz", "pico.db.gz"):
        (restore / name).write_bytes(gzip.compress(b"fixture"))
    for name in ("pico-data.tgz", "teacher-disks.tgz", "librechat-files.tgz"):
        with tarfile.open(restore / name, "w:gz") as archive:
            archive.add(env_file, arcname="fixture")
    (restore / "meili.dump").write_text("fixture dump\n")
    (restore / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n"
        for f in restore.iterdir() if f.name != "SHA256SUMS"
    ))
    alert = tmp_path / "alert.py"
    alert.write_text(
        "import sys\nfrom pathlib import Path\n"
        "Path(__file__).with_suffix('.log').write_text(' '.join(sys.argv[1:]))\n"
    )
    env = {
        **os.environ,
        "TZ": "America/Los_Angeles",
        "BACKUP_TEST_BEIJING": beijing,
        "BACKUP_TEST_STAMP": stamp,
        "PICO_BACKUP_API_CONTAINER": override,
        "PICO_BACKUP_DRILL_STATUS": str(tmp_path / "drill-status.json"),
        "BACKUP_TEST_RESTORE": str(restore),
        "BACKUP_TEST_EVENTS": str(tmp_path / "events.log"),
        "BACKUP_TEST_RCLONE_LOG": str(tmp_path / "rclone.log"),
        "BACKUP_TEST_DF_LOG": str(tmp_path / "df.log"),
        "BACKUP_TEST_ROOT_GB": str(disk_gb[0]),
        "BACKUP_TEST_WORK_GB": str(disk_gb[1]),
        "PICO_BACKUP_DRILL_MIN_ROOT_GB": str(min_gb[0]) if min_gb else "",
        "PICO_BACKUP_DRILL_MIN_WORK_GB": str(min_gb[1]) if min_gb else "",
        "BACKUP_TEST_CURRENT_NAMES": str(tmp_path / "current-api"),
        "BACKUP_TEST_SWITCH_API": str(int(names_after_download is not None)),
        "BACKUP_TEST_NAMES_AFTER_DOWNLOAD": names_after_download or "",
        "BACKUP_TEST_NAMES": names,
        "BACKUP_TEST_PS_RC": str(ps_rc),
        "BACKUP_TEST_DOCKER_LOG": str(tmp_path / "docker.log"),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PICO_BACKUP_ENV": str(env_file),
        "PICO_BACKUP_WORK": str(tmp_path / "work"),
        "PICO_BACKUP_KEEP_DIR": str(tmp_path / "keep"),
        "PICO_BACKUP_LOG_DIR": str(tmp_path / "logs"),
        "PICO_BACKUP_STATUS_JSON": str(status_path or tmp_path / "status.json"),
        "PICO_BACKUP_ALERT": str(alert),
        "PICO_BACKUP_REMOTE": "gdrive:fixture",
        "PICO_BACKUP_RCLONE": str(tmp_path / "rclone"),
        "PICO_BACKUP_RETRY_MAX": "1",
        "PICO_BACKUP_PART_MB": "1" if stamp else "128",
        "BACKUP_TEST_FAIL_STEP": fail_step,
    }
    args = ["bash", SCRIPT, command]
    if allow_daytime:
        args.append("--allow-daytime")
    if corrupt:
        args.append("--corrupt")
    return subprocess.run(
        args,
        env=env, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize(
    ("step", "reason"),
    [("copy", "upload ("), ("check", "remote size check"), ("copyto", "upload COMPLETE")],
)
def test_failed_upload_keeps_local_backup(tmp_path: Path, step: str, reason: str) -> None:
    result = _run_backup(tmp_path, step)
    log = (tmp_path / "logs" / "pico-backup.log").read_text(encoding="utf-8")
    assert result.returncode == 1, log
    assert result.stdout == result.stderr == ""
    assert f"FAIL {reason}" in log
    (kept,) = (tmp_path / "keep").iterdir()
    assert f"backup kept at {kept}" in log
    assert (kept / "mongo.archive.gz").read_text(encoding="utf-8") == "fixture\n"
    assert (kept / "SHA256SUMS").stat().st_size > 0
    assert not list((tmp_path / "work").glob("20*"))


def test_successful_upload_cleans_work_without_keeping_a_copy(tmp_path: Path) -> None:
    result = _run_backup(tmp_path)
    log = (tmp_path / "logs" / "pico-backup.log").read_text(encoding="utf-8")
    assert result.returncode == 0, log
    assert result.stdout == result.stderr == ""
    assert " OK " in log
    assert not (tmp_path / "keep").exists()
    assert not list((tmp_path / "work").glob("20*"))


def test_failed_upload_prunes_only_oldest_kept_backup(tmp_path: Path) -> None:
    keep = tmp_path / "keep"
    old_stamps = [f"2020010{day}T021000+0000" for day in range(1, 8)]
    for stamp in reversed(old_stamps):
        (keep / stamp).mkdir(parents=True)
    (keep / "2020-not-a-backup").mkdir()
    stale_work = tmp_path / "work" / old_stamps[-1]
    stale_work.mkdir(parents=True)

    result = _run_backup(tmp_path, "copy")
    assert result.returncode == 1
    assert not list((tmp_path / "work").glob("20*"))
    assert not (keep / old_stamps[0]).exists()
    assert (keep / "2020-not-a-backup").is_dir()
    retained = sorted(path.name for path in keep.glob("20*T*"))
    assert retained[:-1] == old_stamps[1:]
    assert (keep / retained[-1] / "SHA256SUMS").is_file()


@pytest.mark.parametrize("command", ["run", "drill"])
@pytest.mark.parametrize("names", ["pico-pico-api-26\n", "pico-pico-api-26\npico-pico-api-27\n"])
def test_backup_discovers_running_api(tmp_path, command, names):
    result = _run_backup(tmp_path, command=command, names=names)
    log = (tmp_path / "logs/pico-backup.log").read_text()
    assert result.returncode == 0, log
    commands = (tmp_path / "docker.log").read_text().splitlines()
    assert commands[0] == (
        "ps --filter label=com.docker.compose.project=pico "
        "--filter label=com.docker.compose.service=pico-api "
        "--filter status=running --format {{.Names}}"
    )
    assert any("pico-pico-api-26" in c for c in commands[1:])
    assert not any("pico-pico-api-1" in c or "pico-pico-api-27" in c for c in commands)


@pytest.mark.parametrize("command", ["run", "drill"])
@pytest.mark.parametrize("ps_rc", [0, 1])
def test_backup_missing_api_records_failure(tmp_path, command, ps_rc):
    result = _run_backup(tmp_path, command=command, names="", ps_rc=ps_rc)
    assert result.returncode == 1
    path = tmp_path / ("status.json" if command == "run" else "drill-status.json")
    status = json.loads(path.read_text())
    assert status["state"] == "FAIL" and "no running pico-api container" in status["detail"]
    assert len((tmp_path / "docker.log").read_text().splitlines()) == 1


@pytest.mark.parametrize("command", ["run", "drill"])
def test_backup_override_skips_discovery(tmp_path, command):
    result = _run_backup(tmp_path, command=command, override="custom-api", ps_rc=1)
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    commands = (tmp_path / "docker.log").read_text().splitlines()
    assert not any(c.startswith("ps ") for c in commands)
    assert any("custom-api" in c for c in commands)


def test_backup_watch_does_not_call_docker(tmp_path):
    result = _run_backup(tmp_path, command="watch", names="", ps_rc=1, beijing="10:00")
    assert result.returncode == 0
    assert not (tmp_path / "docker.log").exists()


@pytest.mark.parametrize("override", ["", "/tmp/backup-work-override"])
def test_backup_work_default_and_override(override):
    header = SCRIPT.read_text().split("\numask 077", 1)[0]
    result = subprocess.run(
        ["bash", "-c", header + '\nprintf "%s" "$WORK"'],
        env={**os.environ, "PICO_BACKUP_WORK": override},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (override or "/data/ops/pico-backup-work")


@pytest.mark.parametrize(
    ("disk_gb", "min_gb"),
    [((25, 35), None), ((20, 30), None), ((19, 29), (19, 29))],
)
def test_drill_space_at_or_above_threshold_passes(tmp_path, disk_gb, min_gb):
    result = _run_backup(tmp_path, command="drill", disk_gb=disk_gb, min_gb=min_gb)
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    assert json.loads((tmp_path / "drill-status.json").read_text())["state"] == "OK"
    assert (tmp_path / "df.log").read_text().splitlines() == [
        "-BG --output=avail /", f"-BG --output=avail {tmp_path / 'work'}",
    ]


@pytest.mark.parametrize(
    ("disk_gb", "min_gb", "short_path", "available", "minimum"),
    [
        ((15, 40), None, "/", 15, 20),
        ((25, 20), None, "work", 20, 30),
        ((25, 40), (26, 30), "/", 25, 26),
        ((25, 40), (20, 41), "work", 40, 41),
    ],
)
def test_drill_low_space_stops_before_remote_and_containers(
    tmp_path, disk_gb, min_gb, short_path, available, minimum,
):
    result = _run_backup(tmp_path, command="drill", disk_gb=disk_gb, min_gb=min_gb)
    assert result.returncode == 1
    status = json.loads((tmp_path / "drill-status.json").read_text())
    assert status["state"] == "FAIL"
    path = str(tmp_path / "work") if short_path == "work" else "/"
    assert path in status["detail"]
    assert f"{available}GB" in status["detail"] and f"{minimum}GB" in status["detail"]
    assert not (tmp_path / "rclone.log").exists()
    assert not any(
        c.startswith("run ") for c in (tmp_path / "docker.log").read_text().splitlines()
    )


@pytest.mark.parametrize("disk_gb", [(15, 40), (25, 20)])
@pytest.mark.parametrize("existing_status", [False, True])
def test_corrupt_probe_low_space_leaves_official_status_untouched(
    tmp_path, disk_gb, existing_status,
):
    status_path = tmp_path / "drill-status.json"
    previous = '{"state":"OK","detail":"previous drill"}\n'
    if existing_status:
        status_path.write_text(previous)
    result = _run_backup(tmp_path, command="drill", disk_gb=disk_gb, corrupt=True)
    assert result.returncode == 1
    log = (tmp_path / "logs/pico-backup.log").read_text()
    assert "CORRUPT_PROBE_ERROR" in log and "flipped one byte" not in log
    if existing_status:
        assert status_path.read_text() == previous
    else:
        assert not status_path.exists()
    assert not (tmp_path / "rclone.log").exists()
    assert not any(
        c.startswith("run ") for c in (tmp_path / "docker.log").read_text().splitlines()
    )


@pytest.mark.parametrize("fail_step", ["", "copy"])
def test_drill_removes_containers_and_volumes_before_work_directory(tmp_path, fail_step):
    result = _run_backup(tmp_path, fail_step, command="drill")
    assert result.returncode == (1 if fail_step else 0)
    events = (tmp_path / "events.log").read_text().splitlines()
    assert events[-2:] == [
        "docker rm -fv pico-drill-mongo pico-drill-meili",
        f"rm -rf -- {tmp_path / 'work/drill-fixture'}",
    ]
    assert not (tmp_path / "work/drill-fixture").exists()


@pytest.mark.parametrize("custom", [False, True])
def test_drill_database_bind_mounts_user_and_limits(tmp_path, monkeypatch, custom):
    if custom:
        monkeypatch.setenv("BACKUP_TEST_ROOT_DEVICE", "/dev/vda1")
        monkeypatch.setenv("BACKUP_TEST_DEVICE", "/dev/vdb")
        monkeypatch.setenv("PICO_BACKUP_DRILL_CPUS", "0.5")
        monkeypatch.setenv("PICO_BACKUP_DRILL_MEMORY", "3g")
        monkeypatch.setenv("PICO_BACKUP_DRILL_BLKIO_WEIGHT", "200")
        monkeypatch.setenv("PICO_BACKUP_DRILL_IO_BPS", "15mb")
        monkeypatch.setenv("PICO_BACKUP_DRILL_IO_IOPS", "250")
        monkeypatch.setenv("PICO_BACKUP_DRILL_MEILI_INDEX_MEMORY", "768Mb")
        monkeypatch.setenv("PICO_BACKUP_DRILL_MEILI_INDEX_THREADS", "2")
    result = _run_backup(tmp_path, command="drill")
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    commands = (tmp_path / "docker.log").read_text().splitlines()
    mongo = next(c for c in commands if c.startswith("run ") and "--name pico-drill-mongo" in c)
    meili = next(c for c in commands if c.startswith("run ") and "--name pico-drill-meili" in c)
    directory = tmp_path / "work/drill-fixture"
    assert f"-v {directory}/mongo-db:/data/db" in mongo
    assert f"-v {directory}/meili-db:/meili_data" in meili
    assert "-e TMPDIR=/meili_data/tmp " in meili
    assert "--db-path /meili_data/db " in meili
    assert "--db-path /tmp/drill-db" not in meili
    assert ":/drill-db" not in meili
    index_mem = "768Mb" if custom else "512Mb"
    index_threads = "2" if custom else "1"
    assert f"--max-indexing-memory {index_mem} " in meili
    assert f"--max-indexing-threads {index_threads} " in meili
    disks = ["/dev/vda", "/dev/vdb"] if custom else ["/dev/nvme0n1"]
    bps = "15mb" if custom else "20mb"
    iops = "250" if custom else "400"
    memory = "3g" if custom else "2g"
    weight = "200" if custom else "100"
    for command in (mongo, meili):
        assert f"--user {os.getuid()}:{os.getgid()} " in command
        assert f"--cpus {'0.5' if custom else '1'} " in command
        assert f"--memory {memory} " in command
        assert f"--memory-swap {memory} " in command
        assert f"--blkio-weight {weight} " in command
        assert command.count("--device-read-bps ") == len(disks)
        assert command.count("--device-write-bps ") == len(disks)
        assert command.count("--device-read-iops ") == len(disks)
        assert command.count("--device-write-iops ") == len(disks)
        for disk in disks:
            assert f"--device-read-bps {disk}:{bps} " in command
            assert f"--device-write-bps {disk}:{bps} " in command
            assert f"--device-read-iops {disk}:{iops} " in command
            assert f"--device-write-iops {disk}:{iops} " in command


@pytest.mark.parametrize(
    ("step", "root_dev", "expected_target"),
    [
        ("findmnt", None, "work"),
        ("lsblk", "/dev/vda1", "work"),
        ("findmnt-root", "/dev/vda1", "/"),
        ("lsblk-root", "/dev/vda1", "/"),
    ],
)
def test_drill_unresolved_device_fails_before_restore(
    tmp_path, monkeypatch, step, root_dev, expected_target,
):
    if root_dev:
        monkeypatch.setenv("BACKUP_TEST_ROOT_DEVICE", root_dev)
    result = _run_backup(tmp_path, step, command="drill")
    assert result.returncode == 1
    status = json.loads((tmp_path / "drill-status.json").read_text())
    expected = str(tmp_path / "work") if expected_target == "work" else "/"
    assert status["state"] == "FAIL" and expected in status["detail"]
    assert status["detail"] in (tmp_path / "alert.log").read_text()
    assert "DRILL_FAIL" in (tmp_path / "logs/pico-backup.log").read_text()
    assert not (tmp_path / "rclone.log").exists()
    assert not any(
        c.startswith("run ") for c in (tmp_path / "docker.log").read_text().splitlines()
    )


def test_drill_sigterm_cleans_containers_and_work_directory(tmp_path):
    # Prepare fake environment via a dry watch run, then launch drill and interrupt mid-import.
    assert _run_backup(tmp_path, command="watch", beijing="10:00").returncode == 0
    env = {
        **os.environ,
        "TZ": "America/Los_Angeles",
        "BACKUP_TEST_BEIJING": "23:30",
        "BACKUP_TEST_STAMP": "",
        "PICO_BACKUP_API_CONTAINER": "",
        "PICO_BACKUP_DRILL_STATUS": str(tmp_path / "drill-status.json"),
        "BACKUP_TEST_RESTORE": str(tmp_path / "restore"),
        "BACKUP_TEST_EVENTS": str(tmp_path / "events.log"),
        "BACKUP_TEST_RCLONE_LOG": str(tmp_path / "rclone.log"),
        "BACKUP_TEST_DF_LOG": str(tmp_path / "df.log"),
        "BACKUP_TEST_ROOT_GB": "100",
        "BACKUP_TEST_WORK_GB": "100",
        "PICO_BACKUP_DRILL_MIN_ROOT_GB": "",
        "PICO_BACKUP_DRILL_MIN_WORK_GB": "",
        "BACKUP_TEST_CURRENT_NAMES": str(tmp_path / "current-api"),
        "BACKUP_TEST_SWITCH_API": "0",
        "BACKUP_TEST_NAMES_AFTER_DOWNLOAD": "",
        "BACKUP_TEST_NAMES": "pico-pico-api-26\n",
        "BACKUP_TEST_PS_RC": "0",
        "BACKUP_TEST_DOCKER_LOG": str(tmp_path / "docker.log"),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PICO_BACKUP_ENV": str(tmp_path / "pico.env"),
        "PICO_BACKUP_WORK": str(tmp_path / "work"),
        "PICO_BACKUP_KEEP_DIR": str(tmp_path / "keep"),
        "PICO_BACKUP_LOG_DIR": str(tmp_path / "logs"),
        "PICO_BACKUP_STATUS_JSON": str(tmp_path / "status.json"),
        "PICO_BACKUP_ALERT": str(tmp_path / "alert.py"),
        "PICO_BACKUP_REMOTE": "gdrive:fixture",
        "PICO_BACKUP_RCLONE": str(tmp_path / "rclone"),
        "PICO_BACKUP_RETRY_MAX": "1",
        "PICO_BACKUP_PART_MB": "128",
        "BACKUP_TEST_FAIL_STEP": "meili-hang",
    }
    proc = subprocess.Popen(
        ["bash", SCRIPT, "drill"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    marker = tmp_path / "work/meili-waiting"
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            assert proc.poll() is None, (tmp_path / "logs/pico-backup.log").read_text()
            time.sleep(0.05)
        assert marker.exists(), "drill did not reach meili wait step"
        assert (tmp_path / "work/drill-fixture").is_dir()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:  # swallow-ok: process group already exited cleanly
            pass
        if proc.poll() is None:
            proc.wait(timeout=5)
    assert rc != 0
    events = (tmp_path / "events.log").read_text().splitlines()
    assert events[-2:] == [
        "docker rm -fv pico-drill-mongo pico-drill-meili",
        f"rm -rf -- {tmp_path / 'work/drill-fixture'}",
    ]
    assert not (tmp_path / "work/drill-fixture").exists()
    assert "DRILL_OK" not in (tmp_path / "logs/pico-backup.log").read_text()


def test_drill_meili_import_deadline_includes_health_checks(tmp_path):
    result = _run_backup(tmp_path, "meili-deadline", command="drill")
    assert result.returncode == 1
    status = json.loads((tmp_path / "drill-status.json").read_text())
    assert status["state"] == "FAIL" and status["detail"] == "meili import did not come up"
    assert status["detail"] in (tmp_path / "alert.log").read_text()
    assert "/stats" not in (tmp_path / "docker.log").read_text()


def test_drill_meili_retries_bounded_health_check(tmp_path):
    result = _run_backup(tmp_path, "meili-retry", command="drill")
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    events = (tmp_path / "events.log").read_text().splitlines()
    probe = "wget -T 5 -qO- http://127.0.0.1:7700/health"
    assert [e for e in events if e.startswith(("wget ", "sleep "))] == [probe, "sleep 3", probe]


@pytest.mark.parametrize("names_after_download", ["pico-pico-api-27\n", ""])
def test_drill_resolves_current_api_after_download(tmp_path, names_after_download):
    result = _run_backup(tmp_path, command="drill", names_after_download=names_after_download)
    commands = (tmp_path / "docker.log").read_text().splitlines()
    assert sum(c.startswith("ps ") for c in commands) == 2
    status = json.loads((tmp_path / "drill-status.json").read_text())
    if names_after_download:
        assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
        assert status["state"] == "OK"
        assert "inspect -f {{.Config.Image}} pico-pico-api-27" in commands
    else:
        assert result.returncode == 1
        assert status["state"] == "FAIL" and "no running pico-api container" in status["detail"]
    assert "inspect -f {{.Config.Image}} pico-pico-api-26" not in commands


def test_drill_explicit_api_override_survives_download(tmp_path):
    result = _run_backup(
        tmp_path, command="drill", override="custom-api", names_after_download="", ps_rc=1,
    )
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    commands = (tmp_path / "docker.log").read_text().splitlines()
    assert not any(c.startswith("ps ") for c in commands)
    assert "inspect -f {{.Config.Image}} custom-api" in commands


def test_drill_timer_runs_monday_offpeak_beijing_time():
    timer = SCRIPT.parents[1] / "deploy/systemd/pico-backup-drill.timer"
    assert "OnCalendar=Mon *-*-* 03:30:00 Asia/Shanghai" in timer.read_text().splitlines()
    assert "Persistent=true" in timer.read_text().splitlines()


def _stamp(day):
    return f"202612{day:02d}T021000-0800"


@pytest.mark.parametrize("command", ["run", "run-local"])
def test_daytime_backup_still_runs(tmp_path, command):
    result = _run_backup(tmp_path, command=command, beijing="10:00", stamp=_stamp(1))
    assert result.returncode == 0
    assert f" OK {_stamp(1)}" in (tmp_path / "logs/pico-backup.log").read_text()


@pytest.mark.parametrize("command", ["drill", "drill-local"])
@pytest.mark.parametrize("beijing", ["06:00", "08:00", "10:00", "21:59"])
def test_daytime_drill_refused_without_side_effects(tmp_path, command, beijing):
    status = tmp_path / "drill-status.json"
    if command == "drill-local":
        status = tmp_path / "logs/pico-backup-local-drill-status.json"
    previous = '{"state":"OK","detail":"previous drill"}'
    if beijing != "06:00":
        status.parent.mkdir(exist_ok=True)
        status.write_text(previous)
        before = status.stat().st_mtime_ns
    result = _run_backup(tmp_path, command=command, beijing=beijing)
    assert result.returncode != 0
    assert "--allow-daytime" in (tmp_path / "logs/pico-backup.log").read_text()
    assert not (tmp_path / "docker.log").exists()
    assert not (tmp_path / "alert.log").exists()
    if beijing == "06:00":
        assert not status.exists()
    else:
        assert status.read_text() == previous and status.stat().st_mtime_ns == before


@pytest.mark.parametrize("command", ["drill", "drill-local"])
@pytest.mark.parametrize("beijing", ["22:00", "05:59", "23:30", "10:00"])
def test_drill_beijing_window_and_override(tmp_path, command, beijing):
    if command == "drill-local":
        assert _run_backup(tmp_path, command="run-local", stamp=_stamp(1)).returncode == 0
    override = beijing == "10:00"
    result = _run_backup(tmp_path, command=command, beijing=beijing, allow_daytime=override)
    log = (tmp_path / "logs/pico-backup.log").read_text()
    assert result.returncode == 0 and "DRILL_OK" in log, log
    assert ("--allow-daytime" in log) == override


@pytest.mark.parametrize("command", ["drill", "drill-local"])
def test_daytime_override_keeps_corruption_probe(tmp_path, command):
    if command == "drill-local":
        assert _run_backup(tmp_path, command="run-local", stamp=_stamp(1)).returncode == 0
    result = _run_backup(
        tmp_path, command=command, beijing="10:00", allow_daytime=True, corrupt=True,
    )
    assert result.returncode == 0
    assert "CORRUPT_CAUGHT sha256 mismatch" in (tmp_path / "logs/pico-backup.log").read_text()
    assert not (tmp_path / "alert.log").exists()


def test_drill_lowers_own_priority_before_docker(tmp_path):
    assert _run_backup(tmp_path, command="drill").returncode == 0
    assert (tmp_path / "events.log").read_text().splitlines()[:2] == ["ionice", "renice"]


def _assert_local_only(tmp_path):
    assert not (tmp_path / "rclone.log").exists()
    assert not (tmp_path / "status.json").exists()
    assert not (tmp_path / "drill-status.json").exists()
    assert not (tmp_path / "keep").exists()
    events = (tmp_path / "events.log").read_text().splitlines()
    assert "curl" not in events and "split" not in events


@pytest.mark.parametrize("keep", [None, 2])
def test_local_rotation_and_watch(tmp_path, monkeypatch, keep):
    local = tmp_path / "pico-backup-local"
    if keep:
        local = tmp_path / "custom"
        monkeypatch.setenv("PICO_BACKUP_LOCAL_DIR", str(local))
        monkeypatch.setenv("PICO_BACKUP_LOCAL_KEEP", str(keep))
    incomplete = local / _stamp(5)
    incomplete.mkdir(parents=True)
    status_path = tmp_path / "logs/pico-backup-local-status.json"
    for day in range(1, 5):
        stamp = _stamp(day)
        result = _run_backup(tmp_path, command="run-local", stamp=stamp)
        assert result.returncode == 0, result.stderr
        folder = local / stamp
        assert (folder / "COMPLETE").read_text().strip() == stamp
        assert {p.name for p in folder.iterdir()} == {
            p.name for p in (tmp_path / "restore").iterdir()
        } | {"COMPLETE"}
        subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=folder, check=True)
        status = json.loads(status_path.read_text())
        assert status["state"] == "OK" and stamp in status["detail"]
        assert not list((tmp_path / "work").glob("20*"))
    assert incomplete.is_dir()
    assert sorted(p.parent.name for p in local.glob("*/COMPLETE")) == [
        _stamp(day) for day in range(5 - (keep or 3), 5)
    ]
    result = _run_backup(tmp_path, command="watch", status_path=status_path)
    assert result.returncode == 0
    assert "watch FRESH" in (tmp_path / "logs/pico-backup.log").read_text()
    assert not (tmp_path / "alert.log").exists()
    _assert_local_only(tmp_path)


@pytest.mark.parametrize("step", [
    "mongodump", "target=/backup", "tar -C /app/data", "tar -C /var/lib/pico/teacher-disks",
    "tar -C /app -czf", " -e K ", "cat /meili_data/", "empty", "sha256sum",
])
def test_local_failure_alerts_and_preserves_backups(tmp_path, step):
    local = tmp_path / "pico-backup-local"
    old = [_stamp(day) for day in range(1, 4)]
    for stamp in old:
        (local / stamp).mkdir(parents=True)
        (local / stamp / "COMPLETE").write_text(stamp)
    result = _run_backup(tmp_path, step, command="run-local", stamp=_stamp(4))
    assert result.returncode == 1, result.stderr
    status = json.loads((tmp_path / "logs/pico-backup-local-status.json").read_text())
    assert status["state"] == "FAIL" and status["detail"]
    assert status["detail"] in (tmp_path / "alert.log").read_text()
    assert sorted(p.name for p in local.iterdir()) == old
    assert [(local / s / "COMPLETE").read_text() for s in old] == old
    assert not list((tmp_path / "work").glob("20*"))
    _assert_local_only(tmp_path)


def test_local_run_respects_shared_run_lock(tmp_path):
    active = tmp_path / "work" / _stamp(1)
    active.mkdir(parents=True)
    with (active.parent / "run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run_backup(tmp_path, command="run-local", stamp=_stamp(2))
    assert result.returncode == 1 and active.is_dir()
    assert "another run holds the lock" in (tmp_path / "alert.log").read_text()
    _assert_local_only(tmp_path)


def test_local_drill_no_complete(tmp_path):
    (tmp_path / "pico-backup-local" / _stamp(1)).mkdir(parents=True)
    result = _run_backup(tmp_path, command="drill-local")
    assert result.returncode == 1
    status = json.loads((tmp_path / "logs/pico-backup-local-drill-status.json").read_text())
    assert status["state"] == "FAIL" and "no complete backup" in status["detail"]
    assert status["detail"] in (tmp_path / "alert.log").read_text()
    _assert_local_only(tmp_path)


def test_local_drill_cross_device_falls_back_to_copy(tmp_path, monkeypatch):
    assert _run_backup(tmp_path, command="run-local", stamp=_stamp(1)).returncode == 0
    folder = tmp_path / "pico-backup-local" / _stamp(1)
    src_dump = folder / "meili.dump"
    real_stat = subprocess.check_output(["bash", "-c", "command -p command -v stat"], text=True).strip()
    fake_stat = tmp_path / "stat"
    fake_stat.write_text(
        f"#!/bin/bash\n"
        f"if [[ \"$1 $2\" == '-c %d' ]]; then\n"
        f"  [[ \"$3\" == *'/work/drill-'* ]] && echo 200 || echo 100\n"
        f"  exit 0\n"
        f"fi\n"
        f"exec {real_stat} \"$@\"\n",
        encoding="utf-8",
    )
    fake_stat.chmod(0o755)
    # Reuse docker hook: if it wrongly hard-linked across devices, st_nlink would be >= 2.
    monkeypatch.setenv("BACKUP_TEST_CROSS_DEV_CHECK", str(src_dump))
    result = _run_backup(tmp_path, command="drill-local")
    monkeypatch.delenv("BACKUP_TEST_CROSS_DEV_CHECK")
    assert result.returncode == 0, (tmp_path / "logs/pico-backup.log").read_text()
    assert f"DRILL_OK {_stamp(1)}" in (tmp_path / "logs/pico-backup.log").read_text()


def test_local_drill_and_corruption(tmp_path, monkeypatch):
    local = tmp_path / "pico-backup-local"
    (local / _stamp(1)).mkdir(parents=True)
    (local / _stamp(1) / "COMPLETE").touch()
    (local / _stamp(3)).mkdir()
    result = _run_backup(tmp_path, command="run-local", stamp=_stamp(2))
    assert result.returncode == 0, result.stderr
    daily = tmp_path / "logs/pico-backup-local-status.json"
    daily_before = daily.read_bytes()
    log = tmp_path / "logs/pico-backup.log"
    status = tmp_path / "logs/pico-backup-local-drill-status.json"
    folder = local / _stamp(2)
    src_dump = folder / "meili.dump"
    src_mongo = folder / "mongo.archive.gz"
    src_mongo_before = src_mongo.read_bytes()
    src_mongo_inode = src_mongo.stat().st_ino
    monkeypatch.setenv("BACKUP_TEST_HARDLINK_CHECK", str(src_dump))
    result = _run_backup(tmp_path, command="drill-local")
    monkeypatch.delenv("BACKUP_TEST_HARDLINK_CHECK")
    assert result.returncode == 0, log.read_text()
    assert src_dump.stat().st_nlink == 1
    assert f"DRILL_OK {_stamp(2)}" in log.read_text()
    assert "drill mongo:" in log.read_text() and "drill meili:" in log.read_text()
    before = status.read_bytes()
    assert json.loads(before)["state"] == "OK"
    result = _run_backup(tmp_path, command="drill-local", corrupt=True)
    assert result.returncode == 0 and "CORRUPT_CAUGHT sha256 mismatch" in log.read_text()
    assert status.read_bytes() == before
    assert not (tmp_path / "alert.log").exists()
    assert src_mongo.read_bytes() == src_mongo_before
    assert src_mongo.stat().st_ino == src_mongo_inode
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=folder, check=True)
    with (folder / "mongo.archive.gz").open("r+b") as archive:
        archive.write(b"x")
    result = _run_backup(tmp_path, command="drill-local")
    assert result.returncode == 1 and json.loads(status.read_bytes())["state"] == "FAIL"
    assert "sha256 mismatch" in (tmp_path / "alert.log").read_text()
    assert daily.read_bytes() == daily_before
    assert not list((tmp_path / "work").glob("drill-*"))
    _assert_local_only(tmp_path)


@pytest.mark.parametrize(("suffix", "command", "schedule"), [
    ("", "run-local", "*-*-* 02:10:00"),
    ("-watch", "watch", "hourly"),
    ("-drill", "drill-local", "Mon *-*-* 03:30:00 Asia/Shanghai"),
])
def test_local_backup_units(suffix, command, schedule):
    units = SCRIPT.parents[1] / "deploy/systemd"
    base = units / f"pico-backup-local{suffix}"
    service = base.with_suffix(".service").read_text()
    timer = base.with_suffix(".timer").read_text()
    assert f"ExecStart=/bin/bash /opt/pico/scripts/backup-pico.sh {command}" in service.splitlines()
    assert "PICO_BACKUP_REMOTE" not in service and "PICO_BACKUP_PROXY" not in service
    assert f"OnCalendar={schedule}" in timer and "Persistent=true" in timer
    if command == "watch":
        assert "Environment=PICO_BACKUP_STATUS_JSON=%h/logs/pico-backup-local-status.json" in service
    else:
        original = (units / f"pico-backup{suffix}.service").read_text()
        for line in original.splitlines():
            if line.startswith(("Nice=", "IOSchedulingClass=", "TimeoutStartSec=")):
                assert line in service.splitlines()


@pytest.mark.parametrize("keep", ["0", "-1", "bad"])
def test_local_invalid_keep_stops_before_packaging(tmp_path, monkeypatch, keep):
    monkeypatch.setenv("PICO_BACKUP_LOCAL_KEEP", keep)
    previous = tmp_path / "pico-backup-local" / _stamp(1) / "COMPLETE"
    previous.parent.mkdir(parents=True)
    previous.write_text(_stamp(1))
    result = _run_backup(tmp_path, command="run-local", stamp=_stamp(2))
    assert result.returncode == 1
    assert previous.read_text() == _stamp(1)
    assert not (tmp_path / "docker.log").exists()
    status = json.loads((tmp_path / "logs/pico-backup-local-status.json").read_text())
    assert status["state"] == "FAIL" and "PICO_BACKUP_LOCAL_KEEP" in status["detail"]
    assert status["detail"] in (tmp_path / "alert.log").read_text()


@pytest.mark.parametrize(("command", "status_name"), [
    ("run-local", "pico-backup-local-status.json"),
    ("drill-local", "pico-backup-local-drill-status.json"),
])
def test_local_unavailable_work_alerts(tmp_path, command, status_name):
    work = tmp_path / "work"
    work.touch()  # mkdir must fail even when the test runs as root
    result = _run_backup(tmp_path, command=command)
    assert result.returncode == 1
    status = json.loads((tmp_path / "logs" / status_name).read_text())
    assert status["state"] == "FAIL" and str(work) in status["detail"]
    assert status["detail"] in (tmp_path / "alert.log").read_text()
    assert not (tmp_path / "docker.log").exists()


def test_watch_with_unavailable_work(tmp_path):
    (tmp_path / "work").touch()
    status = tmp_path / "logs/pico-backup-local-status.json"
    result = _run_backup(tmp_path, command="watch", status_path=status)
    assert result.returncode == 0
    assert "last_stale_alert" in json.loads(status.read_text())
    assert (tmp_path / "alert.log").is_file()


@pytest.mark.parametrize("failure", ["open", "flush", "full_disk"])
def test_local_unwritable_status_alerts_before_rotation(tmp_path, failure):
    status = tmp_path / "logs/pico-backup-local-status.json"
    status.parent.mkdir()
    log_path = status.parent / "pico-backup.log"
    if failure == "open":
        status.mkdir()
    else:
        status.symlink_to("/dev/full")
    if failure == "full_disk":
        log_path.symlink_to("/dev/full")
    local = tmp_path / "pico-backup-local"
    for day in range(1, 4):
        (local / _stamp(day)).mkdir(parents=True)
        (local / _stamp(day) / "COMPLETE").write_text(_stamp(day))
    result = _run_backup(tmp_path, command="run-local", stamp=_stamp(4))
    assert result.returncode == 1, result.stderr
    assert f"cannot write OK to {status}" in (tmp_path / "alert.log").read_text()
    assert sorted(p.parent.name for p in local.glob("*/COMPLETE")) == [
        _stamp(day) for day in range(1, 5)
    ]
    if failure != "full_disk":
        log = log_path.read_text()
        assert f"cannot write FAIL to {status}" in log
        assert f"FAIL cannot write OK to {status}" in log
        assert f" OK {_stamp(4)}" not in log
    _assert_local_only(tmp_path)


@pytest.mark.parametrize("step", ["", "mongorestore"])
@pytest.mark.parametrize("full_log", [False, True])
def test_local_drill_full_status_disk_still_alerts(tmp_path, step, full_log):
    assert _run_backup(tmp_path, command="run-local", stamp=_stamp(1)).returncode == 0
    status = tmp_path / "logs/pico-backup-local-drill-status.json"
    status.symlink_to("/dev/full")
    log_path = status.parent / "pico-backup.log"
    if full_log:
        log_path.unlink()
        log_path.symlink_to("/dev/full")
    result = _run_backup(tmp_path, step, command="drill-local")
    assert result.returncode == 1, result.stderr
    if not full_log:
        log = log_path.read_text()
        assert "DRILL_OK" not in log
        assert f"cannot write FAIL to {status}" in log
    assert (step or f"cannot write OK to {status}") in (tmp_path / "alert.log").read_text()
    _assert_local_only(tmp_path)


@pytest.mark.parametrize("full", ["status", "log", "both"])
def test_stale_watch_full_disk_still_alerts(tmp_path, full):
    status = tmp_path / "logs/pico-backup-local-status.json"
    status.parent.mkdir()
    if full != "log":
        status.symlink_to("/dev/full")
    if full != "status":
        (status.parent / "pico-backup.log").symlink_to("/dev/full")
    result = _run_backup(tmp_path, command="watch", status_path=status)
    assert result.returncode != 0, result.stderr
    assert "pico-backup-local.timer" in (tmp_path / "alert.log").read_text()


@pytest.mark.parametrize("name", ["pico-backup-local", "pico-backup"])
def test_stale_watch_names_matching_timer(tmp_path, name):
    status = tmp_path / "logs" / f"{name}-status.json"
    status.parent.mkdir()
    status.write_text('{"last_ok":"2020-01-01T00:00:00+00:00"}')
    result = _run_backup(tmp_path, command="watch", status_path=status)
    assert result.returncode == 0
    assert f"systemctl --user status {name}.timer" in (tmp_path / "alert.log").read_text()
