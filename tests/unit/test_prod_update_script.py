from __future__ import annotations

import json
import os
import select
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "prod-update.sh"
IMPL = ROOT / "scripts" / "prod-update.impl.sh"
SMOKE = ROOT / "scripts" / "e2e-smoke.sh"
EDU_LOCK = ROOT / "scripts" / "edu-accept-lock.sh"
FIRST_SCREEN = ROOT / "scripts" / "pico-first-screen-assets.sh"
RELIABILITY = ROOT / "tests" / "acceptance" / "reliability-live.sh"


# Windows: the `bash` on PATH is usually the WSL launcher, which cannot see C:/.
# Point PICO_TEST_BASH at Git Bash (C:\Program Files\Git\bin\bash.exe). CI is Linux.
BASH = os.environ.get("PICO_TEST_BASH") or "bash"


def _bash_path(path: Path) -> str:
    # Git bash on Windows treats backslashes as escapes; POSIX path works on both.
    return path.as_posix()


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _production_checkout(tmp_path: Path, *, legacy_bootstrap: bool = False) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    production = tmp_path / "production"
    _run("git", "init", "--bare", str(origin), cwd=tmp_path)
    _run("git", "init", "-b", "main", str(source), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=source)
    _run("git", "config", "user.name", "Pico CI", cwd=source)
    (source / "scripts").mkdir()
    bootstrap = source / "scripts" / SCRIPT.name
    if legacy_bootstrap:
        # Before --latest, the checkout required an explicit SHA even for automatic releases.
        bootstrap.write_text('[[ "${PICO_DEPLOY_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || exit 2\n')
    else:
        shutil.copy2(SCRIPT, bootstrap)
    shutil.copy2(IMPL, source / "scripts" / "prod-update.impl.sh")
    shutil.copy2(SMOKE, source / "scripts" / "e2e-smoke.sh")
    shutil.copy2(EDU_LOCK, source / "scripts" / "edu-accept-lock.sh")
    shutil.copy2(ROOT / "scripts/pico_ops_watch.py", source / "scripts/pico_ops_watch.py")
    shutil.copy2(FIRST_SCREEN, source / "scripts" / FIRST_SCREEN.name)
    (source / "docker-compose.host.yml").write_text("services: {}\n")
    (source / ".gitignore").write_text(".env\ndata/\n")
    _run("git", "add", ".", cwd=source)
    _run("git", "commit", "-m", "fixture", cwd=source)
    _run("git", "remote", "add", "origin", str(origin), cwd=source)
    _run("git", "push", "-u", "origin", "main", cwd=source)
    _run("git", "clone", "--branch", "main", str(origin), str(production), cwd=tmp_path)
    sha = _run("git", "rev-parse", "HEAD", cwd=production).stdout.strip()
    return production, sha


