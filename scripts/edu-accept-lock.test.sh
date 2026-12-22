#!/usr/bin/env bash
# Fixture tests for scripts/edu-accept-lock.sh (edu-core#4735). Temp lock dir, no docker.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'pkill -P $$ 2>/dev/null; kill $(jobs -p) 2>/dev/null; rm -rf "$T"' EXIT
fail=0
n=0
check() {  # check <name> <want-rc> <got-rc> <out> <grep>
  n=$((n + 1))
  if [ "$3" -ne "$2" ] || ! grep -q -- "$5" <<<"$4"; then
    echo "FAIL $n $1: want rc=$2 + '$5', got rc=$3"; printf '%s\n' "$4"; fail=1
  else
    echo "ok   $n $1"
  fi
}
take() {  # run in a child shell like the impl does
  PICO_EDU_ACCEPT_LOCK="$1" PICO_DEPLOY_SHA=abc \
    bash -c ". '$ROOT/scripts/edu-accept-lock.sh'; edu_accept_lock_take; rc=\$?; [ \$rc -eq 0 ] && flock -n 8 && echo HELD8; exit \$rc" 2>&1
}

out="$(take "$T/none/acceptance.lock")"; check "no ~/.edu-core → skip" 0 $? "$out" "absent — skip"

L="$T/acceptance.lock"
out="$(take "$L")"; check "free lock → held" 0 $? "$out" "HELD8"
grep -q " pico-deploy abc$" "$L.owner" && echo "ok   owner pico-deploy" || { echo "FAIL owner: $(cat "$L.owner")"; fail=1; }

echo "x ship-queue sha" >"$L.owner"
flock -s "$L" sleep 3 >/dev/null 2>&1 & sleep 0.3
t0=$SECONDS; out="$(take "$L")"; rc=$?
check "checks running → waits 10 minutes at most, then held" 0 $rc "$out" "waiting up to 10m"
[ $((SECONDS - t0)) -ge 2 ] && echo "ok   waited for holder" || { echo "FAIL did not wait"; fail=1; }
flock "$L" sleep 1 >/dev/null 2>&1 & sleep 0.3
out="$(take "$L")"; check "nightly full run holds it alone → waits up to 90, then held" 0 $? "$out" "waiting up to 90m"

# edu-core lets new checks in on shared locks and only holds them back for a waiter it
# recognises: `flock -w … 8` with fd 8 on this lock (scripts/acceptance.sh try_turn).
flock "$L" sleep 3 >/dev/null 2>&1 & sleep 0.3
take "$L" >/dev/null 2>&1 & sleep 0.5
seen=
for proc in /proc/[0-9]*; do
  [ "$proc/fd/8" -ef "$L" ] || continue
  mapfile -d '' -t cmd 2>/dev/null <"$proc/cmdline" || continue
  [ "${cmd[0]##*/} ${cmd[1]:-} ${cmd[-1]}" = "flock -w 8" ] && seen=1
done
[ "$seen" ] && echo "ok   edu-core sees the deploy waiting" || { echo "FAIL edu-core cannot see the deploy waiting"; fail=1; }
wait $!

flock "$L" sleep 100 >/dev/null 2>&1 & sleep 0.3
out="$(PICO_EDU_ACCEPT_LOCK="$L" PICO_EDU_ACCEPT_LOCK_WAIT_MIN=0 bash -c ". '$ROOT/scripts/edu-accept-lock.sh'; edu_accept_lock_take || exit \$?; echo REACHED" 2>&1)"
check "timeout → BLOCKED rc 17, stops" 17 $? "$out" "BLOCKED"
grep -q REACHED <<<"$out" && { echo "FAIL went on after timeout"; fail=1; }

grep -q 'pico_accept_lock_take' "$ROOT/scripts/prod-update.impl.sh" \
  && grep -q 'edu_accept_lock_take' "$ROOT/scripts/prod-update.impl.sh" \
  && awk '/pico_accept_lock_take/{p=NR} /edu_accept_lock_take/{a=NR} /^inflight="\$\(inflight_runs_now\)"/{b=NR} END{exit !(p && a && b && p<a && a<b)}' "$ROOT/scripts/prod-update.impl.sh" \
  && echo "ok   impl takes pico lock then edu lock before drain / recreate" || { echo "FAIL impl wiring"; fail=1; }

take_pico() {
  PICO_ACCEPT_LOCK="$1" PICO_ACCEPT_LOCK_WAIT_S="${2:-60}" PICO_ACCEPT_OWNER="${3:-pico-deploy}" PICO_DEPLOY_SHA=abc \
    bash -c ". '$ROOT/scripts/edu-accept-lock.sh'; pico_accept_lock_take; rc=\$?; [ \$rc -eq 0 ] && flock -n 6 && echo HELD6; exit \$rc" 2>&1
}

PL="$T/sub/pico-acceptance.lock"
out="$(take_pico "$PL")"; check "pico lock free → creates parent & held" 0 $? "$out" "HELD6"
grep -q " pico-deploy abc$" "$PL.owner" && echo "ok   pico owner default" || { echo "FAIL pico owner: $(cat "$PL.owner" 2>/dev/null)"; fail=1; }

out="$(take_pico "$PL" 60 pico-acceptance)"; check "pico lock custom owner" 0 $? "$out" "HELD6"
grep -q " pico-acceptance abc$" "$PL.owner" && echo "ok   pico owner custom" || { echo "FAIL pico custom owner: $(cat "$PL.owner" 2>/dev/null)"; fail=1; }

echo "x pico-acceptance sha" >"$PL.owner"
flock "$PL" sleep 2 >/dev/null 2>&1 & sleep 0.3
t0=$SECONDS; out="$(take_pico "$PL" 10)"; rc=$?
check "pico lock busy → waits, then held" 0 $rc "$out" "waiting up to"
[ $((SECONDS - t0)) -ge 1 ] && echo "ok   pico waited for holder" || { echo "FAIL pico did not wait"; fail=1; }

flock "$PL" sleep 100 >/dev/null 2>&1 & sleep 0.3
out="$(PICO_ACCEPT_LOCK="$PL" PICO_ACCEPT_LOCK_WAIT_S=0 bash -c ". '$ROOT/scripts/edu-accept-lock.sh'; pico_accept_lock_take || exit \$?; echo REACHED" 2>&1)"
check "pico lock timeout → BLOCKED rc 17, stops" 17 $? "$out" "BLOCKED"
grep -q REACHED <<<"$out" && { echo "FAIL pico went on after timeout"; fail=1; }

[ "$fail" = 0 ] && echo "edu-accept-lock: all ok" || exit 1
