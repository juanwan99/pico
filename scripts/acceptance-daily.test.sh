#!/usr/bin/env bash
# 真 flock、真 git archive。只在临时目录造树对象，不提交，不连现网。
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'chmod -R u+rX "$tmp/rootfs" 2>/dev/null || true; rm -rf "$tmp"' EXIT
export HOME=$tmp PATH="$tmp/bin:$PATH" ACCEPT_OUT_ROOT="$tmp/ops/pico-acceptance"
export PICO_DEPLOY_LOCK=$tmp/deploy.lock PICO_ACCEPT_LOCK=$tmp/pico-acceptance.lock PICO_EDU_ACCEPT_LOCK=$tmp/.edu-core/acceptance.lock
edu=$tmp/edu-core
mkdir -p "$tmp"/{bin,.edu-core,repo/scripts,repo/apps/librechat/client/src,repo/apps/librechat/client/scripts} \
  "$edu"/{deploy/acceptance,tests/acceptance}
touch "$edu"/deploy/acceptance/Dockerfile "$edu"/tests/acceptance/package{,-lock}.json
echo 'ACCEPT_PASSWORD_DRILL_T701="offline=secret"' >"$edu/.env"
echo 'EDU_SMOKE_PASSWORD=offlinepassword=' >>"$edu/.env"
cp "$root/scripts/edu-accept-lock.sh" "$tmp/repo/scripts/"
git init -q "$tmp/repo"
cd "$tmp/repo"
echo live >apps/librechat/client/src/probe
touch apps/librechat/client/scripts/picoCssExpected.mjs
touch apps/librechat/client/{package.json,postcss.config.cjs,tailwind.config.cjs,vite.config.ts}
app=$tmp/rootfs/c0ffee/app
mkdir -p "$app/node_modules/"{sse.js,postcss} "$app/client"
printf '/* pico-css-sha256: %064d */\n.pico-wb-sidebar{font-size:14px}\n' 0 >"$app/client/pico-css-expected.css"
fail=0
check() {
  if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi
}

# edu-core 镜像只有 /acc/node_modules/playwright-core。
mkdir -p "$tmp/acc/src/scripts/night-sandbox" "$tmp/acc/node_modules/playwright-core"
cp "$root/scripts/night-sandbox/lib.mjs" "$tmp/acc/src/scripts/night-sandbox/"
echo 'exports.chromium = { launch: options => options }' >"$tmp/acc/node_modules/playwright-core/index.js"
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
cat >"$tmp/bin/flock" <<'SH'
#!/usr/bin/env bash
if [[ $1 == -w ]]; then
  echo "$2 $3" >>"$HOME/waits"
  if [[ -n ${LOCK_AT:-} ]]; then echo "$LOCK_AT" >"$HOME/now"; fi
fi
exec /usr/bin/flock "$@"
SH
cat >"$tmp/bin/timeout" <<'SH'
#!/usr/bin/env bash
echo "$*" >>"$HOME/limits"
exec /usr/bin/timeout "$@"
SH
cat >"$tmp/bin/findmnt" <<'SH'
#!/usr/bin/env bash
[[ $* == "-rn -t overlay -o TARGET" ]] || exit 9
echo "$HOME/rootfs/beefc0ffee"
[[ -n ${STOPPED:-} ]] || echo "$HOME/rootfs/c0ffee"
SH
cat >"$tmp/bin/docker" <<'SH'
#!/usr/bin/env bash
set -eu
if [[ $1 == inspect ]]; then
  [[ $* == "inspect -f {{.Id}} pico-librechat-1" && -z ${UNAVAILABLE:-} ]] || exit 1
  echo c0ffee
  exit
fi
if [[ $1 == exec ]]; then
  [[ $* == "exec pico-librechat-1 test -f /app/client/pico-css-expected.css" && -z ${UNAVAILABLE:-} && -z ${NO_EXPECTED_CSS:-} ]]
  exit $?
fi
if [[ $1 == rm ]]; then
  echo "$*" >>"$HOME/rms"
  exit 0
