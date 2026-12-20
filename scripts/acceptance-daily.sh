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

# 和发版按同一顺序先等当前发版结束并立即关掉 fd 9，再只持 Pico 自己的验收锁（fd 6），
# 不再独占 ~/.edu-core/acceptance.lock，避免每日浏览器验收阻塞 edu-core 验收队列。
. "$root/scripts/edu-accept-lock.sh"
exec 9>>"${PICO_DEPLOY_LOCK:-/tmp/pico-prod-update.lock}"
flock -w "$(left)" 9 || lock_timeout
exec 9>&-
(( $(left) > 0 )) || lock_timeout
PICO_ACCEPT_OWNER=pico-acceptance PICO_DEPLOY_SHA=acceptance-daily \
  PICO_ACCEPT_LOCK_WAIT_S="$(left)" pico_accept_lock_take || lock_timeout
(( $(left) > 0 )) || lock_timeout

rev=$(curl -fsS -m 5 http://127.0.0.1:18765/health | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])')
tree=$(mktemp -d)
active_pid=
active_cname=
active_raw=
active_name=
active_cards=
passed=0
total=0
expected_total=0
interrupted=0
summarized=0
cleanup() {
  if [[ -n $active_pid ]]; then
    kill -TERM -- "-$active_pid" "$active_pid" 2>/dev/null || true
  fi
  if [[ -n $active_cname ]]; then
    docker rm -f "$active_cname" >/dev/null 2>&1 || true
  fi
  if [[ -n $active_pid ]]; then
    if kill -0 "$active_pid" 2>/dev/null || kill -0 -- "-$active_pid" 2>/dev/null; then
      kill -KILL -- "-$active_pid" "$active_pid" 2>/dev/null || true
      wait "$active_pid" 2>/dev/null || true
      if [[ -n $active_cname ]]; then
        docker rm -f "$active_cname" >/dev/null 2>&1 || true
      fi
    else
      wait "$active_pid" 2>/dev/null || true
    fi
    active_pid=
  fi
  active_cname=
  if [[ -n $active_raw ]]; then
    if [[ -n $active_name && -d "$out/$active_name" && -f $active_raw ]]; then
      failure_summary <"$active_raw" >"$out/$active_name/failure.txt" || true
    fi
    rm -f "$active_raw"
    active_raw=
  fi
  if (( interrupted == 1 && summarized == 0 )); then
    if [[ -n $active_name ]]; then
      record "没跑到 $active_name · $active_cards · 收到中止信号"
      active_name=
      active_cards=
    fi
    local denom=$expected_total
    if (( denom < total )); then denom=$total; fi
    if (( denom > 0 )); then
      record "acceptance $passed/$denom FAIL · ${rev:-unknown}"
    fi
    summarized=1
  fi
  rm -rf "$tree"
}
on_signal() {
  interrupted=1
  exit 143
}
trap cleanup EXIT
trap on_signal INT TERM
client=apps/librechat/client
git -C "$root" archive "$rev" scripts "$client"/{src,scripts,package.json,postcss.config.cjs,tailwind.config.cjs,vite.config.ts} |
  tar -x -C "$tree"
checks=$(awk 'NF && $1 !~ /^#/ { gsub(/[[:blank:]]+·[[:blank:]]+/, "\t"); print }' \
  "$tree/scripts/acceptance-daily.txt")
if [[ -z $checks ]]; then
  record 'acceptance 0/0 PASS · 清单空'
  exit 0
fi
expected_total=$(wc -l <<<"$checks")

# 同 edu-core scripts/acceptance.sh 的镜像标签。检查在 /acc/src 下，直接用 /acc/node_modules。
acc=$edu/tests/acceptance
tag=$(cat "$edu/deploy/acceptance/Dockerfile" "$acc/package.json" "$acc/package-lock.json" | sha256sum | cut -c1-12)
# ECS 的 npm ci 在 LibreChat 镜像内做。持锁期间不换容器，由 docker 守护进程只读挂入它的生产依赖目录。
# containerd 存储的 inspect 没有 MergedDir，按容器 ID 从挂载表取它的根目录；容器停了就取不到。
# pruned 镜像不含 client/node_modules，预期 Pico CSS 在镜像构建阶段预编译并带源码摘要头。
cid=$(docker inspect -f '{{.Id}}' pico-librechat-1) &&
  app=$(findmnt -rn -t overlay -o TARGET | grep "/$cid$")/app || app=
mkdir -p "$tree/apps/librechat/node_modules"
expected_css_args=()
if [[ -n $app ]] && docker exec pico-librechat-1 test -f /app/client/pico-css-expected.css 2>/dev/null; then
  expected_css_args=(
    --mount "type=bind,src=$app/client/pico-css-expected.css,dst=/acc/pico-css-expected.css,readonly"
    -e PICO_EXPECTED_CSS=/acc/pico-css-expected.css
  )
fi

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
  # 同 edu-core lib/deadline.mjs，单项默认 20 分钟，最晚截止后 4 分钟停。
  item_limit=${ACCEPT_ITEM_LIMIT:-1200}
  limit=$((stop - now))
  if (( limit > item_limit )); then limit=$item_limit; fi
  mkdir -p "$out/$name"
  rc=0
  cname="pico-acc-$$-$total"
  raw=$(mktemp)
  active_cname=$cname
  active_raw=$raw
  active_name=$name
  active_cards=$cards
  # 网络（返修 2）：容器用自己的桥接网络，不用主机网络。生产机上沙箱、工作区容器随时起停，
  # 主机网卡一变，Chromium 就把各路在发的请求掐成 ERR_NETWORK_CHANGED，读用户失败跳登录页。
  # 同 edu-core 验收容器（edu-core#4287）。检查直连现网：原先预加载的宿主代理只改到镜像里那份
  # playwright-core，检查用的是 LibreChat 自带的 playwright，代理从没生效，一并删了。
  timeout -k "${ACCEPT_KILL_AFTER:-10}" "$limit" docker run --name "$cname" --init --rm --log-driver none --cpus 2 --memory 2g --shm-size=512m \
    --network bridge \
    --user "$(id -u):$(id -g)" -e HOME=/tmp -w /acc/src \
    --mount "type=bind,src=$tree,dst=/acc/src,readonly" \
    --mount "type=bind,src=$app/node_modules,dst=/acc/src/apps/librechat/node_modules,readonly" \
    "${expected_css_args[@]}" \
    --mount "type=bind,src=$out/$name,dst=/out" \
    -e PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/local/bin/chromium "${passwords[@]}" \
    "edu-core-acceptance:$tag" nice -n 10 sh -c "exec $cmd" 6>&- >"$raw" 2>&1 &
  active_pid=$!
  wait "$active_pid" || rc=$?
  active_pid=
  if (( rc != 0 )); then
    docker rm -f "$cname" >/dev/null 2>&1 || true
  fi
  active_cname=
  failure_summary <"$raw" >"$out/$name/failure.txt"
  rm -f "$raw"
  active_raw=
  active_name=
  active_cards=
  if (( rc == 0 )); then
    rm "$out/$name/failure.txt"
    find "$out/$name" -name '*.png' -type f -delete
    passed=$((passed + 1))
    record "PASS $name · $cards"
  elif (( rc == 125 || rc == 126 || rc == 127 )); then
    record "没跑到 $name · $cards · 容器没起来"
  elif (( stop - now <= item_limit && (rc == 124 || (rc == 137 && $(date +%s) - now >= limit)) )); then
    record "没跑到 $name · $cards · 宽限到时"
  else
    record "FAIL $name · $cards · exit $rc"
    red+="- \`$name\`（$cards）"$'\n'
  fi
done <<<"$checks"
exec 6>&-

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
  summarized=1
  record "acceptance $passed/$total FAIL · $rev"
  if [[ -n $red ]]; then notify_line; fi
  exit 1
fi
summarized=1
record "acceptance $passed/$total PASS · $rev"