def _fake_runtime(
    tmp_path: Path,
    *,
    login_code: str = "200",
    login_network_fail: bool = False,
    login_failures_before_success: int = 0,
    reindex_http: str = "202",
    reindex_body: str = '{"ok":true,"queued":true,"mode":"incremental"}',
    meili_docs: int = 1,
    office_down: bool = False,
    leftover_volumes: tuple[str, ...] = (),
    volume_rm_fails: bool = False,
    inflight_health_polls: int = 0,
    edu_gw_down: bool = False,
    smoke_models_http: str = "200",
    first_asset_fails: bool = False,
    old_api_port: str | None = None,
    candidate_health: str = "current",
    candidate_logs_fail: bool = False,
    candidate_rm_fail: bool = False,
    listener_wrong_sha: bool = False,
    listener_stale_polls: int = 0,
    same_sha: bool = False,
    interrupted: str = "",
    api_unchanged: bool = False,
    old_api_name: str = "/pico-pico-api-1",
    new_api_name: str = "/pico-pico-api-2",
    live_health_body: str | None = None,
    live_health_http: str = "200",
    live_tip_body: str | None = None,
    live_tip_http: str = "200",
    track_live_sha: bool = False,
    running_api_sha: str | None = None, running_api_count: int = 1, running_api_mount: str | None = None,
    running_api_proof_env: str | None = "/run/pico-release/proof.json", proof_aware_live: bool = False,
) -> Path:
    """Install fake docker/ss/curl. Login returns only the HTTP status body (curl -w).

    Fake docker branches on the subcommand so the impl's own gates are exercised:
    the pico-office unix-socket probe (``docker exec <api-container> python3``),
    ``volume ls --filter label=…pico_office_sock`` and ``volume rm``.

    ``smoke_models_http``: status the fake ``/v1/models`` returns to the E2E
    smoke gate at the end of the impl (``500`` = one key flow broken).

    ``inflight_health_polls``: the first N ``/health`` calls report
    ``inflight_runs=2`` (teacher runs still owned by the old process); later
    calls report 0. The fake ``sleep`` is a no-op, so the impl's wait loop
    spins through its budget instantly.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "old-api-name").write_text(old_api_name)
    (bin_dir / "new-api-name").write_text(new_api_name)
    if office_down:
        (bin_dir / "office-down").write_text("1\n")
    if inflight_health_polls:
        (bin_dir / "inflight-polls").write_text(f"{inflight_health_polls}\n")
    if leftover_volumes:
        (bin_dir / "volumes").write_text("".join(f"{v}\n" for v in leftover_volumes))
    if volume_rm_fails:
        (bin_dir / "volume-rm-fail").write_text("1\n")
    if edu_gw_down:
        (bin_dir / "edu-gw-down").write_text("1\n")
    if first_asset_fails:
        (bin_dir / "first-asset-fails").touch()
    if old_api_port is not None:
        (bin_dir / "old-api-port").write_text(old_api_port)
    if listener_wrong_sha:
        (bin_dir / "listener-wrong-sha").touch()
    if listener_stale_polls:
        (bin_dir / "listener-stale-polls").write_text(f"{listener_stale_polls}\n")
    if same_sha:
        (bin_dir / "same-sha").touch()
    if api_unchanged:
        (bin_dir / "api-unchanged").touch()
    if interrupted:
        (bin_dir / "interrupted").write_text(interrupted)
        (bin_dir / "candidate-created").touch()
        if interrupted == "needs-rename":
            (bin_dir / "old-api-removed").touch()
    if live_health_body is not None:
        (bin_dir / "live-health-body").write_text(live_health_body)
        (bin_dir / "live-health-http").write_text(live_health_http)
    if live_tip_body is not None:
        (bin_dir / "live-tip-body").write_text(live_tip_body)
        (bin_dir / "live-tip-http").write_text(live_tip_http)
    if track_live_sha:
        (bin_dir / "track-live-sha").touch()
    if running_api_sha is not None:
        (bin_dir / "running-api-ids").write_text("".join(f"api-{i}\n" for i in range(running_api_count)))
        envs = [f"PICO_GIT_SHA={running_api_sha}", "PIPE_SECRET=a|b|c"] + ([f"PICO_RELEASE_PROOF_PATH={running_api_proof_env}"] if running_api_proof_env is not None else [])
        mounts = [{"Destination": "/run/pico-release", "Source": running_api_mount}] if running_api_mount is not None else []
        (bin_dir / "running-api-inspect").write_text(json.dumps({"State": {"Running": True}, "Config": {"Env": envs}, "Mounts": mounts}) + "\n")
        (bin_dir / "live-base-sha").write_text(running_api_sha)
    if proof_aware_live:
        (bin_dir / "proof-aware-live").touch()
        (bin_dir / "eval-live-sha").write_text(
            "#!/usr/bin/env python3\nimport json, os, re, sys\nfrom pathlib import Path\n"
            "h = Path(__file__).resolve().parent; b = (h / 'live-base-sha').read_text().strip() if (h / 'live-base-sha').exists() else os.environ.get('PICO_GIT_SHA', '')\n"
            "p = Path(os.environ.get('PICO_RELEASE_PROOF') or Path(os.environ.get('PICO_ROOT', '')) / 'data/pico-release/proof.json'); s = b\n"
            "if re.fullmatch(r'[0-9a-f]{40}', b) and p.is_file() and 0 < p.stat().st_size <= 4096:\n"
            "    try: d = json.loads(p.read_text(encoding='utf-8'))\n"
            "    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e: d = None; print(e, file=sys.stderr)\n"
            "    if isinstance(d, dict) and d.get('base_sha') == b and re.fullmatch(r'[0-9a-f]{40}', str(d.get('release_sha', ''))): s = d['release_sha']\nprint(s)\n"
        )
    (bin_dir / "docker").write_text(
        "#!/usr/bin/env bash\n"
        'here="$(cd "$(dirname "$0")" && pwd)"\n'
        'args="$*"\n'
        'printf "%s\\n" "$args" >>"$here/docker-commands"\n'
        'case "$args" in\n'
        '  "image inspect --format "*) echo sha256:current; exit 0 ;;\n'
        '  "image inspect "*)\n'
        '    if [ -f "$here/base-image-missing" ]; then exit 1; fi\n'
        "    exit 0 ;;\n"
        '  "pull "*)\n'
        '    printf \'%s\\n\' "${@: -1}" >>"$here/pulled"\n'
        '    if [ -f "$here/pull-fails" ]; then exit 1; fi\n'
        "    exit 0 ;;\n"
        '  "compose "*" build "*)\n'
        '    : >"$here/built"\n'
        '    if [ ! -f "$here/interrupted" ]; then rm -f "$here/candidate-created"; fi\n'
        "    exit 0 ;;\n"
        '  "compose "*" ps --all --quiet pico-api")\n'
        '    if [ -f "$here/old-api-port" ] && [ ! -f "$here/old-api-removed" ]; then echo old-api; fi\n'
        '    if [ -f "$here/candidate-created" ]; then echo new-api; fi\n'
        '    exit 0 ;;\n'
        '  "compose "*" ps --quiet pico-api-listener")\n'
        '    if [ -s "$here/old-api-port" ]; then echo listener; fi\n'
        '    exit 0 ;;\n'
        '  "compose "*" ps --quiet pico-api") [ -f "$here/running-api-ids" ] && cat "$here/running-api-ids"; exit 0 ;;\n'
        '  "inspect "*"{{json .}}"*) [ -f "$here/running-api-inspect" ] && cat "$here/running-api-inspect" || exit 1; exit 0 ;;\n'
        '  "compose "*" config --format json pico-api")\n'
        '    echo \'{"services":{"pico-api":{"image":"pico-api:fixture"}}}\'; exit 0 ;;\n'
        '  "compose "*" config --hash pico-api") echo "pico-api current"; exit 0 ;;\n'
        '  "inspect --format "*"pico.api.port"*" old-api") cat "$here/old-api-port"; exit 0 ;;\n'
        '  "inspect --format "*"pico.api.port"*" new-api")\n'
        '    if [ "$(cat "$here/old-api-port")" = 8769 ]; then echo 8770; else echo 8769; fi\n'
        '    exit 0 ;;\n'
        '  "inspect --format {{.Name}} old-api") cat "$here/old-api-name"; exit 0 ;;\n'
        '  "inspect --format {{.Name}} new-api") cat "$here/new-api-name"; exit 0 ;;\n'
        '  "rename "*)\n'
        '    current="$(cat "$here/$2-name")"\n'
        '    [ "${current#/}" != "$3" ] || exit 1\n'
        '    printf "/%s" "$3" >"$here/$2-name"; exit 0 ;;\n'
        '  "inspect --format "*"config-hash"*" old-api")\n'
        f'    echo "true sha256:current {"current" if api_unchanged else "previous"}"; exit 0 ;;\n'
        '  "inspect --format "*"config-hash"*" new-api") echo "true sha256:current current"; exit 0 ;;\n'
        '  "compose "*" up -d --no-deps "*)\n'
        '    if [ -n "${PICO_GIT_SHA:-}" ] && { [ -f "$here/track-live-sha" ] || [ -f "$here/proof-aware-live" ]; }; then\n'
        '      printf "%s" "$PICO_GIT_SHA" >"$here/live-sha"; printf "%s" "$PICO_GIT_SHA" >"$here/live-base-sha"\n'
        '    fi\n'
        '    exit 0 ;;\n'
        '  "compose "*" up --no-start "*" pico-api")\n'
        '    : >"$here/candidate-created"\n'
        '    rm -f "$here/interrupted"\n'
        '    exit 0 ;;\n'
        '  "exec listener nginx -c /etc/pico-api/nginx.conf -s reload") echo hup >>"$here/listener-reloads"; exit 0 ;;\n'
        '  "logs --tail 30 new-api")\n'
        f'    exit {1 if candidate_logs_fail else 0} ;;\n'
        '  "exec old-api curl "*)\n'
        '    sha=previous; if [ -f "$here/same-sha" ]; then sha="$PICO_GIT_SHA"; fi\n'
        '    port="${@: -1}"; port="${port%/health}"; port="${port##*:}"\n'
        '    printf \'{"ok":true,"git_sha":"%s","backend_port":%s}\' "$sha" "$port"\n'
        '    exit 0 ;;\n'
        '  "exec new-api curl "*)\n'
        '    if [ -f "$here/interrupted" ] && [ "$(cat "$here/interrupted")" = created ]; then exit 7; fi\n'
        '    sha="$PICO_GIT_SHA"; [ -f "$here/proof-aware-live" ] && { printf "%s" "$PICO_GIT_SHA" >"$here/live-base-sha"; sha="$("$here/eval-live-sha")"; }\n'
        f'    case "{candidate_health}" in\n'
        '      down) exit 7 ;;\n'
        '      wrong-sha) sha=previous ;;\n'
        '    esac\n'
        '    port="${@: -1}"; port="${port%/health}"; port="${port##*:}"\n'
        '    printf \'{"ok":true,"git_sha":"%s","backend_port":%s,"true_pi_binary_available":true}\' "$sha" "$port"\n'
        '    exit 0 ;;\n'
        '  "exec "*" python3 -c "*)\n'
        '    if [ -f "$here/office-down" ]; then exit 1; fi\n'
        "    exit 0 ;;\n"
        # edu-pico-gw gate: `docker run --rm -i --network edu-core_default alpine/socat… - TCP:edu-pico-gw:18765`
        '  "run "*"edu-pico-gw:18765/health"*)\n'
        '    : >"$here/edu-gw-probed"\n'
        '    if [ -f "$here/edu-gw-down" ]; then exit 1; fi\n'
        '    gw_sha="$PICO_GIT_SHA"; [ -f "$here/proof-aware-live" ] && gw_sha="$("$here/eval-live-sha")"\n'
        '    printf \'{"ok":true,"git_sha":"%s"}\' "$gw_sha"\n'
        "    exit 0 ;;\n"
        '  "rm new-api"|"rm -f new-api")\n'
        f'    if [ {int(candidate_rm_fail)} = 1 ]; then echo "candidate rm failed" >&2; exit 1; fi\n'
        '    rm -f "$here/candidate-created"\n'
        '    exit 0 ;;\n'
        '  "rm old-api") touch "$here/old-api-removed"; exit 0 ;;\n'
        '  "rm -f "*)\n'
        '    printf \'%s\\n\' "${@: -1}" >>"$here/removed"\n'
        "    exit 0 ;;\n"
        '  "volume ls "*)\n'
        '    if [ -f "$here/volumes" ]; then cat "$here/volumes"; fi\n'
        "    exit 0 ;;\n"
        '  "volume rm "*)\n'
        '    if [ -f "$here/volume-rm-fail" ]; then exit 1; fi\n'
        '    printf \'%s\\n\' "${@: -1}"\n'
        '    : >"$here/volume-removed"\n'
        "    exit 0 ;;\n"
        "esac\n"
        "exit 0\n"
    )
    (bin_dir / "ss").write_text("#!/usr/bin/env bash\nexit 0\n")
    (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
    if login_network_fail:
        login_body = "  */login) exit 7 ;;\n"
    elif login_failures_before_success:
        login_body = (
            "  */login)\n"
            "    state=\"$(dirname \"$0\")/login-attempts\"\n"
            "    attempts=0\n"
            "    if [ -f \"$state\" ]; then read -r attempts <\"$state\"; fi\n"
            "    attempts=$((attempts + 1))\n"
            "    printf '%s' \"$attempts\" >\"$state\"\n"
            f"    if [ \"$attempts\" -le {login_failures_before_success} ]; then "
            "printf '000'; exit 7; fi\n"
            f"    printf '%s' '{login_code}'\n"
            "    ;;\n"
        )
    else:
        # Real prod-update uses: curl -o /dev/null -w "%{http_code}" …/login
        login_body = f"  */login) printf '%s' '{login_code}' ;;\n"
    # Keep reindex JSON free of single quotes so the fake curl stays simple.
    assert "'" not in reindex_body
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        "out_file=\"\"\n"
        "format=\"\"\n"
        "args=(\"$@\")\n"
        "i=0\n"
        "while [ \"$i\" -lt \"${#args[@]}\" ]; do\n"
        '  case "${args[$i]}" in\n'
        '    -o|--output) i=$((i + 1)); out_file="${args[$i]}" ;;\n'
        '    --write-out) i=$((i + 1)); format="${args[$i]}" ;;\n'
        '  esac\n'
        "  i=$((i + 1))\n"
        "done\n"
        'here="$(dirname "$0")"\n'
        'url="${@: -1}"\n'
        'case "$url:$format" in\n'
        '  https://pico.aivia.asia/login:*|https://pico.aivia.asia/assets/*:*|\\\n'
        '  https://pico.aivia.asia/api/pico/tip:*time_total*)\n'
        '    printf "%s\n" "$*" >>"$here/public-requests" ;;\n'
        'esac\n'
        "case \"${*: -1}\" in\n"
        '  https://pico.aivia.asia/login)\n'
        '    cat >"$out_file" <<\'HTML\'\n'
        '<script src="/assets/main.abc.js"></script>\n'
        '<script data-src="/assets/legacy.def.js"></script>\n'
        '<link rel="modulepreload" href="/assets/main.abc.js">\n'
        '<link rel="stylesheet" href="/assets/main.ghi.css">\n'
        'HTML\n'
        "    printf '200 0.1' ;;\n"
        '  https://pico.aivia.asia/assets/*)\n'
        '    if [[ "$url" == */main.abc.js && -f "$here/first-asset-fails" ]]; then exit 28; fi\n'
        '    cached=MISS\n'
        '    state="$here/${url##*/}.cache"\n'
        '    if [ -f "$state" ]; then cached=HIT; fi\n'
        "    if [[ \"$*\" == *'Accept-Encoding: gzip, deflate, br, zstd'* ]]; then\n"
        '      touch "$state"\n'
        '    fi\n'
        "    printf '200\\tapplication/octet-stream'\n"
        '    if [[ "$format" == *%header* ]]; then printf \'\\t%s\' "$cached"; fi ;;\n'
        "  */health)\n"
        "    here=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
        "    if [ -f \"$here/proof-aware-live\" ]; then\n"
        "      s=\"$(\"$here/eval-live-sha\")\"; hb=\"$(printf '{\"ok\":true,\"service\":\"pico-api\",\"git_sha\":\"%s\",\"revision\":\"%s\",\"backend_port\":8769,\"true_pi_binary_available\":true}' \"$s\" \"$s\")\"\n"
        "      if [ -n \"$out_file\" ]; then printf '%s' \"$hb\" >\"$out_file\"; printf '200'; else printf '%s' \"$hb\"; fi; exit 0\n"
        "    fi\n"
        "    if [ -f \"$here/live-health-body\" ] && [ -z \"${PICO_GIT_SHA:-}\" ]; then\n"
        "      code=\"$(cat \"$here/live-health-http\")\"\n"
        "      if [ -n \"$out_file\" ]; then cp \"$here/live-health-body\" \"$out_file\"; printf '%s' \"$code\";\n"
        "      else cat \"$here/live-health-body\"; fi\n"
        "      [ \"$code\" = \"000\" ] && exit 7\n"
        "      exit 0\n"
        "    fi\n"
        "    if [ -f \"$here/track-live-sha\" ] && [ -z \"${PICO_GIT_SHA:-}\" ]; then\n"
        "      live_sha=\"$(cat \"$here/live-sha\" 2>/dev/null || echo old)\"\n"
        "      hb=\"$(printf '{\"ok\":true,\"service\":\"pico-api\",\"git_sha\":\"%s\",\"revision\":\"%s\",\"backend_port\":8769,\"true_pi_binary_available\":true}' \"$live_sha\" \"$live_sha\")\"\n"
        "      if [ -n \"$out_file\" ]; then printf '%s' \"$hb\" >\"$out_file\"; printf '200'; else printf '%s' \"$hb\"; fi\n"
        "      exit 0\n"
        "    fi\n"
        "    inflight_field=\"\"\n"
        "    if [ -f \"$here/inflight-polls\" ]; then\n"
        "      read -r left <\"$here/inflight-polls\"\n"
        "      if [ \"$left\" -gt 0 ]; then\n"
        "        inflight_field='\"inflight_runs\":2,'\n"
        "        printf '%s' \"$((left - 1))\" >\"$here/inflight-polls\"\n"
        "      else\n"
        "        inflight_field='\"inflight_runs\":0,'\n"
        "      fi\n"
        "    fi\n"
        '    sha="$PICO_GIT_SHA"\n'
        '    port=8769; old_port=\'\'\n'
        '    if [ -f "$here/old-api-port" ]; then old_port="$(cat "$here/old-api-port")"; fi\n'
        '    if [ "$old_port" = 8769 ]; then port=8770; fi\n'
        '    if [ -f "$here/api-unchanged" ]; then port="$old_port"; fi\n'
        '    if [ "$url" = http://127.0.0.1:18765/health ] && [[ "$*" = "-fsS "* ]]; then\n'
        '      echo "verify listener health" >>"$here/docker-commands"\n'
        '      if [ -f "$here/interrupted" ] && [ "$(cat "$here/interrupted")" = created ]; then\n'
        '        sha=previous; port="$old_port"\n'
        '      fi\n'
        '      if [ -f "$here/listener-stale-polls" ] && [ -f "$here/listener-reloads" ]; then\n'
        '        read -r left <"$here/listener-stale-polls"\n'
        '        if [ "$left" -gt 0 ]; then\n'
        '          sha=previous\n'
        '          if [ -f "$here/same-sha" ]; then sha="$PICO_GIT_SHA"; fi\n'
        '          port="$old_port"\n'
        '          echo "$((left - 1))" >"$here/listener-stale-polls"\n'
        '        fi\n'
        '      fi\n'
        '    fi\n'
        '    if [ -f "$here/listener-wrong-sha" ] && [ -f "$here/listener-reloads" ]; then\n'
        '      if [ "$(wc -l < "$here/listener-reloads")" = 1 ]; then sha=bad;\n'
        '      elif [ ! -f "$here/rollback-probed" ]; then touch "$here/rollback-probed"; sha=bad;\n'
        '      else sha=previous; port="$old_port"; fi\n'
        '    fi\n'
        "    health_body=\"$(printf '{\"ok\":true,\"service\":\"pico-api\",\"git_sha\":\"%s\",\"backend_port\":%s,%s"
        "\"true_pi_binary_available\":true,"
        "\"true_pi_package_pin\":\"@earendil-works/pi-coding-agent@0.84.4\"}' "
        "\"$sha\" \"$port\" \"$inflight_field\")\"\n"
        # impl reads /health from stdout; the smoke gate uses `-o file -w %{http_code}`.
        "    if [ -n \"$out_file\" ]; then printf '%s' \"$health_body\" >\"$out_file\"; printf '200'; "
        "else printf '%s' \"$health_body\"; fi ;;\n"
        "  */kb/reindex-all|*/kb/reindex-all?force=1)\n"
        '    printf "%s\n" "$*" >>"$here/reindex-requests";\n'
        "    if [ -n \"$out_file\" ]; then printf '%s' '"
        + reindex_body
        + "' >\"$out_file\"; fi\n"
        "    printf '%s' '"
        + reindex_http
        + "'\n"
        "    ;;\n"
        "  */indexes/pico_materials/stats)\n"
        f"    printf '%s' '{{\"numberOfDocuments\":{meili_docs},\"isIndexing\":true}}' "
        '>"$out_file"\n'
        "    printf '200' ;;\n"
        + login_body
        # ---- E2E smoke gate endpoints (scripts/e2e-smoke.sh --prod) ----
        + "  */api/pico/tip)\n"
        "    if [ -f \"$here/proof-aware-live\" ]; then\n"
        "      s=\"$(\"$here/eval-live-sha\")\"; [ -n \"$out_file\" ] && printf '{\"ok\":true,\"service\":\"pico-api\",\"git_sha\":\"%s\",\"revision\":\"%s\"}' \"$s\" \"$s\" >\"$out_file\"\n"
        "      if [[ \"$format\" == *time_total* ]]; then printf '200 0.1'; else printf '200'; fi; exit 0\n"
        "    fi\n"
        "    if [ -f \"$here/live-tip-body\" ] && [ -z \"${PICO_GIT_SHA:-}\" ]; then\n"
        "      code=\"$(cat \"$here/live-tip-http\")\"\n"
        "      if [ -n \"$out_file\" ]; then cp \"$here/live-tip-body\" \"$out_file\"; printf '%s' \"$code\";\n"
        "      else cat \"$here/live-tip-body\"; fi\n"
        "      [ \"$code\" = \"000\" ] && exit 7\n"
        "      exit 0\n"
        "    fi\n"
        "    if [ -f \"$here/track-live-sha\" ] && [ -z \"${PICO_GIT_SHA:-}\" ]; then\n"
        "      live_sha=\"$(cat \"$here/live-sha\" 2>/dev/null || echo old)\"\n"
        "      [ -n \"$out_file\" ] && printf '{\"ok\":true,\"service\":\"pico-api\",\"git_sha\":\"%s\",\"revision\":\"%s\"}' \"$live_sha\" \"$live_sha\" >\"$out_file\"\n"
        "      if [[ \"$format\" == *time_total* ]]; then printf '200 0.1'; else printf '200'; fi\n"
        "      exit 0\n"
        "    fi\n"
        "    [ -n \"$out_file\" ] && printf '{\"ok\":true,\"git_sha\":\"%s\"}' \"$PICO_GIT_SHA\" >\"$out_file\"\n"
        "    if [[ \"$format\" == *time_total* ]]; then printf '200 0.1'; else printf '200'; fi ;;\n"
        "  */api/config)\n"
        "    [ -n \"$out_file\" ] && printf '{\"appTitle\":\"Pico\"}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        "  */v1/me)\n"
        "    case \"$*\" in\n"
        "      *Authorization*)\n"
        "        [ -n \"$out_file\" ] && printf '{\"school_id\":\"smoke-school\",\"membership_id\":\"smoke-e2e\",\"scopes\":[\"ai:read\"]}' >\"$out_file\"\n"
        "        printf '200' ;;\n"
        "      *)\n"
        "        [ -n \"$out_file\" ] && printf '{\"detail\":\"auth.missing\"}' >\"$out_file\"\n"
        "        printf '401' ;;\n"
        "    esac ;;\n"
        "  */v1/models)\n"
        "    [ -n \"$out_file\" ] && printf '{\"data\":[{\"id\":\"pico-fast\"}]}' >\"$out_file\"\n"
        "    printf '" + smoke_models_http + "' ;;\n"
        "  */v1/skills/catalog)\n"
        "    [ -n \"$out_file\" ] && printf '{\"skills\":[{\"id\":\"skill-deliverable\"}]}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        "  */v1/tools)\n"
        "    [ -n \"$out_file\" ] && printf '{\"tools\":[]}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        "  */v1/tasks)\n"
        "    [ -n \"$out_file\" ] && printf '{\"tasks\":[]}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        "  */v1/usage/summary)\n"
        "    [ -n \"$out_file\" ] && printf '{\"billing\":false,\"schema\":\"pico.usage.v1\",\"days\":[]}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        "  */v1/my/folders)\n"
        "    [ -n \"$out_file\" ] && printf '{\"folders\":[]}' >\"$out_file\"\n"
        "    printf '200' ;;\n"
        + "esac\n"
    )
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    return bin_dir


def _advance_origin_main(tmp_path: Path, production: Path) -> str:
    updater = tmp_path / "updater"
    origin = _run("git", "remote", "get-url", "origin", cwd=production).stdout.strip()
    _run("git", "clone", "--branch", "main", origin, str(updater), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=updater)
    _run("git", "config", "user.name", "Pico CI", cwd=updater)
    (updater / "tip.txt").write_text("new main tip\n")
    _run("git", "add", "tip.txt", cwd=updater)
    _run("git", "commit", "-m", "advance main", cwd=updater)
    _run("git", "push", "origin", "main", cwd=updater)
    return _run("git", "rev-parse", "HEAD", cwd=updater).stdout.strip()


def _run_prod_update(
    production: Path, sha: str, bin_dir: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    command = [BASH, _bash_path(production / "scripts" / SCRIPT.name), *args]
    return _run_deploy(production, sha, bin_dir, command)


def _run_deploy(
    production: Path, sha: str, bin_dir: Path, command: list[str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        env={
            **os.environ,
            "PATH": f"{_bash_path(bin_dir)}{os.pathsep}{os.environ['PATH']}",
            "PICO_ROOT": _bash_path(production),
            "PICO_DEPLOY_SHA": sha,
            # Never share the host lock with a real deploy on this machine.
            "PICO_DEPLOY_LOCK": _bash_path(production.parent / "deploy.lock"),
            "PICO_RELEASE_PROOF_LOCK": _bash_path(production.parent / "proof.lock"),
            "PICO_ACCEPT_LOCK": _bash_path(production.parent / "pico-acceptance.lock"),
            # Nor the edu-core pico group lock (#1858): a fixture dir.
            "PICO_EDU_ACCEPT_LOCK": _bash_path(production.parent / "no-edu-core" / "groups" / "pico.lock"),
            # E2E smoke gate: the host reads PICO_OPENAI_PROXY_KEY from /opt/pico/.env.
            "PICO_SMOKE_KEY": "smoke-fixture-key",
            "PICO_OPS_ENV_TRAIL": str(production.parent / "env-trail"),
            "PICO_OPS_ENV_SNAPSHOT": str(production.parent / "env-snapshot"),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_prod_update_requires_full_sha(tmp_path: Path) -> None:
    result = subprocess.run(
        [BASH, _bash_path(SCRIPT)],
        env={**os.environ, "PICO_DEPLOY_SHA": "abc"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 2
    assert "full 40-character commit SHA" in result.stderr


def test_prod_update_deploys_exact_clean_main_sha(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert f"health.git_sha exact match: {sha}" in result.stdout
    assert "ui_login=200" in result.stdout
    assert "smoke 12/12 PASS (prod)" in result.stdout
    assert "[pico] e2e smoke ok" in result.stdout
    assert "[pico] done" in result.stdout


def test_prod_update_switches_healthy_candidate_then_drains_and_stops_old(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text("PICO_API_BACKEND_PORT=8769\n")
    bin_dir = _fake_runtime(tmp_path, old_api_port="8769")
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    create = "compose -f docker-compose.host.yml up --no-start --no-deps --no-recreate "
    order = [
        create + "--scale pico-api=2 pico-api",
        "start new-api",
        "exec new-api curl -fsS --max-time 2 http://127.0.0.1:8770/health",
        "exec listener nginx -c /etc/pico-api/nginx.conf -s reload",
        "verify listener health",
        "exec listener sh -c ",
        "stop old-api",
        "rm old-api",
        "rename new-api pico-pico-api-1",
    ]
    offsets = [commands.index(command) for command in order]
    assert offsets == sorted(offsets)
    assert "proxy_pass 127.0.0.1:8770;" in (
        production / "data/pico-api-listener/nginx.conf"
    ).read_text()
    assert "PICO_API_BACKEND_PORT=8770" in (production / ".env").read_text().splitlines()
    trail = (tmp_path / "env-trail").read_text()
    assert "[env-set] PICO_API_BACKEND_PORT: 8769 -> 8770" in trail
    assert f"Why: API handoff for {sha}" in trail


@pytest.mark.parametrize("old_port", ["18769", "18770"])
def test_prod_update_moves_api_below_ephemeral_ports(tmp_path: Path, old_port: str) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text(f"PICO_API_BACKEND_PORT={old_port}\n")
    bin_dir = _fake_runtime(tmp_path, old_api_port=old_port)
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert "exec new-api curl -fsS --max-time 2 http://127.0.0.1:8769/health" in commands
    assert commands.index("start new-api") < commands.index("stop old-api")
    assert "PICO_API_BACKEND_PORT=8769" in (production / ".env").read_text().splitlines()


def test_prod_update_waits_for_new_sha_after_async_reload(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="8769", listener_stale_polls=1, same_sha=True)
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    probes = [i for i, command in enumerate(commands) if command == "verify listener health"]
    assert len(probes) == 2 and probes[-1] < commands.index("exec listener sh -c ")


@pytest.mark.parametrize(("candidate_health", "exit_code"), [("down", 4), ("wrong-sha", 5)])
@pytest.mark.parametrize("candidate_logs_fail", [False, True])
def test_prod_update_keeps_old_when_candidate_is_unhealthy(
    tmp_path: Path, candidate_health: str, exit_code: int, candidate_logs_fail: bool,
) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path, old_api_port="8770", candidate_health=candidate_health,
        candidate_logs_fail=candidate_logs_fail,
    )
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == exit_code
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert "exec new-api curl -fsS --max-time 2 http://127.0.0.1:8769/health" in commands
    assert "rm -f new-api" in commands
    assert "stop old-api" not in commands
    assert "exec listener nginx -c /etc/pico-api/nginx.conf -s reload" not in commands


@pytest.mark.parametrize("candidate_logs_fail", [False, True])
def test_prod_update_first_migration_restores_legacy_container_if_candidate_fails(
    tmp_path: Path, candidate_logs_fail: bool,
) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path, old_api_port="", candidate_health="down", candidate_logs_fail=candidate_logs_fail,
    )
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 4
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert commands.index("stop old-api") < commands.index("start new-api")
    assert commands.index("stop new-api") < commands.index("start old-api")
    assert commands.index("start old-api") < commands.index("rm new-api")
    assert "rm old-api" not in commands


def test_prod_update_restores_listener_when_new_route_fails(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="8770", listener_wrong_sha=True)
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 5
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    reloads = [i for i, command in enumerate(commands) if command == "exec listener nginx -c /etc/pico-api/nginx.conf -s reload"]
    assert len(reloads) == 2 and reloads[1] < commands.index("stop new-api")
    assert reloads[0] < commands.index("verify listener health") < reloads[1]
    assert commands[reloads[1]:commands.index("stop new-api")].count("verify listener health") == 2
    assert "exec listener sh -c " not in commands[:reloads[1]]
    assert commands.index("stop new-api") < commands.index("rm new-api")
    assert "stop old-api" not in commands
    assert "proxy_pass 127.0.0.1:8770;" in (
        production / "data/pico-api-listener/nginx.conf"
    ).read_text()


def test_prod_update_restores_legacy_before_failed_candidate_removal(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="", candidate_health="down", candidate_rm_fail=True)
    result = _run_prod_update(production, sha, bin_dir)
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert commands.index("stop new-api") < commands.index("start old-api")
    assert commands.index("start old-api") < commands.index("rm new-api")
    assert "candidate rm failed" in result.stderr


def test_prod_update_can_reap_created_candidate_on_retry(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="8769", interrupted="created")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert commands.index("rm new-api") < commands.index("start new-api")
    assert commands.index("start new-api") < commands.index("stop old-api")


def test_prod_update_finishes_interrupted_cutover_on_retry(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text("PICO_API_BACKEND_PORT=8769\n")
    bin_dir = _fake_runtime(tmp_path, old_api_port="8769", interrupted="switched")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert commands.index("stop old-api") < commands.index("rename new-api pico-pico-api-1")
    assert "stop new-api" not in commands
    assert "start new-api" not in commands
    assert "PICO_API_BACKEND_PORT=8770" in (production / ".env").read_text().splitlines()


def test_prod_update_restores_name_after_interrupted_retirement(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="8769", interrupted="needs-rename")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert "rename new-api pico-pico-api-1" in commands
    assert "start new-api" not in commands


def test_prod_update_leaves_unchanged_api_running(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, old_api_port="8770", api_unchanged=True)
    result = _run_prod_update(production, sha, bin_dir)

    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert not any(line.startswith(("start ", "stop ", "kill ", "exec listener nginx ")) for line in commands)


@pytest.mark.parametrize("first_asset_fails", [False, True])
def test_prod_update_warms_first_screen_for_first_acceptance(
    tmp_path: Path, first_asset_fails: bool
) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, first_asset_fails=first_asset_fails)
    deploy = _run_prod_update(production, sha, bin_dir)
    expected_count = 2 if first_asset_fails else 3
    expected_status = 1 if first_asset_fails else 0
    assert deploy.returncode == expected_status, deploy.stderr
    assert "[pico] e2e smoke ok" in deploy.stdout
    assert f"Edge cache warmup fetched {expected_count}/3 bundles" in deploy.stdout
    public_requests = bin_dir / "public-requests"
    deploy_requests = public_requests.read_text().splitlines()
    asset_urls = [
        "https://pico.aivia.asia/assets/main.abc.js",
        "https://pico.aivia.asia/assets/legacy.def.js",
        "https://pico.aivia.asia/assets/main.ghi.css",
    ]
    assert [request.rsplit(" ", 1)[1] for request in deploy_requests] == [
        "https://pico.aivia.asia/login",
        *asset_urls,
    ]
    assert "--max-time 10 " in deploy_requests[0]
    assert all("--proxy http://127.0.0.1:7893 " in request for request in deploy_requests)
    for request in deploy_requests[1:]:
        assert "Accept-Encoding: gzip, deflate, br, zstd" in request
        assert "--compressed" not in request

    acceptance = subprocess.run(
        [BASH, _bash_path(RELIABILITY)],
        env={
            **os.environ,
            "PATH": f"{_bash_path(bin_dir)}{os.pathsep}{os.environ['PATH']}",
            "PICO_PUBLIC_BASE": "https://pico.aivia.asia",
            "PICO_GIT_SHA": sha,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert acceptance.returncode == expected_status, acceptance.stderr
    assert f"Edge cache served {expected_count}/3 bundles" in acceptance.stdout
    acceptance_requests = public_requests.read_text().splitlines()[len(deploy_requests):]
    assert [request.rsplit(" ", 1)[1] for request in acceptance_requests] == [
        "https://pico.aivia.asia/login",
        "https://pico.aivia.asia/api/pico/tip",
        *asset_urls,
    ]
    assert all("--max-time 3 " in request for request in acceptance_requests[:2])
    if first_asset_fails:
        assert "FAIL edge cache /assets/main.abc.js" in deploy.stderr
        assert "FAIL edge cache /assets/main.abc.js" in acceptance.stderr
        assert "[pico] done" not in deploy.stdout


def test_prod_update_fails_when_e2e_smoke_fails(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, smoke_models_http="500")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 16
    assert "FAIL models" in result.stdout
    assert "smoke 11/12 FAIL (prod)" in result.stdout
    assert "e2e smoke failed" in result.stderr
    assert f"rollback: PICO_DEPLOY_SHA={sha} bash /opt/pico/scripts/prod-update.sh" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_fails_when_smoke_script_missing_from_tree(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    # A deploy tree without the smoke script cannot prove itself; the impl must refuse.
    (production / "scripts" / "e2e-smoke.sh").unlink()
    _run("git", "config", "user.email", "ci@pico.local", cwd=production)
    _run("git", "config", "user.name", "Pico CI", cwd=production)
    _run("git", "commit", "-qam", "drop smoke", cwd=production)
    _run("git", "push", "-q", "origin", "HEAD:main", cwd=production)
    sha = _run("git", "rev-parse", "HEAD", cwd=production).stdout.strip()
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path))
    assert result.returncode == 16
    assert "e2e-smoke.sh missing" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_stale_origin_main_after_fetch(tmp_path: Path) -> None:
    production, _ = _production_checkout(tmp_path)
    new_sha = _advance_origin_main(tmp_path, production)
    _run(
        "git",
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/preview:refs/remotes/origin/preview",
        cwd=production,
    )
    result = _run_prod_update(production, new_sha, _fake_runtime(tmp_path))
    assert result.returncode == 3
    assert "origin/main did not advance to the fetched main tip" in result.stderr
    assert f"FETCH_HEAD={new_sha}" in result.stderr
    assert "+refs/heads/preview:refs/remotes/origin/preview" in result.stderr
    assert "git config --replace-all remote.origin.fetch" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_preview_refspec_even_when_tip_matches(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    _run(
        "git",
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/preview:refs/remotes/origin/preview",
        cwd=production,
    )
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path))
    assert result.returncode == 3
    assert "remote.origin.fetch does not track main as origin/main" in result.stderr
    assert "git config --replace-all remote.origin.fetch" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_allows_older_main_sha_as_rollback(tmp_path: Path) -> None:
    production, old_sha = _production_checkout(tmp_path)
    new_sha = _advance_origin_main(tmp_path, production)
    result = _run_prod_update(production, old_sha, _fake_runtime(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "deploying older main SHA (rollback)" in result.stderr
    assert f"requested={old_sha} origin/main={new_sha}" in result.stderr
    assert "[pico] done" in result.stdout


def test_prod_update_refuses_sha_not_on_main(tmp_path: Path) -> None:
    production, _ = _production_checkout(tmp_path)
    updater = tmp_path / "side"
    origin = _run("git", "remote", "get-url", "origin", cwd=production).stdout.strip()
    _run("git", "clone", "--branch", "main", origin, str(updater), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=updater)
    _run("git", "config", "user.name", "Pico CI", cwd=updater)
    _run("git", "checkout", "-b", "feat/side", cwd=updater)
    (updater / "side.txt").write_text("not on main\n")
    _run("git", "add", "side.txt", cwd=updater)
    _run("git", "commit", "-m", "side", cwd=updater)
    side_sha = _run("git", "rev-parse", "HEAD", cwd=updater).stdout.strip()
    _run("git", "push", "origin", "feat/side", cwd=updater)
    _run("git", "fetch", "origin", "feat/side", cwd=production)
    result = _run_prod_update(production, side_sha, _fake_runtime(tmp_path))
    assert result.returncode == 3
    assert "requested SHA is not on origin/main" in result.stderr
    assert "[pico] done" not in result.stdout


@pytest.mark.parametrize("failures", [2, 30, 59])
def test_prod_update_retries_transient_login_network_failure(tmp_path: Path, failures: int) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, login_failures_before_success=failures)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "UI not ready attempt=1/60 status=000" in result.stderr
    assert f"UI ready attempt={failures + 1}/60" in result.stdout
    assert "ui_login=200" in result.stdout


def test_prod_update_refuses_dirty_worktree(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / "local-note.txt").write_text("do not hide me\n")
    result = subprocess.run(
        [BASH, _bash_path(production / "scripts" / "prod-update.sh")],
        env={
            **os.environ,
            "PICO_ROOT": _bash_path(production),
            "PICO_DEPLOY_SHA": sha,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 2
    assert "worktree has local changes" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_rejects_partial_login_200(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    curl = bin_dir / "curl"
    curl.write_text(
        curl.read_text().replace("*/login) printf '%s' '200'", "*/login) echo 200; exit 18")
    )
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 7
    assert "last_status=200" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_login_http_404(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, login_code="404")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 7
    assert "UI /login did not become ready after 60 attempts" in result.stderr
    assert "last_status=404" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_login_http_502(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, login_code="502")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 7
    assert "UI /login did not become ready after 60 attempts" in result.stderr
    assert "last_status=502" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_login_network_failure(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, login_network_fail=True)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 7
    assert "UI /login did not become ready after 60 attempts" in result.stderr
    assert "last_status=000" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_kb_reindex_failure(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path,
        reindex_http="403",
        reindex_body='{"detail":{"code":"forbidden","message":"loopback only"}}',
    )
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 10
    assert "kb reindex-all failed" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_requires_enqueue_acknowledgment(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, reindex_body='{"ok":true,"queued":false}')
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 10
    assert "kb reindex was not queued" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_accepts_reindex_already_running(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path,
        reindex_body='{"ok":true,"queued":true,"mode":"incremental","already_running":true}',
    )
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "[pico] meili docs=1" in result.stdout
    assert "smoke 12/12 PASS (prod)" in result.stdout


def test_prod_update_rejects_empty_meili_index_after_enqueue(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, meili_docs=0)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 10
    assert "kb reindex queued mode=incremental" in result.stdout
    assert "Meili has 0 documents" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_force_enqueues_only_one_rebuild(tmp_path: Path, monkeypatch) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, reindex_body='{"ok":true,"queued":true,"mode":"full"}')
    monkeypatch.setenv("PICO_KB_REINDEX_FORCE", "1")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "kb reindex queued mode=full" in result.stdout
    requests = (bin_dir / "reindex-requests").read_text().splitlines()
    assert len(requests) == 1
    assert "--max-time 8 -X POST" in requests[0]
    assert requests[0].endswith("/v1/kb/reindex-all?force=1")
    assert "smoke 12/12 PASS (prod)" in result.stdout


@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize("env_key", ["", "environment-proxy-fixture-key-at-least-32-bytes"])
def test_prod_update_reindex_sends_proxy_key_without_logging_it(
    tmp_path: Path, monkeypatch, quote: str, env_key: str,
) -> None:
    production, sha = _production_checkout(tmp_path)
    file_key = "dotenv-proxy-fixture-key-at-least-32-bytes"
    (production / ".env").write_text(f"PICO_OPENAI_PROXY_KEY={quote}{file_key}{quote}\n")
    monkeypatch.setenv("PICO_OPENAI_PROXY_KEY", env_key)
    bin_dir = _fake_runtime(tmp_path)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    requests = (bin_dir / "reindex-requests").read_text().splitlines()
    assert len(requests) == 1
    assert f"-H Authorization: Bearer {env_key or file_key} " in requests[0]
    assert quote == "" or f"Bearer {quote}" not in requests[0]
    for key in (file_key, env_key):
        if key:
            assert key not in result.stdout + result.stderr


def test_prod_update_ui_readiness_uses_librechat_url_default(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "UI readiness: waiting for http://127.0.0.1:18088/login HTTP 200" in result.stdout
    assert "8080/login" not in result.stdout
    assert "kb reindex queued mode=incremental" in result.stdout


def test_prod_update_ui_readiness_honors_librechat_url_override(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    result = subprocess.run(
        [BASH, _bash_path(production / "scripts" / "prod-update.sh")],
        env={
            **os.environ,
            "PATH": f"{_bash_path(bin_dir)}{os.pathsep}{os.environ['PATH']}",
            "PICO_ROOT": _bash_path(production),
            "PICO_DEPLOY_SHA": sha,
            "LIBRECHAT_URL": "http://127.0.0.1:19999",
            "PICO_SMOKE_KEY": "smoke-fixture-key",
            "PICO_DEPLOY_LOCK": _bash_path(tmp_path / "deploy.lock"),
            "PICO_ACCEPT_LOCK": _bash_path(tmp_path / "pico-acceptance.lock"),
            "PICO_EDU_ACCEPT_LOCK": _bash_path(tmp_path / "no-edu-core" / "acceptance.lock"),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "UI readiness: waiting for http://127.0.0.1:19999/login HTTP 200" in result.stdout


def test_prod_update_generates_hook_token_when_missing() -> None:
    text = IMPL.read_text(encoding="utf-8")
    assert "PICO_HOOK_SERVICE_TOKEN generated" in text
    assert "PICO_HOOK_SERVICE_TOKEN=SET" in text
    assert "Do not print the value" in text


def test_prod_update_preserves_existing_office_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    sock_dir = tmp_path / "office-sock"
    sock_dir.mkdir()
    monkeypatch.setenv("PICO_OFFICE_SOCK_HOST", _bash_path(sock_dir))
    monkeypatch.chdir(sock_dir)  # Bind a relative path to fit the Unix socket path limit.

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind("office.sock")
        listener.listen()
        result = _run_prod_update(production, sha, bin_dir)
        assert result.returncode == 0, result.stderr
        assert (sock_dir / "office.sock").is_socket()
        assert "pico-office socket ok" in result.stdout


def test_prod_update_refuses_when_pico_office_socket_is_dead(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path, office_down=True))
    assert result.returncode == 11
    assert "pico-office unix socket not answering" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_removes_leftover_office_named_volume(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, leftover_volumes=("pico_pico_office_sock",))
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "removing leftover named volume pico_pico_office_sock" in result.stdout
    assert (bin_dir / "volume-removed").exists()
    assert "[pico] done" in result.stdout


def test_prod_update_refuses_when_leftover_volume_cannot_be_removed(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path, leftover_volumes=("pico_pico_office_sock",), volume_rm_fails=True
    )
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 12
    assert "still in use" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_refuses_compose_that_declares_office_named_volume(tmp_path: Path) -> None:
    production, _sha = _production_checkout(tmp_path)
    updater = tmp_path / "updater"
    origin = _run("git", "remote", "get-url", "origin", cwd=production).stdout.strip()
    _run("git", "clone", "--branch", "main", origin, str(updater), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=updater)
    _run("git", "config", "user.name", "Pico CI", cwd=updater)
    (updater / "docker-compose.host.yml").write_text(
        "services: {}\nvolumes:\n  pico_office_sock:\n"
    )
    _run("git", "add", "docker-compose.host.yml", cwd=updater)
    _run("git", "commit", "-m", "named volume back", cwd=updater)
    _run("git", "push", "origin", "main", cwd=updater)
    new_sha = _run("git", "rev-parse", "HEAD", cwd=updater).stdout.strip()
    result = _run_prod_update(production, new_sha, _fake_runtime(tmp_path))
    assert result.returncode == 12
    assert "still declares named volume pico_office_sock" in result.stderr
    assert "[pico] done" not in result.stdout


def test_prod_update_bumps_chat_max_concurrent_2_to_4(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text(
        "KIMI_API_KEY=k\nPICO_SANDBOX_TOKEN=sandbox-token-at-least-32-bytes!!\n"
        "PICO_CHAT_MAX_CONCURRENT=2\n"
    )
    (production / ".git" / "info" / "exclude").write_text(".env\n")
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "PICO_CHAT_MAX_CONCURRENT 2→4" in result.stdout
    env = (production / ".env").read_text()
    assert "PICO_CHAT_MAX_CONCURRENT=4" in env
    assert "PICO_CHAT_MAX_CONCURRENT=2" not in env


def test_prod_update_generates_sandbox_token_when_missing(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text("PICO_SANDBOX_TOKEN=\nKIMI_API_KEY=k\n")
    # .env is untracked in the fixture; ignore it so the dirty-tree gate stays honest.
    (production / ".git" / "info" / "exclude").write_text(".env\n")
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "PICO_SANDBOX_TOKEN generated" in result.stdout
    env = (production / ".env").read_text()
    lines = [ln for ln in env.splitlines() if ln.startswith("PICO_SANDBOX_TOKEN=")]
    assert len(lines) == 1
    assert len(lines[0].split("=", 1)[1]) >= 32
    assert lines[0].split("=", 1)[1] not in result.stdout


def test_prod_update_waits_for_inflight_runs_then_recreates(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, inflight_health_polls=3)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "inflight_runs=2 — waiting up to 900s before recreate" in result.stdout
    assert "inflight_runs=0 after" in result.stdout
    assert "WARN recreating with inflight_runs" not in result.stderr
    assert "[pico] done" in result.stdout


def test_prod_update_warns_and_recreates_when_inflight_runs_outlast_budget(
    tmp_path: Path,
) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, inflight_health_polls=10_000)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "waiting up to 900s before recreate" in result.stdout
    assert "WARN recreating with inflight_runs=2 after 900s" in result.stderr
    assert "[pico] done" in result.stdout


def test_prod_update_drain_wait_tunable_from_env_file(tmp_path: Path) -> None:
    """#1104 T4: ops set PICO_DEPLOY_DRAIN_WAIT_S in .env; no shell env needed."""
    production, sha = _production_checkout(tmp_path)
    (production / ".env").write_text("PICO_SANDBOX_TOKEN=x\nPICO_DEPLOY_DRAIN_WAIT_S=120\n")
    (production / ".git" / "info" / "exclude").write_text(".env\n")
    bin_dir = _fake_runtime(tmp_path, inflight_health_polls=10_000)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "waiting up to 120s before recreate" in result.stdout
    assert "WARN recreating with inflight_runs=2 after 120s" in result.stderr


