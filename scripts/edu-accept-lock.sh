#!/usr/bin/env bash
# Sourced by prod-update.impl.sh. Same ECS host as edu-core. Recreating pico-api while an
# edu-core check is asking Pico turned that check red (edu-core#4696 → #4735). Those checks
# hold ~/.edu-core/acceptance-groups/pico.lock shared (edu-core scripts/acceptance.sh, #11558),
# so the deploy takes just that lock exclusively before drain + recreate and holds it to the
# end (fd 8, closed on exit). Runs that own the whole host (nightly full run, library batches)
# take ~/.edu-core/acceptance.lock exclusively and no group, so the deploy also joins that lock
# shared, on fd 7: edu-core's try_turn stops every check only for `flock -w … 8` (#1858). It
# blocks instead of polling, or it would miss the gap between two nightly batches; a batch can
# own the host for about an hour, hence 90 minutes. Neither wait holds other checks back.
# No retry, no skip on timeout: past the wait we stop before touching containers.
# Host without ~/.edu-core: no-op.
edu_accept_lock_take() {
  local lock="${PICO_EDU_ACCEPT_LOCK:-$HOME/.edu-core/acceptance-groups/pico.lock}"
  local host_dir; host_dir="$(dirname "$(dirname "$lock")")"
  local wait_min="${PICO_EDU_ACCEPT_LOCK_WAIT_MIN:-30}"
  local host_wait_min="${PICO_EDU_ACCEPT_LOCK_WAIT_MIN:-90}"
  if [ ! -d "$host_dir" ]; then
    echo "[pico] edu-core acceptance lock: $host_dir absent — skip"
    return 0
  fi
  mkdir -p "$(dirname "$lock")"
  exec 8>>"$lock"
  if ! flock -n 8; then
    echo "[pico] edu-core checks are asking Pico — waiting up to ${wait_min}m"
    if ! flock -w "$((wait_min * 60))" 8; then
      echo "[pico] BLOCKED: edu-core checks still asking Pico after ${wait_min}m ($lock); containers untouched" >&2
      return 17
    fi
  fi
  exec 7>>"$host_dir/acceptance.lock"
  if ! flock -n -s 7; then
    echo "[pico] a full edu-core run owns the host — waiting up to ${host_wait_min}m"
    if ! flock -s -w "$((host_wait_min * 60))" 7; then
      echo "[pico] BLOCKED: a full edu-core run still owns the host after ${host_wait_min}m ($host_dir/acceptance.lock); containers untouched" >&2
      return 17
    fi
  fi
  echo "[pico] edu-core pico group lock held"
}

# Dedicated Pico acceptance lock (fd 6): serializes pico-acceptance.sh against
# prod-update container recreation without holding ~/.edu-core/acceptance.lock.
pico_accept_lock_take() {
  local lock="${PICO_ACCEPT_LOCK:-/tmp/pico-acceptance.lock}"
  local wait_s="${PICO_ACCEPT_LOCK_WAIT_S:-$(( ${PICO_ACCEPT_LOCK_WAIT_MIN:-60} * 60 ))}"
  local owner="${PICO_ACCEPT_OWNER:-pico-deploy}"
  mkdir -p "$(dirname "$lock")"
  exec 6>>"$lock"
  if ! flock -n 6; then
    echo "[pico] pico acceptance running ($(cat "$lock.owner" 2>/dev/null || echo unknown)) — waiting up to ${wait_s}s"
    if ! flock -w "$wait_s" 6; then
      echo "[pico] BLOCKED: pico acceptance lock not free after ${wait_s}s ($lock.owner); containers untouched" >&2
      return 17
    fi
  fi
  printf '%s pid=%s %s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$$" "$owner" "${PICO_DEPLOY_SHA:-?}" >"$lock.owner"
  echo "[pico] pico acceptance lock held"
}