fi
[[ $1 == run ]] || exit 9
echo "$*" >>"$HOME/calls"
flock -n "$PICO_DEPLOY_LOCK" true
if flock -n "$PICO_ACCEPT_LOCK" true; then exit 8; fi
# 每日验收不再独占 edu-core 验收锁，检查运行期间 edu-core 锁保持自由（除显式测试 edu-core 已持锁场景）。
if [[ -z ${EDU_LOCK_BUSY:-} ]] && ! flock -n "$PICO_EDU_ACCEPT_LOCK" true; then exit 8; fi
# 检查容器必须有唯一 --name 且不能继承 fd 6（Pico 验收锁）。
[[ $* == *" --name pico-acc-"* ]] || exit 7
if ( : >&6 ) 2>/dev/null; then exit 7; fi
# 返修 2：检查容器用自己的桥接网络（看不到主机网卡变动），不用主机网络、不预加载代理。
[[ $* == *" --network bridge "* && $* != *"--network host"* && $* != *NODE_OPTIONS* ]] || exit 7
# pruned LibreChat 镜像不再含 client/node_modules 与 .vite-temp。
[[ $* != *"client/node_modules"* && $* != *".vite-temp"* ]] || exit 7
expected_css=
for arg; do
  case $arg in
    type=bind,src=*,dst=/acc/src,readonly) tree=${arg#*src=}; tree=${tree%%,*} ;;
    type=bind,src=*,dst=/out) out=${arg#*src=}; out=${out%%,*} ;;
    type=bind,src=*,dst=/acc/src/apps/librechat/node_modules,readonly) modules=${arg#*src=} ;;
    type=bind,src=*,dst=/acc/pico-css-expected.css,readonly) expected_css=${arg#*src=}; expected_css=${expected_css%%,*} ;;
  esac
done
# 只读挂载点须已在源码树里，docker 不能在只读的 /acc/src 下建目录。
[[ -d $tree/apps/librechat/node_modules && ! -e $tree/apps/librechat/client/node_modules ]]
[[ $(cat "$tree/apps/librechat/client/src/probe") == live ]]
[[ -f $tree/apps/librechat/client/scripts/picoCssExpected.mjs ]]
[[ "$ACCEPT_PASSWORD_DRILL_T701" == offline=secret && "$EDU_SMOKE_PASSWORD" == offlinepassword= ]]
if [[ $* == *startup.mjs* ]]; then
  echo "docker: Error response from daemon: No such image: edu-core-acceptance" >&2
  exit "$DOCKER_RC"
fi
echo "$ACCEPT_PASSWORD_DRILL_T701"
echo "原始报错 $ACCEPT_PASSWORD_DRILL_T701" >&2
touch "$out/shot.png"
case "$*" in
  *p-workbench-css-cascade.mjs*)
    [[ -n ${HOST_UNREADABLE_ROOTFS:-} || -d ${modules%%,*}/postcss ]]
    [[ -z $expected_css || ( ( -n ${HOST_UNREADABLE_ROOTFS:-} || -f $expected_css ) && $* == *"-e PICO_EXPECTED_CSS=/acc/pico-css-expected.css"* ) ]]
    for file in package.json postcss.config.cjs tailwind.config.cjs vite.config.ts scripts/picoCssExpected.mjs; do
      [[ -f $tree/apps/librechat/client/$file ]]
    done
    if [[ -n ${DIAG:-} ]]; then
      echo "FAIL Expected .progress-text-wrapper before md:text-sm $EDU_SMOKE_PASSWORD /login?ticket=private-ticket" >&2
      echo "Missing .pico-wb-sidebar { font-size:14px }" >&2
      exit 1
    fi ;;
  *p-workbench-ui-live.mjs*)
    [[ -n ${HOST_UNREADABLE_ROOTFS:-} || -d ${modules%%,*}/sse.js ]] ;;
  *p-workbench-i18n.mjs*)
    if [[ -n ${DIAG:-} ]]; then
      echo "Error: FAIL browser=fr stored=en-US expected=en-US" >&2
      echo "    [cause]: Error: /login?ticket=private-ticket" >&2
      exit 1
    fi ;;
  *launch.mjs*)
    printf 'step %s\n' {1..200}
    echo "launch $ACCEPT_PASSWORD_DRILL_T701 https://example.invalid/login?ticket=private-ticket&lang=fr"
    echo "browserType.launch: Chromium exited $EDU_SMOKE_PASSWORD" >&2
    echo "    at main (/acc/src/launch.mjs:12:3)" >&2
    exit 1 ;;
  *module.mjs*)
    echo "Error: Cannot find module 'playwright-core'" >&2
    echo "    at Module._resolveFilename (node:internal/modules/cjs/loader:123:4)" >&2
    exit 1 ;;
  *bad.mjs*) exit 1 ;;
  *during.mjs*)
    echo checking >"$HOME/checking"
    read -r -t 5 message <"$HOME/deploying"
    [[ $message == *"waiting up to"* && ! -e $HOME/switched ]] ;;
  *late.mjs*) echo "$(( $(cat "$HOME/now") + 3000 ))" >"$HOME/now" ;;
  *unfinished.mjs*) echo "$(( $(cat "$HOME/now") + 340 ))" >"$HOME/now"; exit 124 ;;
  *dawn.mjs*) echo "$DAWN" >"$HOME/now"; exit 124 ;;
  *cap.mjs*) exit 124 ;;
  *hung.mjs*)
    trap '' TERM
    echo "hung before timeout $ACCEPT_PASSWORD_DRILL_T701"
    sleep 30 ;;
  *sigterm.mjs*)
    trap '' TERM
    echo $$ >"$HOME/sigpid"
    echo "sigterm mid-run $ACCEPT_PASSWORD_DRILL_T701"
    echo ready >"$HOME/sigready"
    sleep 30 ;;
  *oom.mjs*) exit 137 ;;