def test_prod_update_treats_missing_inflight_field_as_zero(tmp_path: Path) -> None:
    """Old image without the field, or API down: nothing to wait for."""
    production, sha = _production_checkout(tmp_path)
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "waiting up to" not in result.stdout
    assert "[pico] done" in result.stdout


def _with_dockerfile(production: Path, base_image: str) -> str:
    """Commit a compose service with a Dockerfile so the impl's base-image precheck runs."""
    updater = production.parent / "updater-df"
    origin = _run("git", "remote", "get-url", "origin", cwd=production).stdout.strip()
    _run("git", "clone", "--branch", "main", origin, str(updater), cwd=production.parent)
    _run("git", "config", "user.email", "ci@pico.local", cwd=updater)
    _run("git", "config", "user.name", "Pico CI", cwd=updater)
    (updater / "Dockerfile.fixture").write_text(
        f"FROM {base_image} AS base\nFROM base AS app\nRUN true\n"
    )
    (updater / "docker-compose.host.yml").write_text(
        "services:\n  pico-api:\n    build:\n      context: .\n      dockerfile: Dockerfile.fixture\n"
    )
    _run("git", "add", ".", cwd=updater)
    _run("git", "commit", "-m", "fixture dockerfile", cwd=updater)
    _run("git", "push", "origin", "main", cwd=updater)
    return _run("git", "rev-parse", "HEAD", cwd=updater).stdout.strip()


