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

out="$(take "$T/none/acceptance-groups/pico.lock")"; check "no ~/.edu-core → skip" 0 $? "$out" "absent — skip"

mkdir "$T/.edu-core"
L="$T/.edu-core/acceptance-groups/pico.lock"
out="$(take "$L")"; check "group never used → made and held" 0 $? "$out" "HELD8"

# The default path is the one edu-core's checks share; acceptance.lock is only joined shared,
# so other checks still get in while a deploy holds it (#1858).
A="$T/.edu-core/acceptance.lock"
out="$(HOME="$T" PICO_DEPLOY_SHA=abc bash -c ". '$ROOT/scripts/edu-accept-lock.sh'; edu_accept_lock_take && ! flock -n -s '$L' true && flock -n -s '$A' true && ! flock -n '$A' true && echo ONLY_GROUP" 2>&1)"
check "default: pico group alone, whole-host lock shared" 0 $? "$out" "ONLY_GROUP"

# A full run holds it alone and retakes it 0.3s after each batch: the deploy must get in at the gap,
# without looking like the `flock -w … 8` waiter that makes edu-core hold every check back.
( flock "$A" sleep 2; sleep 0.3; flock "$A" sleep 5 ) >/dev/null 2>&1 & sleep 0.3
t0=$SECONDS; take "$L" >"$T/out" 2>&1 & deploy=$!; sleep 0.7
seen=
for q in /proc/[0-9]*; do [ "$q/fd/8" -ef "$A" ] && seen=1; done
[ -z "$seen" ] && echo "ok   not queued on acceptance.lock fd 8" || { echo "FAIL queued on acceptance.lock fd 8"; fail=1; }
wait $deploy; check "full run owns the host → up to 90m, in at the gap between batches" 0 $? "$(cat "$T/out")" "waiting up to 90m"
took=$((SECONDS - t0)); { [ $took -ge 1 ] && [ $took -le 4 ]; } && echo "ok   got in at the gap" || { echo "FAIL took ${took}s"; fail=1; }
wait
flock "$A" sleep 100 >/dev/null 2>&1 & holder=$!; sleep 0.3
out="$(PICO_EDU_ACCEPT_LOCK_WAIT_MIN=0 take "$L")"; check "full run past the wait → BLOCKED rc 17" 17 $? "$out" "owns the host"
pkill -P $holder 2>/dev/null; kill $holder 2>/dev/null; wait $holder 2>/dev/null

flock -s "$L" sleep 3 >/dev/null 2>&1 & flock -s "$L" sleep 1 >/dev/null 2>&1 & sleep 0.3
t0=$SECONDS; out="$(take "$L")"; rc=$?
check "checks asking Pico → waits for the last one, then held" 0 $rc "$out" "waiting up to 30m"
[ $((SECONDS - t0)) -ge 2 ] && echo "ok   waited for holders" || { echo "FAIL did not wait"; fail=1; }

flock -s "$L" sleep 100 >/dev/null 2>&1 & sleep 0.3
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
