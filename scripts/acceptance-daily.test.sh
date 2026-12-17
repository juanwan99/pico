#!/usr/bin/env bash
# 真 flock、真 git archive。只在临时目录造树对象，不提交，不连现网。
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME=$tmp PATH="$tmp/bin:$PATH" ACCEPT_OUT_ROOT="$tmp/ops/pico-acceptance"
export PICO_DEPLOY_LOCK=$tmp/deploy.lock PICO_EDU_ACCEPT_LOCK=$tmp/.edu-core/acceptance.lock
edu=$tmp/edu-core
mkdir -p "$tmp"/{bin,.edu-core,repo/scripts,repo/apps/librechat/client/src} \
  "$edu"/{deploy/acceptance,tests/acceptance}
touch "$edu"/deploy/acceptance/Dockerfile "$edu"/tests/acceptance/package{,-lock}.json
echo 'ACCEPT_PASSWORD_DRILL_T701="offline=secret"' >"$edu/.env"
echo 'EDU_SMOKE_PASSWORD=offlinepassword=' >>"$edu/.env"
cp "$root/scripts/edu-accept-lock.sh" "$tmp/repo/scripts/"
git init -q "$tmp/repo"
cd "$tmp/repo"
echo live >apps/librechat/client/src/probe
fail=0
check() {
  if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi
}

# edu-core 镜像只有 /acc/node_modules/playwright-core。
mkdir -p "$tmp/acc/src/scripts/night-sandbox" "$tmp/acc/node_modules/playwright-core"
cp "$root/scripts/night-sandbox/lib.mjs" "$tmp/acc/src/scripts/night-sandbox/"
echo 'exports.chromium = {}' >"$tmp/acc/node_modules/playwright-core/index.js"
check '仅 playwright-core 可加载' 'node --input-type=module -e "import { loadPlaywright } from \"$tmp/acc/src/scripts/night-sandbox/lib.mjs\"; if (!loadPlaywright().chromium) process.exit(1)"'

cat >"$tmp/bin/curl" <<'SH'
#!/usr/bin/env bash
[[ $* == *http://127.0.0.1:18765/health* ]] || exit 9
printf '{"revision":"%s"}\n' "$REV"
SH
cat >"$tmp/bin/gh" <<'SH'
#!/usr/bin/env bash
case "$*" in
  "api repos/juanwan99/agent-policy/contents/lines.tsv -H Accept: application/vnd.github.raw")
    [[ -z ${NO_LINES:-} ]] || exit 1
    printf 'pico\tPico\t111\nedu-core\t考试\t222\nedu-core\tPico\t333\n' ;;
  "issue comment 333 -R juanwan99/edu-core --body "*) echo "$*" >>"$HOME/notes" ;;
  *) exit 9 ;;
esac
SH
cat >"$tmp/bin/date" <<'SH'
#!/usr/bin/env bash
if [[ $1 == +%s ]]; then cat "$HOME/now"; else exec /bin/date "$@"; fi
SH
cat >"$tmp/bin/timeout" <<'SH'
#!/usr/bin/env bash
echo "$*" >>"$HOME/limits"
exec /usr/bin/timeout "$@"
SH
cat >"$tmp/bin/docker" <<'SH'
#!/usr/bin/env bash
set -eu
if [[ $1 == exec ]]; then tar -cf - --files-from /dev/null; exit; fi
[[ $1 == run ]] || exit 9
echo "$*" >>"$HOME/calls"
flock -n "$PICO_DEPLOY_LOCK" true
if flock -n "$PICO_EDU_ACCEPT_LOCK" true; then exit 8; fi
for arg; do
  case $arg in
    type=bind,src=*,dst=/acc/src,readonly) tree=${arg#*src=}; tree=${tree%%,*} ;;
    type=bind,src=*,dst=/out) out=${arg#*src=}; out=${out%%,*} ;;
  esac
done
[[ $(cat "$tree/apps/librechat/client/src/probe") == live ]]
[[ "$ACCEPT_PASSWORD_DRILL_T701" == offline=secret && "$EDU_SMOKE_PASSWORD" == offlinepassword= ]]
echo "$ACCEPT_PASSWORD_DRILL_T701"
echo "原始报错 $ACCEPT_PASSWORD_DRILL_T701" >&2
touch "$out/shot.png"
case "$*" in
  *bad.mjs*) exit 1 ;;
  *during.mjs*)
    echo checking >"$HOME/checking"
    read -r -t 5 message <"$HOME/deploying"
    [[ $message == *"waiting up to"* && ! -e $HOME/switched ]] ;;
  *late.mjs*) echo 4000 >"$HOME/now" ;;
  *unfinished.mjs*) echo 1340 >"$HOME/now"; exit 124 ;;
  *cap.mjs*) exit 124 ;;