def test_prod_update_pulls_missing_base_image_before_build(tmp_path: Path) -> None:
    production, _ = _production_checkout(tmp_path)
    sha = _with_dockerfile(production, "python:3.12-slim-bookworm")
    bin_dir = _fake_runtime(tmp_path)
    (bin_dir / "base-image-missing").write_text("1\n")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "base image python:3.12-slim-bookworm not local — pulling" in result.stdout
    assert (bin_dir / "pulled").read_text().strip() == "python:3.12-slim-bookworm"
    assert (bin_dir / "built").exists()


def test_prod_update_fails_closed_when_base_image_unpullable(tmp_path: Path) -> None:
    """Live 2026-09-13: dockerd behind a dead proxy; build died at FROM after minutes.
    Now: one FATAL line naming the machine-side cause, before build or any container."""
    production, _ = _production_checkout(tmp_path)
    sha = _with_dockerfile(production, "node:24.16.0-alpine")
    bin_dir = _fake_runtime(tmp_path)
    (bin_dir / "base-image-missing").write_text("1\n")
    (bin_dir / "pull-fails").write_text("1\n")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 13
    assert "not local and not pullable: node:24.16.0-alpine" in result.stderr
    assert "dockerd 代理" in result.stderr
    assert not (bin_dir / "built").exists()
    assert "health.git_sha" not in result.stdout


