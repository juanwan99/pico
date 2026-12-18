#!/usr/bin/env bash
# pico#1765 · 同 edu-core scripts/acceptance-daily.sh，失败由用户单元发信。
set -euo pipefail
start=$(date +%s)
# 服务只在北京 22:00–06:00 启动。22 点后开跑，窗口在次日结束。
read -r day hour <<<"$(TZ=Asia/Shanghai date -d "@$start" '+%F %-H')"
if (( hour >= 22 )); then day="$day tomorrow"; fi
dawn=$(TZ=Asia/Shanghai date -d "$day 06:00" +%s)
deadline=${ACCEPT_DEADLINE:-$((start + 50 * 60))}
if (( deadline > dawn )); then deadline=$dawn; fi
stop=$((deadline + 240))
if (( stop > dawn )); then stop=$dawn; fi
root=$(cd "$(dirname "$0")/.." && pwd)
edu=$HOME/edu-core
out=$ACCEPT_OUT_ROOT/$(date +%Y%m%d-%H%M%S)-daily
mkdir -p "$out"
find "$ACCEPT_OUT_ROOT" -mindepth 1 -maxdepth 1 -type d -name '*-daily' -mtime +13 -exec rm -rf {} +
record() { echo "$1" | tee -a "$out/summary.txt"; }
left() {
  local seconds=$((deadline - $(date +%s)))
  echo "$((seconds > 0 ? seconds : 0))"
}
lock_timeout() {
  record 'acceptance 0/0 FAIL · 等发版锁或验收锁到整跑截止，没跑'
  exit 6
}

# 和发版按同一顺序取锁，但只等当前发版结束，随即关掉 fd 9。
. "$root/scripts/edu-accept-lock.sh"
exec 9>>"${PICO_DEPLOY_LOCK:-/tmp/pico-prod-update.lock}"
flock -w "$(left)" 9 || lock_timeout
exec 9>&-
(( $(left) > 0 )) || lock_timeout
mkdir -p "$HOME/.edu-core"
# 发版共用函数按整分钟等。只在取锁时把阻塞等待缩到整跑剩余秒数，仍由它持有 fd 7。
flock() {
  if [[ $1 == -w ]]; then set -- -w "$(left)" "${@:3}"; fi
  command flock "$@"
}
PICO_DEPLOY_SHA=acceptance-daily PICO_EDU_ACCEPT_LOCK_WAIT_MIN=50 edu_accept_lock_take || lock_timeout
unset -f flock
(( $(left) > 0 )) || lock_timeout

