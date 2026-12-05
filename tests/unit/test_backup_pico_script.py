"""Daily backup, restore drill, and local retention on upload failure."""

import gzip
import hashlib
import json
import os
import subprocess
import tarfile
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
    override="", ps_rc=0,
) -> subprocess.CompletedProcess[str]:
    commands = {
        "curl": "exit 0\n",
        "docker": """
set -eu
printf '%s\n' "$*" >>"$BACKUP_TEST_DOCKER_LOG"
if [[ "$1" == ps ]]; then
  printf '%s' "$BACKUP_TEST_NAMES"
  exit "$BACKUP_TEST_PS_RC"
fi
if [[ "$1" == inspect ]]; then echo fixture-image; exit 0; fi
if [[ "$*" == *'quick_check='* ]]; then echo 'quick_check=ok runs=1'; exit 0; fi
if [[ "$*" == *'countDocuments'* ]]; then echo 'conversations=1 messages=1'; exit 0; fi
if [[ "$*" == *'ping:1'* ]]; then echo 1; exit 0; fi
if [[ "$*" == *'/health'* ]]; then echo available; exit 0; fi
if [[ "$*" == *'/stats'* ]]; then echo '{"indexes":{"fixture":{"numberOfDocuments":1}}}'; exit 0; fi
if [[ "$1" == run ]]; then
  for arg; do
    case "$arg" in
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
        "rclone": """
if [[ "$1" == lsf ]]; then echo fixture/COMPLETE; exit 0; fi
shift 12
if [[ "$1" == copy && "$2" == gdrive:* ]]; then
  cp "$BACKUP_TEST_RESTORE/"* "$3/"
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
    restore.mkdir()
    for name in ("mongo.archive.gz", "pico.db.gz"):
        (restore / name).write_bytes(gzip.compress(b"fixture"))
    for name in ("pico-data.tgz", "teacher-disks.tgz", "librechat-files.tgz"):
        with tarfile.open(restore / name, "w:gz") as archive:
            archive.add(env_file, arcname="fixture")
    (restore / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n"
        for f in restore.iterdir()
    ))
    env = {
        **os.environ,
        "PICO_BACKUP_API_CONTAINER": override,
        "PICO_BACKUP_DRILL_STATUS": str(tmp_path / "drill-status.json"),
        "BACKUP_TEST_RESTORE": str(restore),
        "BACKUP_TEST_NAMES": names,
        "BACKUP_TEST_PS_RC": str(ps_rc),
        "BACKUP_TEST_DOCKER_LOG": str(tmp_path / "docker.log"),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PICO_BACKUP_ENV": str(env_file),
        "PICO_BACKUP_WORK": str(tmp_path / "work"),
        "PICO_BACKUP_KEEP_DIR": str(tmp_path / "keep"),
        "PICO_BACKUP_LOG_DIR": str(tmp_path / "logs"),
        "PICO_BACKUP_STATUS_JSON": str(tmp_path / "status.json"),
        "PICO_BACKUP_ALERT": str(tmp_path / "no-alert"),
        "PICO_BACKUP_REMOTE": "gdrive:fixture",
        "PICO_BACKUP_RCLONE": str(tmp_path / "rclone"),
        "PICO_BACKUP_RETRY_MAX": "1",
        "PICO_BACKUP_PART_MB": "128",
        "BACKUP_TEST_FAIL_STEP": fail_step,
    }
    return subprocess.run(
        ["bash", SCRIPT, command], env=env, capture_output=True, text=True, check=False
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
    result = _run_backup(tmp_path, command="watch", names="", ps_rc=1)
    assert result.returncode == 0
    assert not (tmp_path / "docker.log").exists()