def test_prod_update_second_deploy_on_same_host_is_blocked(tmp_path: Path) -> None:
    """Two windows deploying at once left `Created` debris + a compose name conflict."""
    fcntl = pytest.importorskip("fcntl")
    if shutil.which("flock") is None:
        pytest.skip("flock not installed")
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    lock_path = production.parent / "deploy.lock"
    lock_path.write_text("pid=1 sha=deadbeef user=other since=now\n")
    # Exercise the real timeout path without holding the test open for 30 minutes.
    wrapper = bin_dir / "flock"
    wrapper.write_text(
        f'#!/bin/sh\necho "$*" > "{tmp_path}/args"\nexec {shutil.which("flock")} -w 0 9\n'
    )
    wrapper.chmod(0o755)
    with open(lock_path, "a") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 5
    assert "another prod-update is running" in result.stderr
    assert "holder: pid=1 sha=deadbeef" in result.stderr
    assert (tmp_path / "args").read_text().strip() == "-w 1800 9"
    assert "deploying:" not in result.stdout


def _ship_runtime(tmp_path: Path) -> Path:
    bin_dir = _fake_runtime(tmp_path)
    gh = bin_dir / "gh"
    gh.write_text(
        '#!/usr/bin/env bash\n'
        '[[ "$*" == "api repos/juanwan99/pico/contents/scripts/prod-update.sh?ref=main '
        '-H Accept: application/vnd.github.raw" ]] || exit 1\n'
        'exec git --git-dir="$PICO_ROOT/../origin.git" show main:scripts/prod-update.sh\n'
    )
    gh.chmod(0o755)
    ssh = bin_dir / "ssh"
    ssh.write_text(
        '#!/usr/bin/env bash\n'
        'touch "$PICO_ROOT/../ssh-called"\n'
        '[[ "$*" == "-S none -o ServerAliveInterval=30 -o ServerAliveCountMax=6 ecs "* ]] '
        '|| exit 1\n'
        'shift 7\n'
        'command="$*"\n'
        'exec bash -c "${command//\\/opt\\/pico/$PICO_ROOT}"\n'
    )
    ssh.chmod(0o755)
    return bin_dir


