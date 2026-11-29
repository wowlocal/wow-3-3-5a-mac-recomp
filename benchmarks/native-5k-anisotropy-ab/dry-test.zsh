#!/bin/zsh
# usage: OCERZ_NATIVE_5K_ROOT=PRIVATE_5K_ROOT dry-test.zsh EMPTY_PRIVATE_DIR LIBRARY
# Offline checks of the anisotropy A/B launcher. Nothing here reads credentials, starts the client or uses the realm.
set -eu
work=${0:A:h}
root=${1:?}
library=${2:?}
: ${OCERZ_NATIVE_5K_ROOT:?}
[[ ! -e "$root" ]] || [[ -z "$(ls -A "$root")" ]]
mkdir -p "$root"
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; exit 1; }

# 1. Full unset/8/8/unset sequence through the private launcher with the stub client.
python3 "$work/run-ab.py" "$root/sequence" "$library" --dry-run | tee "$root/sequence.log"
for case in "$root"/sequence/native-5k-anisotropy-cap-*; do
    python3 - "$case" <<'PLAN'
import json, sys
from pathlib import Path
case = Path(sys.argv[1])
plan = json.loads((case / "dry-launch-plan.json").read_text())
cap = case.name.rsplit("-", 1)[1]
env = plan["env"]
assert plan["stdin"] is None and plan["app"].endswith("Wrath Native 5K Prefetch.app")
assert env.get("WINEMETALGL_MAX_ANISOTROPY", "unset") == cap
assert env["WINEMETALGL_SCENE_RESOLVE_HANDOFF"] == "1" and env["WINEMETALGL_COMMIT_DRAWS"] == "2048"
assert env["OCERZ_M32_SCENE_PREFETCH"] == "0" and env["WINEMETALGL_COLOR_ONLY_MSAA"] == "1"
assert env["OCERZ_HEADLESS_NATIVE_SIZE"] == "5120x2880" and env["OCERZ_HEADLESS_MAX_MSAA"] == "1"
assert plan["client_args"][-1] == "-nosound"
PLAN
done
pass "four arms launched with unset/8/8/unset and handoff 1"

# 2. A cap in the caller's environment must not reach the control arm.
mkdir "$root/leak"
env WINEMETALGL_MAX_ANISOTROPY=8 OCERZ_ANISOTROPY_CAP=8 OCERZ_AB_DRY_RUN=1 OCERZ_ANISOTROPY_LIBRARY="$library" \
    zsh "$work/launch-case.zsh" "$root/leak/case" 4 82 unset > "$root/leak/run.log" 2>&1
[[ "$(cat "$root/leak/case/anisotropy-mode.txt")" == "unset 1" ]] || fail "caller environment leaked into the control"
pass "caller WINEMETALGL_MAX_ANISOTROPY=8 cleared for the unset arm"

# 3. The witness rejects a wrong cap, a missing cap and a disabled handoff.
typeset -a stubs
stubs=()
start_stub() {
    mkdir -p "$root/witness/$1"
    env -i "${@:2}" python3 -I "$work/stub-client.py" serve "$root/witness/$1" "$library" > /dev/null 2>&1 &
    stubs+=($!)
    for tick in {1..40}; do [[ -s "$root/witness/$1/gpu.ns" ]] && break; sleep 0.05; done
    REPLY=$(awk 'NF==6 {print $1; exit}' "$root/witness/$1/gpu.ns")
}
expect() {
    local outcome=$1 pid=$2 cap=$3 handoff=$4 label=$5
    if python3 "$work/verify-anisotropy-env.py" "$pid" "$cap" "$handoff" > /dev/null 2>&1; then got=accept; else got=reject; fi
    [[ $got == $outcome ]] || fail "$label"
    pass "$label"
}
start_stub four WINEMETALGL_MAX_ANISOTROPY=4 WINEMETALGL_SCENE_RESOLVE_HANDOFF=1; four=$REPLY
start_stub none WINEMETALGL_SCENE_RESOLVE_HANDOFF=1; none=$REPLY
start_stub off WINEMETALGL_MAX_ANISOTROPY=8 WINEMETALGL_SCENE_RESOLVE_HANDOFF=0; off=$REPLY
start_stub eight WINEMETALGL_MAX_ANISOTROPY=8 WINEMETALGL_SCENE_RESOLVE_HANDOFF=1; eight=$REPLY
(( ${#stubs} == 4 )) && [[ -n "$four" && -n "$none" && -n "$off" && -n "$eight" ]] || fail "witness stubs did not start"
expect reject "$four" 8 1 "witness rejects cap 4 when 8 was requested"
expect reject "$four" unset 1 "witness rejects any cap in the control"
expect reject "$none" 8 1 "witness rejects a missing cap in the candidate"
expect reject "$off" 8 1 "witness rejects a disabled handoff"
expect reject "$eight" 08 1 "witness rejects a noncanonical requested cap"
expect accept "$eight" 8 1 "witness accepts cap 8 with handoff"
expect accept "$none" unset 1 "witness accepts the control"
kill "${stubs[@]}" 2>/dev/null || true
wait 2>/dev/null || true

# 4. Invalid caps stop before any launch.
for cap in 0 17 08 x; do
    if OCERZ_ANISOTROPY_LIBRARY="$library" OCERZ_AB_DRY_RUN=1 zsh "$work/launch-case.zsh" "$root/invalid-$cap" 4 82 "$cap" > /dev/null 2>&1; then
        fail "launch-case accepted cap $cap"
    fi
    [[ ! -e "$root/invalid-$cap" ]] || fail "launch-case created a case for cap $cap"
done
pass "launch-case refuses caps 0, 17, 08 and x"

# 5. No stub client remains: the case runner stops its own, and the witness stubs were stopped above.
sleep 0.5
if pgrep -f "$work/stub-client.py serve" > /dev/null; then fail "a stub client is still running"; fi
pass "no stub client remains"