rev=$(curl -fsS -m 5 http://127.0.0.1:18765/health | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])')
tree=$(mktemp -d)
trap 'rm -rf "$tree"' EXIT
client=apps/librechat/client
git -C "$root" archive "$rev" scripts "$client"/{src,package.json,postcss.config.cjs,tailwind.config.cjs,vite.config.ts} |
  tar -x -C "$tree"
checks=$(awk 'NF && $1 !~ /^#/ { gsub(/[[:blank:]]+·[[:blank:]]+/, "\t"); print }' \
  "$tree/scripts/acceptance-daily.txt")
if [[ -z $checks ]]; then
  record 'acceptance 0/0 PASS · 清单空'
  exit 0
fi

# 同 edu-core scripts/acceptance.sh 的镜像标签。检查在 /acc/src 下，直接用 /acc/node_modules。
acc=$edu/tests/acceptance
tag=$(cat "$edu/deploy/acceptance/Dockerfile" "$acc/package.json" "$acc/package-lock.json" | sha256sum | cut -c1-12)
# 同 e2e-smoke.sh --prod。宿主代理只在回环地址，Playwright 的 proxy 同时覆盖
# Chromium 和登录态检查清理会话用的 page.request。仅在整跑容器预加载。
cat >"$tree/proxy.cjs" <<'JS'
const { chromium } = require('playwright-core');
const launch = chromium.launch.bind(chromium);
chromium.launch = options => launch({ ...options, proxy: { server: 'http://127.0.0.1:7893' } });
JS

# ECS 的 npm ci 在 LibreChat 镜像内做。持锁期间不换容器，由 docker 守护进程只读挂入它的依赖目录。
# containerd 存储的 inspect 没有 MergedDir，按容器 ID 从挂载表取它的根目录；容器停了就取不到。
# Vite 读配置要在 client/node_modules/.vite-temp 写临时文件（镜像构建时已建），只给它挂内存盘。
cid=$(docker inspect -f '{{.Id}}' pico-librechat-1) &&
  app=$(findmnt -rn -t overlay -o TARGET | grep "/$cid$")/app || app=
mkdir -p "$tree/apps/librechat/node_modules" "$tree/$client/node_modules"

# 同 edu-core 的 env_val，只读演练号登录会用到的键。docker -e 只传键名。
passwords=()
while IFS= read -r line || [[ -n $line ]]; do
  case "$line" in
    ACCEPT_PASSWORD_DRILL_T701=*|EDU_ACCEPT_PASSWORD=*|EDU_SMOKE_PASSWORD=*)
      key=${line%%=*}
      value=${line#*=}
      value=${value%\"}; value=${value#\"}
      value=${value%\'}; value=${value#\'}
      export "$key=$value"
      passwords+=(-e "$key") ;;
  esac
done <"$edu/.env"

# 合并标准输出和错误，保留末 200 行，口令和网址参数脱敏后再落盘。
failure_summary() {
  tail -n 200 | python3 -c '
import os, re, sys
secrets = [v for k, v in os.environ.items() if "PASSWORD" in k and v]
for line in sys.stdin:
    for secret in secrets:
        line = line.replace(secret, "[REDACTED]")
    print(re.sub(r"\?\S+", "?[REDACTED]", line), end="")
'
}

passed=0
total=0
red=""
while IFS=$'\t' read -r name cards cmd; do
  total=$((total + 1))
  if [[ -z $app ]]; then
    record "没跑到 $name · $cards · 取不到 LibreChat 容器目录"
    continue
  fi
  now=$(date +%s)
  if (( now >= deadline )); then
    record "没跑到 $name · $cards · 过了整跑截止"
    continue
  fi
  # 同 edu-core lib/deadline.mjs，单项 20 分钟，最晚截止后 4 分钟停。
  limit=$((stop - now))
  if (( limit > 1200 )); then limit=1200; fi
  mkdir -p "$out/$name"
  rc=0
  timeout "$limit" docker run --init --rm --log-driver none --cpus 2 --memory 2g --shm-size=512m \
    --network host -e NODE_OPTIONS=--require=/acc/src/proxy.cjs \
    --user "$(id -u):$(id -g)" -e HOME=/tmp -w /acc/src \
    --mount "type=bind,src=$tree,dst=/acc/src,readonly" \
    --mount "type=bind,src=$app/node_modules,dst=/acc/src/apps/librechat/node_modules,readonly" \
    --mount "type=bind,src=$app/client/node_modules,dst=/acc/src/$client/node_modules,readonly" \
    --mount "type=tmpfs,dst=/acc/src/$client/node_modules/.vite-temp,tmpfs-mode=1777" \
    --mount "type=bind,src=$out/$name,dst=/out" \
    -e PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/local/bin/chromium "${passwords[@]}" \
    "edu-core-acceptance:$tag" nice -n 10 sh -c "exec $cmd" 2>&1 |
    failure_summary >"$out/$name/failure.txt" || rc=$?
  if (( rc == 0 )); then
    rm "$out/$name/failure.txt"
    find "$out/$name" -name '*.png' -type f -delete
    passed=$((passed + 1))
    record "PASS $name · $cards"
  elif (( rc == 125 || rc == 126 || rc == 127 )); then
    record "没跑到 $name · $cards · 容器没起来"
  elif (( rc == 124 && stop - now <= 1200 )); then
    record "没跑到 $name · $cards · 宽限到时"
  else
    record "FAIL $name · $cards · exit $rc"
    red+="- \`$name\`（$cards）"$'\n'
  fi
done <<<"$checks"
exec 7>&-

notify_line() {
  local lines card
  if ! lines=$(timeout 20 gh api repos/juanwan99/agent-policy/contents/lines.tsv -H 'Accept: application/vnd.github.raw'); then
    echo 'WARN 读不到线登记簿（agent-policy lines.tsv），留言没发' >&2
    return
  fi
  card=$(awk -F'\t' '$1 == "edu-core" && $2 == "Pico" { print $3; exit }' <<<"$lines")
  if [[ -z $card ]]; then
    echo 'WARN 线登记簿里没有 edu-core「Pico」，留言没发' >&2
    return
  fi
  timeout 20 gh issue comment "$card" -R juanwan99/edu-core --body "**Pico 每日整跑有红**
$red
ECS 结果目录 \`$out\`" >/dev/null || echo "WARN 留言 #$card 失败" >&2
}
if (( passed < total )); then
  record "acceptance $passed/$total FAIL · $rev"
  if [[ -n $red ]]; then notify_line; fi
  exit 1
fi
record "acceptance $passed/$total PASS · $rev"