esac
SH
chmod +x "$tmp/bin/"*
service=$root/deploy/systemd/pico-acceptance.service
timer=$root/deploy/systemd/pico-acceptance.timer
check '08:00 起排、白天不补跑' 'grep -Fxq "OnCalendar=*-*-* 08:00:00" "$timer" && grep -Fxq Persistent=false "$timer"'
check '服务失败发信、限时低优先级' 'grep -Fxq OnFailure=edu-backup-onfailure@%n.service "$service" && grep -Fxq Nice=10 "$service" && grep -Fxq TimeoutStartSec=3300 "$service"'
cp "$root/scripts/acceptance-daily.sh" scripts/
run() {
  rm -f "$tmp/notes" "$tmp/calls" "$tmp/limits"
  printf '%b' "$1" >scripts/acceptance-daily.txt
  echo live >apps/librechat/client/src/probe
  git add apps scripts
  REV=$(git write-tree)
  export REV
  echo changing >apps/librechat/client/src/probe
  echo '# 部署树已换版' >scripts/acceptance-daily.txt
  echo 1000 >"$tmp/now"
  rc=0
  /usr/bin/timeout 10 bash scripts/acceptance-daily.sh >"$tmp/log" 2>&1 || rc=$?
  out=$(echo "$ACCEPT_OUT_ROOT"/20*-daily)
  report=$out/summary.txt
  if [[ $rc != "$2" ]]; then echo "FAIL want=$2 got=$rc"; cat "$tmp/log"; fail=1; fi
  check '日志、参数、结果和留言无口令' '[[ -f $report ]] && ! grep -rEq "offline=secret|offlinepassword" "$tmp/log" "$ACCEPT_OUT_ROOT" "$tmp/calls" "$tmp/notes" "$tmp/limits" 2>/dev/null'
}
reset_run() { rm -rf "$ACCEPT_OUT_ROOT"; }
ok='alpha · #100 · node ok.mjs'
bad='beta · #101/#102 · node bad.mjs'
mkdir -p "$ACCEPT_OUT_ROOT"/{old,recent}-daily
touch -d '15 days ago' "$ACCEPT_OUT_ROOT/old-daily"
run "# 全量\n\n$ok\ngamma · #103 · node other.mjs" 0
check '全过、现网快照、发版锁已放、验收锁仍在、不留言' '[[ $(wc -l <"$tmp/calls") == 2 && ! -f $tmp/notes ]] && grep -q "^PASS gamma" "$report" && tail -1 "$report" | grep -q "2/2 PASS"'
check '复用 edu 镜像、限额、降优先级、指定 chromium' 'grep -q -- "--cpus 2 --memory 2g" "$tmp/calls" && grep -q "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/local/bin/chromium" "$tmp/calls" && grep -q "edu-core-acceptance:e3b0c44298fc nice" "$tmp/calls"'
check '全过不留图、只清过期目录' '[[ ! -e $ACCEPT_OUT_ROOT/old-daily && -d $ACCEPT_OUT_ROOT/recent-daily && -z $(find "$out" -name "*.png") ]]'
check '跑完放锁' '[[ $rc == 0 ]] && flock -n "$PICO_EDU_ACCEPT_LOCK" true && flock -n "$PICO_DEPLOY_LOCK" true'

# 等检查进入容器后再模拟发版。发版能拿到 fd 9，在切容器前须等整跑放开 fd 7。
reset_run
mkfifo "$tmp/checking" "$tmp/deploying"
exec 4<>"$tmp/checking" 5<>"$tmp/deploying"
(
  read -r -t 5 _ <&4
  exec 9>>"$PICO_DEPLOY_LOCK"
  flock -n 9
  . scripts/edu-accept-lock.sh
  PICO_DEPLOY_SHA=fixture edu_accept_lock_take >&5
  touch "$tmp/switched"
) &
deploy=$!
run 'concurrent · #104 · node during.mjs' 0
check '整跑中发版排队，放锁后才能切换' 'wait "$deploy" && [[ $rc == 0 && -e $tmp/switched ]]'
exec 4>&- 5>&-
reset_run
run "$bad\n$ok" 1
check '一红继续，按登记簿留言一次，只含检查、归属卡和目录' '[[ $(grep -c "^issue comment" "$tmp/notes") == 1 ]] && grep -Fq "beta" "$tmp/notes" && grep -Fq "#101/#102" "$tmp/notes" && grep -Fq "$out" "$tmp/notes" && ! grep -Eq "原始报错|alpha" "$tmp/notes"'
check '红的留图，过的不留，每项一行、末行汇总' '[[ -e $out/beta/shot.png && ! -e $out/alpha/shot.png && $(wc -l <"$report") == 3 ]] && tail -1 "$report" | grep -q "1/2 FAIL"'
check '红后放锁' '[[ $rc == 1 ]] && flock -n "$PICO_EDU_ACCEPT_LOCK" true'
reset_run
NO_LINES=1 run "$bad" 1
check '读不到登记簿只警告' 'grep -q "WARN.*登记簿" "$tmp/log" && [[ ! -e $tmp/notes ]]'
reset_run
run '# 空清单\n' 0
check '清单空，不跑' 'grep -q 清单空 "$report" && [[ ! -e $tmp/calls ]]'
reset_run
run "first · #1 · node late.mjs\n$ok" 1
check '宽限内完成照记，后面的没跑到' 'grep -q "^PASS first" "$report" && grep -q "^没跑到 alpha" "$report" && [[ $(wc -l <"$tmp/calls") == 1 ]]'
reset_run
ACCEPT_DEADLINE=1100 run "first · #1 · node unfinished.mjs\n$ok" 1
check '宽限仍未完记没跑到' 'grep -q "340 docker run" "$tmp/limits" && [[ $(grep -c "^没跑到" "$report") == 2 && $(wc -l <"$tmp/calls") == 1 ]]'
reset_run
run "first · #1 · node cap.mjs\n$ok" 1
check '单条超时记红，继续下一条' 'grep -q "1200 docker run" "$tmp/limits" && grep -q "^FAIL first" "$report" && grep -q "^PASS alpha" "$report"'
for lock in "$PICO_DEPLOY_LOCK" "$PICO_EDU_ACCEPT_LOCK"; do
  reset_run
  exec 8>>"$lock"
  flock 8
  start=$SECONDS
  ACCEPT_DEADLINE=1001 run "$ok" 6
  check "排队到截止不跑，记一行 $lock" '[[ $SECONDS -gt $start && ! -e $tmp/calls && $(wc -l <"$report") == 1 ]] && grep -q 截止 "$report"'
  exec 8>&-
done
[[ $fail == 0 ]] && echo 'acceptance-daily test PASS' || exit 1
