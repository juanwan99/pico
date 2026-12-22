#!/usr/bin/env bash
# Sourced by prod-update.impl.sh. Same ECS host as edu-core: every edu-core
# acceptance run (after its ship, daily full suite, manual) holds
# ~/.edu-core/acceptance.lock and talks to Pico. Recreating pico-api mid-run
# turned edu-core acceptance red (edu-core#4696 → #4735). So the deploy queues
# for that lock before drain + recreate and holds it to the end (fd 8, closed
# on exit). Keep it `flock -w … 8`: that is how edu-core's acceptance.sh knows a
# deploy is waiting and stops letting new checks in, so it waits 10 minutes at most;
# 90 when the holder is exclusive (nightly full run): new checks are shut out anyway.
# Not edu-core's ship.lock: edu-core ship smoke does not hit Pico.
# No retry, no skip on timeout: past the wait we stop before touching containers.
# Host without ~/.edu-core: no-op.
edu_accept_lock_take() {
  local lock="${PICO_EDU_ACCEPT_LOCK:-$HOME/.edu-core/acceptance.lock}"
  local wait_min=10
  if [ ! -d "$(dirname "$lock")" ]; then
    echo "[pico] edu-core acceptance lock: $(dirname "$lock") absent — skip"
    return 0
  fi
  exec 8>>"$lock"
  if ! flock -n 8; then
    flock -n -s "$lock" true || wait_min=90
    wait_min="${PICO_EDU_ACCEPT_LOCK_WAIT_MIN:-$wait_min}"
    echo "[pico] edu-core acceptance running ($(cat "$lock.owner" 2>/dev/null || echo unknown)) — waiting up to ${wait_min}m"
    if ! flock -w "$((wait_min * 60))" 8; then
      echo "[pico] BLOCKED: edu-core acceptance lock not free after ${wait_min}m ($lock.owner); containers untouched" >&2
      return 17
    fi
  fi
  # edu-core ship-follow only voids owners containing " ship "; this one it leaves alone.
  printf '%s pid=%s pico-deploy %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$$" "${PICO_DEPLOY_SHA:-?}" >"$lock.owner"
  echo "[pico] edu-core acceptance lock held"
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
