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
git -C "$root" archive "$rev" scripts apps/librechat/client/src | tar -x -C "$tree"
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

# ECS 的 npm ci 在 LibreChat 镜像内做。每项只从持锁期间的容器取自己用的包。
modules=$tree/apps/librechat/node_modules
mkdir -p "$modules"
copy_module() {
  timeout "$2" docker exec -w /app/node_modules pico-librechat-1 sh -ec '
    deps=$(node -p "Object.keys(require(\"./$1/package.json\").dependencies ?? {}).join(\" \")")
    tar -cf - "$1" $deps
  ' sh "$1" | tar -x -C "$modules"
}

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

# 登录检查在写报告前会直接报缺口令或锁冲突，只记固定原因。
# 其余只保留检查报出的失败行和多行 CSS 缺项，不落调用栈或网址参数。
failure_summary() {
  python3 -c '
import os, re, sys
secrets = [v for k, v in os.environ.items() if "PASSWORD" in k and v]
for line in sys.stdin:
    message = line.strip()
    if re.fullmatch(r"Set ACCEPT_PASSWORD_[A-Z0-9_]+, EDU_ACCEPT_PASSWORD or EDU_SMOKE_PASSWORD\.", message):
        print("演练号缺少口令")
    elif message == "同一账号正在运行，不能并发。":
        print("演练账号已被占用")
    elif message == "同一输出目录正在运行，不能并发。":
        print("输出目录已被占用")
    elif line.startswith(("FAIL ", "Error: FAIL ", "Missing ")):
        for secret in secrets:
            line = line.replace(secret, "[REDACTED]")
        print(re.sub(r"\?\S+", "?[REDACTED]", line), end="")
'
}

passed=0
total=0
red=""
while IFS=$'\t' read -r name cards cmd module; do
  total=$((total + 1))
  remaining=$(left)
  if [[ -n $module ]] && (( remaining > 0 )) && ! copy_module "$module" "$remaining"; then
    record "没跑到 $name · $cards · LibreChat 依赖 $module 获取失败"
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
    --mount "type=bind,src=$out/$name,dst=/out" \
    -e PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/local/bin/chromium "${passwords[@]}" \
    "edu-core-acceptance:$tag" nice -n 10 sh -c "exec $cmd" 2>&1 >/dev/null |
    failure_summary >"$out/$name/failure.txt" || rc=$?
  if (( rc == 0 )); then
    rm "$out/$name/failure.txt"
    find "$out/$name" -name '*.png' -type f -delete
    passed=$((passed + 1))
    record "PASS $name · $cards"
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