def _run_ship(production: Path, bin_dir: Path) -> subprocess.CompletedProcess[str]:
    ship = next(
        line for line in (ROOT / "AGENTS.md").read_text().splitlines() if line.startswith("SHIP:")
    )
    return _run_deploy(production, "", bin_dir, [BASH, "-c", ship.removeprefix("SHIP:")])


@pytest.mark.parametrize("rollback", [False, True])
def test_prod_update_ship_from_legacy_checkout(tmp_path: Path, rollback: bool) -> None:
    production, old_sha = _production_checkout(tmp_path, legacy_bootstrap=True)
    source = tmp_path / "source"
    # Distinguish GitHub main from both the release runner's tree and the host checkout.
    bootstrap = source / "scripts" / SCRIPT.name
    bootstrap.write_text('echo "bootstrap-from-main"\n' + SCRIPT.read_text())
    _run("git", "commit", "-am", "support --latest", cwd=source)
    _run("git", "push", "origin", "main", cwd=source)
    tip = _run("git", "rev-parse", "HEAD", cwd=source).stdout.strip()
    bin_dir = _ship_runtime(tmp_path)
    if rollback:
        _run("git", "fetch", "origin", "main", cwd=production)
        _run("git", "checkout", "--detach", tip, cwd=production)
        result = _run_prod_update(production, old_sha, bin_dir)
        assert result.returncode == 0, result.stderr
        assert f"deploying: {old_sha}" in result.stdout
        assert "smoke 12/12 PASS (prod)" in result.stdout

    assert _run("git", "rev-parse", "HEAD", cwd=production).stdout.strip() == old_sha
    result = _run_ship(production, bin_dir)
    assert result.returncode == 0, result.stderr
    assert "bootstrap-from-main" in result.stdout
    assert f"deploying: {tip}" in result.stdout
    assert f"health.git_sha exact match: {tip}" in result.stdout
    assert "smoke 12/12 PASS (prod)" in result.stdout


def test_prod_update_ship_aborts_before_ssh_on_download_failure(tmp_path: Path) -> None:
    production, _ = _production_checkout(tmp_path)
    bin_dir = _ship_runtime(tmp_path)
    # A failed download may already have emitted an executable prefix.
    (bin_dir / "gh").write_text("#!/bin/sh\necho 'exit 0'\nexit 1\n")
    result = _run_ship(production, bin_dir)
    assert result.returncode != 0
    assert not (tmp_path / "ssh-called").exists()
    assert not (bin_dir / "built").exists()


def test_prod_update_queued_release_uses_latest_main(tmp_path: Path) -> None:
    fcntl = pytest.importorskip("fcntl")
    flock = shutil.which("flock")
    if not flock:
        pytest.skip("flock not installed")
    production, _ = _production_checkout(tmp_path)
    bin_dir = _ship_runtime(tmp_path)
    # Notify the holder when the deploy actually reaches flock.
    signal = tmp_path / "waiting"
    os.mkfifo(signal)
    wrapper = bin_dir / "flock"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$*" = "-w 1800 9" ] || [ "$*" = "-n 9" ]; then\n'
        f'  echo waiting > "{signal}"\nfi\nexec {flock} "$@"\n'
    )
    wrapper.chmod(0o755)
    with ThreadPoolExecutor(max_workers=2) as pool, (tmp_path / "deploy.lock").open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with os.fdopen(os.open(signal, os.O_RDWR | os.O_NONBLOCK), "rb") as reader:
            queued = []
            for _ in range(2):
                queued.append(pool.submit(_run_ship, production, bin_dir))
                assert select.select([reader], [], [], 10)[0]
                assert reader.readline() == b"waiting\n"
            assert not (production / ".git/FETCH_HEAD").exists()
            tip = _advance_origin_main(tmp_path, production)
            assert all(not future.done() for future in queued)
        fcntl.flock(holder, fcntl.LOCK_UN)
        for future in queued:
            result = future.result(timeout=30)
            assert result.returncode == 0, result.stderr
            assert f"deploying: {tip}" in result.stdout
            assert "smoke 12/12 PASS (prod)" in result.stdout
    assert _run("git", "rev-parse", "HEAD", cwd=production).stdout.strip() == tip
    assert f"sha={tip}" in (tmp_path / "deploy.lock").read_text()


def test_prod_update_holder_identified_before_fetch(tmp_path: Path) -> None:
    if shutil.which("flock") is None:
        pytest.skip("flock not installed")
    production, sha = _production_checkout(tmp_path)
    lock = tmp_path / "deploy.lock"
    lock.write_text("pid=previous")
    _run("git", "remote", "set-url", "origin", str(tmp_path / "absent"), cwd=production)
    result = _run_prod_update(production, sha, _fake_runtime(tmp_path), "--latest")
    assert result.returncode != 0
    assert "sha=latest" in lock.read_text()
    assert "pid=previous" not in lock.read_text()


def test_prod_update_lock_is_released_after_deploy(tmp_path: Path) -> None:
    if shutil.which("flock") is None:
        pytest.skip("flock not installed")
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    first = _run_prod_update(production, sha, bin_dir)
    assert first.returncode == 0, first.stderr
    second = _run_prod_update(production, sha, bin_dir)
    assert second.returncode == 0, second.stderr
    assert f"sha={sha}" in (production.parent / "deploy.lock").read_text()


def test_prod_update_bootstrap_only_checkouts_then_execs_impl() -> None:
    bootstrap = SCRIPT.read_text(encoding="utf-8")
    impl = IMPL.read_text(encoding="utf-8")
    assert "exec bash" in bootstrap
    assert "prod-update.impl.sh" in bootstrap
    assert "git checkout --detach" in bootstrap
    assert "docker compose" not in bootstrap
    assert "docker compose" in impl
    up_lines = [
        ln
        for ln in impl.splitlines()
        if ln.lstrip().startswith("docker compose") and " up " in ln
    ]
    assert up_lines, "impl must still compose-up the host stack"
    assert all("--force-recreate" not in ln for ln in up_lines)
    assert "prepare_office_sock_bind" in impl
    assert 'chmod 1777 "$dir"' in impl
    assert "chown 65532:65532 \"$OFFICE_SOCK\"" not in impl
    assert "pico_office_sock" in impl
    assert "exit 11" in impl
    assert "exit 12" in impl
    assert "PICO_SANDBOX_TOKEN generated" in impl