esac
SH
chmod +x "$tmp/bin/"*
service=$root/deploy/systemd/pico-acceptance.service
timer=$root/deploy/systemd/pico-acceptance.timer
check '08:00 起排、白天不补跑' 'grep -Fxq "OnCalendar=*-*-* 08:00:00" "$timer" && grep -Fxq Persistent=false "$timer"'
check '服务失败发信、限时低优先级' 'grep -Fxq OnFailure=edu-backup-onfailure@%n.service "$service" && grep -Fxq Nice=10 "$service" && grep -Fxq TimeoutStartSec=3300 "$service"'
cp "$root/scripts/acceptance-daily.sh" scripts/
midnight=$(TZ=Asia/Shanghai date -d '2026-12-17 00:00' +%s)
export DAWN=$((midnight + 6 * 3600))
manifest=$root/scripts/acceptance-daily.txt
while read -r name sep cards sep runtime entry args; do
  [[ -n $name && $name != '#'* ]] || continue
  check "登记入口存在 $name" '[[ -f $root/$entry ]]'
done <"$manifest"
check '登演练号的检查都把截图和报告写 /out（整跑只读挂载仓库）' '! grep -v "^#" "$manifest" | grep -F -- --edu-login | grep -qvF -- "--out /out"'
# 依赖故障和诊断用这三条真实命令，后续登记新检查不改变这组的分母。
sample=$(awk '$1 ~ /^p-workbench-(css-cascade|i18n|ui-live)$/' "$manifest")
run() {
  rm -f "$tmp/waits" "$tmp/notes" "$tmp/calls" "$tmp/limits" "$tmp/rms"
  printf '%b' "$1" >scripts/acceptance-daily.txt
  echo live >apps/librechat/client/src/probe
  git add apps scripts
  REV=$(git write-tree)
  export REV
  echo changing >apps/librechat/client/src/probe
  echo '# 部署树已换版' >scripts/acceptance-daily.txt
  echo "${START:-$midnight}" >"$tmp/now"
  rc=0
  /usr/bin/timeout 10 bash scripts/acceptance-daily.sh >"$tmp/log" 2>&1 || rc=$?
  out=$(echo "$ACCEPT_OUT_ROOT"/20*-daily)
  report=$out/summary.txt
  if [[ $rc != "$2" ]]; then echo "FAIL want=$2 got=$rc"; cat "$tmp/log"; fail=1; fi
  check '日志、参数、结果和留言无口令' '[[ -f $report ]] && ! grep -rEq "offline=secret|offlinepassword|private-ticket" "$tmp/log" "$ACCEPT_OUT_ROOT" "$tmp/calls" "$tmp/notes" "$tmp/limits" 2>/dev/null'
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
check '跑完放锁' '[[ $rc == 0 ]] && flock -n "$PICO_ACCEPT_LOCK" true && flock -n "$PICO_EDU_ACCEPT_LOCK" true && flock -n "$PICO_DEPLOY_LOCK" true'

# edu-core 验收锁被占时，每日验收不阻塞、照常通过。
reset_run
exec 8>>"$PICO_EDU_ACCEPT_LOCK"
flock 8
EDU_LOCK_BUSY=1 run "$ok" 0
check 'edu-core 验收持锁期间每日验收不阻塞、不碰 edu-core 锁' 'grep -q "^PASS alpha" "$report" && flock -n "$PICO_ACCEPT_LOCK" true'
exec 8>&-

# 等检查进入容器后再模拟发版。发版能拿到 fd 9，在切容器前须等整跑放开 fd 6。
reset_run
mkfifo "$tmp/checking" "$tmp/deploying"
exec 4<>"$tmp/checking" 5<>"$tmp/deploying"
(
  read -r -t 5 _ <&4
  exec 9>>"$PICO_DEPLOY_LOCK"
  flock -n 9
  . scripts/edu-accept-lock.sh
  PICO_DEPLOY_SHA=fixture pico_accept_lock_take >&5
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
check '红后放锁' '[[ $rc == 1 ]] && flock -n "$PICO_ACCEPT_LOCK" true && flock -n "$PICO_EDU_ACCEPT_LOCK" true'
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
ACCEPT_DEADLINE=$((midnight + 100)) run "first · #1 · node unfinished.mjs\n$ok" 1
check '宽限仍未完记没跑到' 'grep -q -- "-k 10 340 docker run" "$tmp/limits" && [[ $(grep -c "^没跑到" "$report") == 2 && $(wc -l <"$tmp/calls") == 1 ]]'
reset_run
ACCEPT_DEADLINE=$((midnight + 100)) run "oom · #1 · node oom.mjs\n$ok" 1
check '宽限期内非超时 137（如 OOM）记红并继续，不误吞为宽限到时' 'grep -q "^FAIL oom · #1 · exit 137" "$report" && grep -q "^PASS alpha" "$report"'
reset_run
run "first · #1 · node cap.mjs\n$ok" 1
check '单条超时记红，继续下一条' 'grep -q -- "-k 10 1200 docker run" "$tmp/limits" && grep -q "^FAIL first" "$report" && grep -q "^PASS alpha" "$report" && grep -q "^rm -f pico-acc-" "$tmp/rms"'
reset_run
ACCEPT_ITEM_LIMIT=1 ACCEPT_KILL_AFTER=1 run "hung · #1886 · node hung.mjs\n$ok" 1
check '反例：容器忽略 SIGTERM 卡死时硬杀、强清容器、保留脱敏诊断、落汇总并放锁' '
  grep -q -- "-k 1 1 docker run" "$tmp/limits" &&
  grep -q "^rm -f pico-acc-" "$tmp/rms" &&
  grep -Fq "hung before timeout [REDACTED]" "$out/hung/failure.txt" &&
  grep -q "^FAIL hung · #1886 · exit 137" "$report" &&
  grep -q "^PASS alpha" "$report" &&
  tail -1 "$report" | grep -q "1/2 FAIL" &&
  flock -n "$PICO_ACCEPT_LOCK" true'

# 反例：外部向脚本发 SIGTERM（如 systemd TimeoutStartSec 到时），应立刻中断并落盘诊断与汇总、强清容器、放锁。
reset_run
rm -f "$tmp/waits" "$tmp/notes" "$tmp/calls" "$tmp/limits" "$tmp/rms" "$tmp/sigready" "$tmp/sigpid"
mkfifo "$tmp/sigready"
printf '%b' "sig · #1886 · node sigterm.mjs\n$ok" >scripts/acceptance-daily.txt
echo live >apps/librechat/client/src/probe
git add apps scripts
REV=$(git write-tree)
export REV
echo "$midnight" >"$tmp/now"
sig_start=$SECONDS
bash scripts/acceptance-daily.sh >"$tmp/log" 2>&1 &
acc_pid=$!
read -r -t 5 _ <"$tmp/sigready"
sig_child=$(cat "$tmp/sigpid")
kill -TERM "$acc_pid"
rc=0
wait "$acc_pid" || rc=$?
sig_elapsed=$((SECONDS - sig_start))
out=$(echo "$ACCEPT_OUT_ROOT"/20*-daily)
report=$out/summary.txt
check '反例：外部 SIGTERM 立即中断、强杀忽略 TERM 的子进程组、强清容器、保留脱敏诊断、落汇总并放锁' '
  [[ $rc == 143 && $sig_elapsed -lt 5 ]] &&
  ! kill -0 "$sig_child" 2>/dev/null &&
  grep -q "^rm -f pico-acc-" "$tmp/rms" &&
  grep -Fq "sigterm mid-run [REDACTED]" "$out/sig/failure.txt" &&
  ! grep -Fq "offlinepassword" "$out/sig/failure.txt" &&
  grep -Fxq "没跑到 sig · #1886 · 收到中止信号" "$report" &&
  tail -1 "$report" | grep -q "^acceptance 0/2 FAIL" &&
  flock -n "$PICO_ACCEPT_LOCK" true'
rm -f "$tmp/sigready" "$tmp/sigpid"
for lock in "$PICO_DEPLOY_LOCK" "$PICO_ACCEPT_LOCK"; do
  reset_run
  exec 8>>"$lock"
  flock 8
  start=$SECONDS
  ACCEPT_DEADLINE=$((midnight + 1)) run "$ok" 6
  check "排队到截止不跑，记一行 $lock" '[[ $SECONDS -gt $start && ! -e $tmp/calls && $(wc -l <"$report") == 1 ]] && grep -q 截止 "$report"'
  exec 8>&-
done
reset_run
run 'netns · #1 · node netns.mjs' 0
check '检查容器用桥接网络，不用主机网络、不预加载代理' 'grep -q "^PASS netns" "$report" && ! grep -q -e "--network host" -e NODE_OPTIONS "$tmp/calls"'
reset_run
UNAVAILABLE=1 run "$sample" 1
check '没有 LibreChat 容器，各项记没跑到、不开容器、不留言、放锁' '
  [[ -f $report && ! -e $tmp/calls && ! -f $tmp/notes ]] &&
  [[ $(grep -c "^没跑到 p-workbench-.* · 取不到 LibreChat 容器目录$" "$report") == 3 ]] &&
  tail -1 "$report" | grep -q "0/3 FAIL" && flock -n "$PICO_ACCEPT_LOCK" true'
reset_run
STOPPED=1 run "$sample" 1
check '容器根目录不在挂载表（已停），同样记没跑到' '
  [[ ! -e $tmp/calls && $(grep -c "^没跑到 .*取不到 LibreChat 容器目录$" "$report") == 3 ]]'
reset_run
chmod 000 "$tmp/rootfs"
HOST_UNREADABLE_ROOTFS=1 run "$sample" 0
chmod 700 "$tmp/rootfs"
check '宿主不可 stat /var/lib/docker 时仍经 docker exec 挂上生产依赖与预编译预期 CSS，不再挂 client/node_modules 或 .vite-temp' '
  [[ $(grep -c "^PASS p-workbench-" "$report") == 3 ]] &&
  [[ $(grep -cF "type=bind,src=$app/node_modules,dst=/acc/src/apps/librechat/node_modules,readonly" "$tmp/calls") == 3 ]] &&
  [[ $(grep -cF "type=bind,src=$app/client/pico-css-expected.css,dst=/acc/pico-css-expected.css,readonly" "$tmp/calls") == 3 ]] &&
  [[ $(grep -cF -- "-e PICO_EXPECTED_CSS=/acc/pico-css-expected.css" "$tmp/calls") == 3 ]] &&
  ! grep -Eq "client/node_modules|\.vite-temp" "$tmp/calls"'
reset_run
NO_EXPECTED_CSS=1 run "$ok" 0
check '反例：旧镜像缺 pico-css-expected.css 时不挂无效文件、不传 PICO_EXPECTED_CSS，不拖挂其他检查' '
  grep -q "^PASS alpha" "$report" &&
  ! grep -Fq "pico-css-expected.css" "$tmp/calls" &&
  ! grep -Fq "PICO_EXPECTED_CSS" "$tmp/calls"'
startup='image · #106 · node startup.mjs'
for code in 125 126 127; do
  reset_run
  DOCKER_RC=$code run "$startup\n$ok" 1
  check "docker run 退出 $code 记没跑到，不留言，继续下一项" '
    grep -Fxq "没跑到 image · #106 · 容器没起来" "$report" &&
    grep -q "^PASS alpha " "$report" && tail -1 "$report" | grep -q "1/2 FAIL" &&
    [[ ! -e $tmp/notes ]] && grep -Fq "No such image" "$out/image/failure.txt"'
done
reset_run
DOCKER_RC=125 run "$startup\nbrowser · #107 · node launch.mjs\nmodule · #108 · node module.mjs" 1
check '同轮只留言浏览器和 Node 检查红项，不贴容器或报错详情' '
  [[ $(grep -c "^issue comment" "$tmp/notes") == 1 ]] &&
  grep -q "browser.*#107" "$tmp/notes" && grep -q "module.*#108" "$tmp/notes" &&
  ! grep -Eq "image|#106" "$tmp/notes" &&
  ! grep -Eq "No such image|Chromium|Cannot find|at main" "$tmp/notes" "$tmp/log"'
failure=$out/browser/failure.txt
check '合并输出只留末 200 行，保留脱敏后的 Chromium 报错和调用栈' '
  [[ $(wc -l <"$failure") == 200 && $(head -1 "$failure") == "step 4" ]] &&
  grep -Fxq "launch [REDACTED] https://example.invalid/login?[REDACTED]" "$failure" &&
  grep -Fxq "browserType.launch: Chromium exited [REDACTED]" "$failure" &&
  grep -Fxq "    at main (/acc/src/launch.mjs:12:3)" "$failure"'
check '保留 Node 加载依赖失败的原文和调用栈' '
  grep -Fq "Error: Cannot find module" "$out/module/failure.txt" &&
  grep -Fq "    at Module._resolveFilename" "$out/module/failure.txt"'
reset_run
START=$((DAWN - 600)) LOCK_AT=$((DAWN + 300)) run "$ok" 6
check '北京 05:50 排队，最晚等到 06:00，06:05 拿锁不开检查' '
  grep -qx "600 9" "$tmp/waits" && [[ ! -f $tmp/calls ]] && grep -q 截止 "$report"'
reset_run
START=$((DAWN - 600)) run "first · #1 · node dawn.mjs\n$ok" 1
check '北京 06:00 同时截断宽限和后续检查' '
  grep -q -- "^-k 10 600 docker run" "$tmp/limits" && [[ $(grep -c "^没跑到" "$report") == 2 && $(wc -l <"$tmp/calls") == 1 ]]'
reset_run
START=$((midnight - 7200)) run "$ok" 0
check '北京 22:00 开跑仍有 50 分钟预算' 'grep -qx "3000 9" "$tmp/waits" && grep -q "^PASS alpha" "$report"'
reset_run
DIAG=1 run "$sample" 1
check '保留 CSS 规则和匿名语言用例的脱敏摘要，留言无详情' '
  grep -rFq "Expected .progress-text-wrapper" "$out/p-workbench-css-cascade" &&
  grep -rFq "Missing .pico-wb-sidebar" "$out/p-workbench-css-cascade" &&
  grep -rFq "browser=fr stored=en-US expected=en-US" "$out/p-workbench-i18n" &&
  ! grep -Eq "原始报错|progress-text|browser=|Missing" "$tmp/notes" "$tmp/log" &&
  [[ $(grep -c "^issue comment" "$tmp/notes") == 1 ]]'
[[ $fail == 0 ]] && echo 'acceptance-daily test PASS' || exit 1