def test_prod_update_runs_impl_from_checked_out_sha(tmp_path: Path) -> None:
    production, _old_sha = _production_checkout(tmp_path)
    updater = tmp_path / "updater"
    origin = _run("git", "remote", "get-url", "origin", cwd=production).stdout.strip()
    _run("git", "clone", "--branch", "main", origin, str(updater), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=updater)
    _run("git", "config", "user.name", "Pico CI", cwd=updater)
    impl = updater / "scripts" / "prod-update.impl.sh"
    text = impl.read_text(encoding="utf-8")
    text = text.replace(
        "set -euo pipefail\n",
        'set -euo pipefail\necho "[pico] impl-from-advanced-main"\n',
        1,
    )
    impl.write_text(text, encoding="utf-8")
    _run("git", "add", "scripts/prod-update.impl.sh", cwd=updater)
    _run("git", "commit", "-m", "advance impl", cwd=updater)
    _run("git", "push", "origin", "main", cwd=updater)
    new_sha = _run("git", "rev-parse", "HEAD", cwd=updater).stdout.strip()
    result = _run_prod_update(production, new_sha, _fake_runtime(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "[pico] exec impl from" in result.stdout
    assert "[pico] impl-from-advanced-main" in result.stdout
    assert f"health.git_sha exact match: {new_sha}" in result.stdout


def test_prod_update_probes_edu_gateway_from_edu_network(tmp_path: Path) -> None:
    """#995: edu-core reaches Pico only through edu-pico-gw:18765 inside edu-core_default.
    Loopback health alone is a fake green for edu (live 2026-09-15)."""
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert (bin_dir / "edu-gw-probed").exists()
    assert "[pico] edu-pico-gw ok (sha matches)" in result.stdout


def test_prod_update_refuses_when_edu_gateway_is_dead(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, edu_gw_down=True)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 14
    assert "edu-pico-gw:18765 does not answer /health with this SHA" in result.stderr


def test_prod_update_adopts_hand_run_edu_gateway(tmp_path: Path) -> None:
    """A same-named hand-run container (no compose label) is removed before up."""
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path)
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    removed = (bin_dir / "removed").read_text().split()
    assert "edu-pico-gw" in removed and "pico-edu-gw-host" in removed
    assert "adopting hand-run edu-pico-gw" in result.stdout


def test_compose_declares_edu_gateway_pair() -> None:
    text = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    assert "container_name: edu-pico-gw" in text
    assert "UNIX-LISTEN:/sock/pico-api.sock" in text
    assert "UNIX-CONNECT:/sock/pico-api.sock" in text
    assert "name: edu-core_default" in text
    # bridge is pinned, not :latest
    assert "alpine/socat@sha256:" in text
    assert "alpine/socat:latest" not in text
    impl = IMPL.read_text(encoding="utf-8")
    assert "pico-edu-gw-host edu-pico-gw" in impl


@pytest.mark.parametrize(("old_port", "interrupted", "unchanged", "new_name", "rename"), [
    ("8769", "", False, "/pico-pico-api-27", "new-api"),
    ("8769", "", False, "/pico-pico-api-1", ""),
    ("8769", "switched", False, "/pico-pico-api-27", "new-api"),
    ("8769", "switched", False, "/pico-pico-api-1", ""),
    ("8769", "", True, "/pico-pico-api-27", "old-api"),
    (None, "", False, "/pico-pico-api-27", "new-api"),
    (None, "", False, "/pico-pico-api-1", ""),
])
def test_prod_update_normalizes_compose_api_names(
    tmp_path, old_port, interrupted, unchanged, new_name, rename,
):
    production, sha = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(
        tmp_path, old_api_port=old_port, interrupted=interrupted, api_unchanged=unchanged,
        old_api_name="/pico-pico-api-26", new_api_name=new_name,
    )
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    commands = (bin_dir / "docker-commands").read_text().splitlines()
    assert [c for c in commands if c.startswith("rename ")] == (
        [f"rename {rename} pico-pico-api-1"] if rename else []
    )
    if interrupted and rename:
        # Recovery must normalize before deploy's no-op branch can hide the defect.
        assert commands.index(f"rename {rename} pico-pico-api-1") < commands.index(
            "compose -f docker-compose.host.yml config --format json pico-api"
        )


def _no_docker_mutations(bin_dir: Path) -> bool:
    p = bin_dir / "docker-commands"
    return not p.exists() or all(c.startswith(("compose -f docker-compose.host.yml ps --quiet pico-api", "inspect ")) for c in p.read_text().splitlines())


def _write_deploy_marker(production: Path, sha: str, prev_sha: str = "") -> None:
    p = production / "data/pico-release/last-deploy.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"sha": sha, "prev_sha": prev_sha}), encoding="utf-8")


def _live_bodies(sha: str) -> tuple[str, str]:
    base = f'{{"ok":true,"service":"pico-api","git_sha":"{sha}","revision":"{sha}"'
    return base + ',"backend_port":8769,"true_pi_binary_available":true}', base + "}"


def test_prod_update_latest_idempotent_skips_build_and_accept_locks_but_runs_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fcntl = pytest.importorskip("fcntl")
    if shutil.which("flock") is None:
        pytest.skip("flock not installed")
    production, sha = _production_checkout(tmp_path)
    _write_deploy_marker(production, sha)
    h, t = _live_bodies(sha)
    bin_dir = _fake_runtime(tmp_path, live_health_body=h, live_tip_body=t)
    edu_lock = production.parent / "no-edu-core/acceptance.lock"
    edu_lock.parent.mkdir()
    monkeypatch.setenv("PICO_EDU_ACCEPT_LOCK_WAIT_MIN", "0")
    monkeypatch.setenv("PICO_ACCEPT_LOCK_WAIT_S", "0")
    with open(edu_lock, "a") as eh, open(production.parent / "pico-acceptance.lock", "a") as ph:
        fcntl.flock(eh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(ph.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _run_prod_update(production, "", bin_dir, "--latest")
    assert result.returncode == 0, result.stderr
    assert "already live" in result.stdout and "[pico] e2e smoke ok" in result.stdout
    assert "smoke 12/12 PASS (prod)" in result.stdout
    assert not (bin_dir / "built").exists() and _no_docker_mutations(bin_dir)


@pytest.mark.parametrize(("hb", "hh", "tb", "th", "mk"), [
    ("M", "200", "S", "200", "M"), ("S", "200", "M", "200", "M"), ("M", "200", '{"ok":false}', "502", "M"),
    ("", "000", "M", "200", "M"), ("N", "200", "M", "200", "M"), ("M", "200", "N", "200", "M"),
    ("M", "200", "M", "200", "NONE"), ("M", "200", "M", "200", "S"),
])
def test_prod_update_latest_falls_back_to_full_deploy_on_probe_or_marker_mismatch(
    tmp_path: Path, hb: str, hh: str, tb: str, th: str, mk: str,
) -> None:
    production, sha = _production_checkout(tmp_path)
    other = "0" * 40
    if mk in ("M", "S"):
        _write_deploy_marker(production, sha if mk == "M" else other)
    b = {
        "M": f'{{"ok":true,"service":"pico-api","git_sha":"{sha}","revision":"{sha}"}}',
        "S": f'{{"ok":true,"service":"pico-api","git_sha":"{other}","revision":"{other}"}}',
        "N": f'{{"ok":true,"service":"pico-api","git_sha":"{sha}"}}',
    }
    bin_dir = _fake_runtime(tmp_path, live_health_body=b.get(hb, hb), live_health_http=hh, live_tip_body=b.get(tb, tb), live_tip_http=th)
    result = _run_prod_update(production, "", bin_dir, "--latest")
    assert result.returncode == 0, result.stderr
    assert (bin_dir / "built").exists() and f"health.git_sha exact match: {sha}" in result.stdout


def test_prod_update_half_failed_redeploy_blocks_later_latest_fast_exit(tmp_path: Path) -> None:
    production, sha = _production_checkout(tmp_path)
    _write_deploy_marker(production, sha, "1" * 40)
    h, t = _live_bodies(sha)
    b1, b2 = tmp_path / "b1", tmp_path / "b2"
    b1.mkdir()
    b2.mkdir()
    assert _run_prod_update(production, sha, _fake_runtime(b1, live_health_body=h, live_tip_body=t, edu_gw_down=True)).returncode == 14
    ok_bin = _fake_runtime(b2, live_health_body=h, live_tip_body=t)
    retry = _run_prod_update(production, "", ok_bin, "--latest")
    assert retry.returncode == 0, retry.stderr
    assert (ok_bin / "built").exists() and "already live" not in retry.stdout


def test_prod_update_explicit_sha_or_rollback_never_fast_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    production, sha = _production_checkout(tmp_path)
    _write_deploy_marker(production, sha)
    h, t = _live_bodies(sha)
    bin_dir = _fake_runtime(tmp_path, live_health_body=h, live_tip_body=t)
    monkeypatch.setenv("PICO_DEPLOY_LATEST", "1")
    result = _run_prod_update(production, sha, bin_dir)
    assert result.returncode == 0, result.stderr
    assert (bin_dir / "built").exists() and "already live" not in result.stdout


@pytest.mark.parametrize("prior", ["2" * 40, ""])
def test_prod_update_latest_idempotent_fails_with_16_and_safe_rollback_hint(
    tmp_path: Path, prior: str,
) -> None:
    production, sha = _production_checkout(tmp_path)
    _write_deploy_marker(production, sha, prior)
    h, t = _live_bodies(sha)
    bin_dir = _fake_runtime(tmp_path, live_health_body=h, live_tip_body=t, smoke_models_http="500")
    result = _run_prod_update(production, "", bin_dir, "--latest")
    assert result.returncode == 16 and "e2e smoke failed" in result.stderr and not (bin_dir / "built").exists()
    assert f"PICO_DEPLOY_SHA={sha}" not in result.stderr and (not prior or f"PICO_DEPLOY_SHA={prior}" in result.stderr)


def test_prod_update_second_queued_latest_hits_idempotent_fast_exit(tmp_path: Path) -> None:
    production, old_sha = _production_checkout(tmp_path)
    tip = _advance_origin_main(tmp_path, production)
    bin_dir = _fake_runtime(tmp_path, track_live_sha=True)
    first = _run_prod_update(production, "", bin_dir, "--latest")
    assert first.returncode == 0 and (bin_dir / "built").exists() and f"health.git_sha exact match: {tip}" in first.stdout
    assert json.loads((production / "data/pico-release/last-deploy.json").read_text()) == {"sha": tip, "prev_sha": old_sha}
    (bin_dir / "built").unlink()
    if (bin_dir / "docker-commands").exists():
        (bin_dir / "docker-commands").unlink()
    second = _run_prod_update(production, "", bin_dir, "--latest")
    assert second.returncode == 0 and "already live" in second.stdout and "smoke 12/12 PASS (prod)" in second.stdout
    assert not (bin_dir / "built").exists() and _no_docker_mutations(bin_dir)


def test_prod_update_marker_prev_sha_prefers_completed_over_failed_head(tmp_path: Path) -> None:
    production, sha_y = _production_checkout(tmp_path)
    _write_deploy_marker(production, "3" * 40)
    sha_z = _advance_origin_main(tmp_path, production)
    assert _run_prod_update(production, "", _fake_runtime(tmp_path), "--latest").returncode == 0 and sha_y != "3" * 40
    assert json.loads((production / "data/pico-release/last-deploy.json").read_text()) == {"sha": sha_z, "prev_sha": "3" * 40}


def _commit_main(tmp_path: Path, prod: Path, ops: list[tuple[str, str, str]], tag: str) -> str:
    up = tmp_path / f"up-{tag}"
    _run("git", "clone", "--branch", "main", _run("git", "remote", "get-url", "origin", cwd=prod).stdout.strip(), str(up), cwd=tmp_path)
    _run("git", "config", "user.email", "ci@pico.local", cwd=up); _run("git", "config", "user.name", "Pico CI", cwd=up)
    for op, a, b in ops:
        (up / (a if op == "w" else b)).parent.mkdir(parents=True, exist_ok=True)
        (up / a).write_text(b, encoding="utf-8") if op == "w" else _run("git", "mv", a, b, cwd=up)
    _run("git", "add", "-A", cwd=up); _run("git", "commit", "-m", tag, cwd=up); _run("git", "push", "origin", "main", cwd=up)
    return _run("git", "rev-parse", "HEAD", cwd=up).stdout.strip()

def _fastpath_fixture(tmp_path: Path, **rt_kw) -> tuple[Path, str, Path]:
    prod, base = _production_checkout(tmp_path); rel = prod / "data/pico-release"; rel.mkdir(parents=True, exist_ok=True); _write_deploy_marker(prod, base)
    return prod, base, _fake_runtime(tmp_path, **{"running_api_sha": base, "running_api_mount": _bash_path(rel), "proof_aware_live": True, **rt_kw})

@pytest.mark.parametrize("path", [
    "docs/guide.md", ".github/workflows/ci.yml", "tests/unit/test_demo.py", "scripts/night-sandbox/probe.sh",
    "scripts/acceptance-daily.txt", "scripts/ci-foo.py", "scripts/accept-precheck.py", "scripts/catch_guard.py",
])
def test_prod_update_nonimage_fastpath_bypasses_all_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    fcntl, flock = pytest.importorskip("fcntl"), shutil.which("flock")
    if not flock: pytest.skip("flock not installed")
    prod, base, bin_dir = _fastpath_fixture(tmp_path); tip = _commit_main(tmp_path, prod, [("w", path, "x\n")], "wl")
    (bin_dir / "flock").write_text(f'#!/bin/sh\n[ "$*" = "-w 1800 9" ] && exec {flock} -w 0 9\nexec {flock} "$@"\n'); (bin_dir / "flock").chmod(0o755)
    edu_lock = prod.parent / "no-edu-core/acceptance.lock"; edu_lock.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PICO_ACCEPT_LOCK_WAIT_S", "0"); monkeypatch.setenv("PICO_EDU_ACCEPT_LOCK_WAIT_MIN", "0")
    with open(prod.parent / "deploy.lock", "a") as dl, open(prod.parent / "pico-acceptance.lock", "a") as pl, open(edu_lock, "a") as el:
        for h in (dl, pl, el): fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = _run_prod_update(prod, "", bin_dir, "--latest")
    proof = prod / "data/pico-release/proof.json"
    assert res.returncode == 0 and not (bin_dir / "built").exists() and _no_docker_mutations(bin_dir) and not (prod / ".git/FETCH_HEAD").exists(), res.stderr
    assert _run("git", "rev-parse", "HEAD", cwd=prod).stdout.strip() == base and (proof.stat().st_mode & 0o777) == 0o644 and "smoke 12/12 PASS (prod)" in res.stdout
    assert json.loads(proof.read_text()) == {"base_sha": base, "release_sha": tip} and json.loads((prod / "data/pico-release/last-deploy.json").read_text()) == {"sha": tip, "prev_sha": base}

@pytest.mark.parametrize(("case", "ops", "rt_kw", "explicit"), [
    ("mixed", [("w", "docs/a.md", "1\n"), ("w", "services/api/x.py", "1\n")], {}, False), ("agents", [("w", "AGENTS.md", "1\n")], {}, False), ("readme", [("w", "README.md", "1\n")], {}, False),
    ("rt_md", [("w", "services/orchestrator/system.md", "1\n")], {}, False), ("backup", [("w", "scripts/backup-pico.sh", "1\n")], {}, False), ("mv_out", [("mv", "docs/s.md", "services/moved.md")], {}, False),
    ("mv_in", [("mv", "services/s.md", "docs/m.md")], {}, False), ("prior_code", [("w", "services/api/x.py", "1\n")], {}, False), ("no_marker", [("w", "docs/a.md", "1\n")], {}, False),
    ("no_mount", [("w", "docs/a.md", "1\n")], {"running_api_mount": None}, False), ("empty_src", [("w", "docs/a.md", "1\n")], {"running_api_mount": ""}, False),
    ("no_env", [("w", "docs/a.md", "1\n")], {"running_api_proof_env": None}, False), ("two_ctr", [("w", "docs/a.md", "1\n")], {"running_api_count": 2}, False), ("explicit", [("w", "docs/a.md", "1\n")], {}, True),
])
def test_prod_update_nonimage_fastpath_rejections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, ops: list[tuple[str, str, str]], rt_kw: dict, explicit: bool) -> None:
    prod, base = _production_checkout(tmp_path)
    if case in ("mv_out", "mv_in"):
        base = _commit_main(tmp_path, prod, [("w", "docs/s.md", "s\n"), ("w", "services/s.md", "s\n")], "seed")
        _run("git", "fetch", "origin", "main", cwd=prod); _run("git", "checkout", "--detach", base, cwd=prod)
    rel = prod / "data/pico-release"; rel.mkdir(parents=True, exist_ok=True)
    if case != "no_marker": _write_deploy_marker(prod, base)
    bin_dir = _fake_runtime(tmp_path, **{"running_api_sha": base, "running_api_mount": _bash_path(rel), "proof_aware_live": True, **rt_kw})
    tip = _commit_main(tmp_path, prod, ops, "c1")
    if case == "prior_code": tip = _commit_main(tmp_path, prod, [("w", "docs/after.md", "d\n")], "c2")
    if explicit: monkeypatch.setenv("PICO_DEPLOY_LATEST", "1")
    res = _run_prod_update(prod, tip, bin_dir) if explicit else _run_prod_update(prod, "", bin_dir, "--latest")
    assert res.returncode == 0 and (bin_dir / "built").exists() and _run("git", "rev-parse", "HEAD", cwd=prod).stdout.strip() == tip, res.stderr

def test_prod_update_nonimage_fastpath_concurrent_readonly_and_dirty(tmp_path: Path) -> None:
    fcntl, flock = pytest.importorskip("fcntl"), shutil.which("flock")
    if not flock: pytest.skip("flock not installed")
    prod, base, bin_dir = _fastpath_fixture(tmp_path); d1 = _commit_main(tmp_path, prod, [("w", "docs/a.md", "1\n")], "d1")
    sig = tmp_path / "pw"; os.mkfifo(sig)
    (bin_dir / "flock").write_text(f'#!/bin/sh\n[ "$*" = "-w 300 8" ] && echo w > "{sig}"\n[ "$*" = "-w 1800 9" ] && exec {flock} -w 0 9\nexec {flock} "$@"\n'); (bin_dir / "flock").chmod(0o755)
    with ThreadPoolExecutor(max_workers=2) as pool, (tmp_path / "proof.lock").open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with os.fdopen(os.open(sig, os.O_RDWR | os.O_NONBLOCK), "rb", buffering=0) as rd:
            futs = [pool.submit(_run_prod_update, prod, "", bin_dir, "--latest") for _ in range(2)]
            got = b""
            while len(got) < 4 and select.select([rd], [], [], 10)[0]:
                got += rd.read(4 - len(got)) or b""
            assert got == b"w\nw\n"
            d2 = _commit_main(tmp_path, prod, [("w", "docs/b.md", "2\n")], "d2")
        fcntl.flock(holder, fcntl.LOCK_UN)
        assert all(f.result(timeout=30).returncode == 0 for f in futs)
    rel = prod / "data/pico-release"
    assert not (bin_dir / "built").exists() and json.loads((rel / "proof.json").read_text()) == {"base_sha": base, "release_sha": d2}
    _run("git", "update-ref", "refs/heads/main", d1, cwd=tmp_path / "origin.git"); _run("git", "update-ref", "-d", "refs/pico-release/origin-main", cwd=prod)
    (bin_dir / "flock").write_text(f'#!/bin/sh\n[ "$*" = "-w 1800 9" ] && exec {flock} -w 0 9\nexec {flock} "$@"\n')
    with (tmp_path / "deploy.lock").open("a") as dl:
        fcntl.flock(dl, fcntl.LOCK_EX | fcntl.LOCK_NB); reg = _run_prod_update(prod, "", bin_dir, "--latest")
    assert reg.returncode == 5 and "non-monotonic" in reg.stderr and json.loads((rel / "proof.json").read_text()) == {"base_sha": base, "release_sha": d2}
    st_latest = _run_prod_update(prod, "", bin_dir, "--latest")
    assert st_latest.returncode == 5 and "newer than" in st_latest.stderr and json.loads((rel / "proof.json").read_text())["release_sha"] == d2
    (bin_dir / "built").unlink(); _run("git", "update-ref", "refs/heads/main", d2, cwd=tmp_path / "origin.git"); _commit_main(tmp_path, prod, [("w", "docs/c.md", "3\n")], "d3")
    _run("git", "fetch", "origin", "main", cwd=prod); _run("git", "checkout", "--detach", d1, cwd=prod)
    with (tmp_path / "deploy.lock").open("a") as dl:
        fcntl.flock(dl, fcntl.LOCK_EX | fcntl.LOCK_NB); mid = _run_prod_update(prod, "", bin_dir, "--latest")
    assert mid.returncode == 5 and "state changed under lock" in mid.stderr and json.loads((rel / "proof.json").read_text())["release_sha"] == d2
    _run("git", "checkout", "--detach", base, cwd=prod); rel.chmod(0o555)
    try: ro = _run_prod_update(prod, "", bin_dir, "--latest")
    finally: rel.chmod(0o755)
    assert ro.returncode == 18 and not (bin_dir / "built").exists() and not list(rel.glob(".proof.*")) and json.loads((rel / "proof.json").read_text())["release_sha"] == d2
    (prod / "dirty.txt").write_text("x\n"); assert _run_prod_update(prod, "", bin_dir, "--latest").returncode == 2
    (prod / "dirty.txt").unlink(); (prod / ".git/index").write_bytes(b"bad"); assert _run_prod_update(prod, "", bin_dir, "--latest").returncode == 2

@pytest.mark.parametrize("had_prior", [False, True])
def test_prod_update_nonimage_fastpath_smoke_fail_and_rollback(tmp_path: Path, had_prior: bool) -> None:
    prod, base, ok_bin = _fastpath_fixture(tmp_path); prior = _commit_main(tmp_path, prod, [("w", "docs/p.md", "p\n")], "p") if had_prior else base
    if had_prior: assert _run_prod_update(prod, "", ok_bin, "--latest").returncode == 0
    target = _commit_main(tmp_path, prod, [("w", "docs/f.md", "f\n")], "f"); bad = tmp_path / "bad"; bad.mkdir()
    bad_bin = _fake_runtime(bad, running_api_sha=base, running_api_mount=_bash_path(prod / "data/pico-release"), proof_aware_live=True, smoke_models_http="500")
    res = _run_prod_update(prod, "", bad_bin, "--latest"); proof = prod / "data/pico-release/proof.json"
    assert res.returncode == 16 and not (bad_bin / "built").exists() and f"PICO_DEPLOY_SHA={target}" not in res.stderr and json.loads((prod / "data/pico-release/last-deploy.json").read_text())["sha"] == prior
    assert (json.loads(proof.read_text()) == {"base_sha": base, "release_sha": prior}) if had_prior else (not proof.exists())
    if had_prior:
        rb = _run_prod_update(prod, base, ok_bin); assert rb.returncode == 0 and not proof.exists() and f"health.git_sha exact match: {base}" in rb.stdout
        env = {**os.environ, "PATH": f"{_bash_path(ok_bin)}{os.pathsep}{os.environ['PATH']}", "PICO_ROOT": _bash_path(prod)}
        h = json.loads(subprocess.check_output(["curl", "-sS", "http://127.0.0.1:18765/health"], env=env, text=True))
        tout = tmp_path / "tip.json"; subprocess.check_call(["curl", "-sS", "-o", str(tout), "https://pico.aivia.asia/api/pico/tip"], env=env)
        t = json.loads(tout.read_text()); assert h["git_sha"] == h["revision"] == t["git_sha"] == t["revision"] == base


def _parse_timings(stdout: str) -> dict[str, str]:
    lines = [ln for ln in stdout.splitlines() if ln.startswith("[pico] timings:")]
    assert len(lines) == 1, f"expected 1 timings line, got {lines!r}\n{stdout}"
    parts: dict[str, str] = {}
    for tok in lines[0].removeprefix("[pico] timings:").strip().split():
        k, _, v = tok.partition("=")
        parts[k] = v
    return parts


def test_prod_update_records_stage_timings_on_full_deploy(tmp_path: Path) -> None:
    fcntl, flock = pytest.importorskip("fcntl"), shutil.which("flock")
    real_sleep = shutil.which("sleep")
    if not flock or not real_sleep:
        pytest.skip("flock or sleep not installed")
    prod, target = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, inflight_health_polls=1)
    docker_bin = bin_dir / "docker"
    docker_src = docker_bin.read_text(encoding="utf-8")
    build_arm = '  "compose "*" build "*)\n'
    assert build_arm in docker_src
    docker_bin.write_text(
        docker_src.replace(build_arm, f'{build_arm}    {real_sleep} 0.12\n', 1),
        encoding="utf-8",
    )
    docker_bin.chmod(0o755)
    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(
        f'#!/bin/sh\n[ "$1" = "5" ] && exec {real_sleep} 0.12\nexit 0\n',
        encoding="utf-8",
    )
    sleep_bin.chmod(0o755)

    # Hold pico acceptance lock until after build finishes so accept_lock_ms captures real queue wait.
    accept_lock = prod.parent / "pico-acceptance.lock"
    built_marker = bin_dir / "built"
    with open(accept_lock, "a", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def _release() -> None:
            deadline = time.monotonic() + 10.0
            while not built_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.20)
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

        t_rel = threading.Thread(target=_release, daemon=True)
        t_rel.start()
        try:
            res = _run_prod_update(prod, target, bin_dir)
        finally:
            t_rel.join(timeout=5)
    assert res.returncode == 0, res.stderr
    t = _parse_timings(res.stdout)
    assert t["status"] == "ok" and t["exit_code"] == "0" and t["mode"] == "full"
    for key in (
        "precheck_ms",
        "build_core_ms",
        "build_runner_ms",
        "accept_lock_ms",
        "drain_ms",
        "handoff_api_ms",
        "up_services_ms",
        "probes_ms",
        "smoke_ms",
        "warmup_ms",
        "total_ms",
    ):
        assert key in t and t[key].isdigit(), f"bad {key} in {t}"
    assert int(t["build_core_ms"]) >= 100
    assert int(t["accept_lock_ms"]) >= 80
    assert int(t["drain_ms"]) >= 100
    assert int(t["total_ms"]) >= int(t["build_core_ms"]) + int(t["drain_ms"])


def test_prod_update_records_stage_timings_on_failure_without_changing_exit_code(
    tmp_path: Path,
) -> None:
    prod, target = _production_checkout(tmp_path)
    bin_dir = _fake_runtime(tmp_path, smoke_models_http="500")
    res = _run_prod_update(prod, target, bin_dir)
    assert res.returncode == 16
    t = _parse_timings(res.stdout)
    assert t["status"] == "fail" and t["exit_code"] == "16" and t["last_phase"] == "smoke"
    assert int(t["total_ms"]) >= 0 and int(t["smoke_ms"]) >= 0


def test_prod_update_records_stage_timings_on_early_precheck_failure(tmp_path: Path) -> None:
    prod, _ = _production_checkout(tmp_path)
    target = _with_dockerfile(prod, "node:24.16.0-alpine")
    bin_dir = _fake_runtime(tmp_path)
    (bin_dir / "base-image-missing").write_text("1\n")
    (bin_dir / "pull-fails").write_text("1\n")
    res = _run_prod_update(prod, target, bin_dir)
    assert res.returncode == 13
    t = _parse_timings(res.stdout)
    assert t["status"] == "fail" and t["exit_code"] == "13" and t["last_phase"] == "precheck"
    assert int(t["build_core_ms"]) == 0 and int(t["total_ms"]) >= int(t["precheck_ms"])


def test_prod_update_records_stage_timings_on_idempotent_fast_exit(tmp_path: Path) -> None:
    prod, target = _production_checkout(tmp_path)
    _write_deploy_marker(prod, target)
    bin_dir = _fake_runtime(tmp_path, running_api_sha=target, proof_aware_live=True)
    res = _run_prod_update(prod, "", bin_dir, "--latest")
    assert res.returncode == 0, res.stderr
    t = _parse_timings(res.stdout)
    assert t["status"] == "ok" and t["exit_code"] == "0" and t["mode"] == "noop"
    assert int(t["smoke_ms"]) >= 0 and int(t["total_ms"]) >= int(t["smoke_ms"])

