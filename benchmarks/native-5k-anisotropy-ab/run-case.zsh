#!/bin/zsh
set -eu
umask 077
out=${1:?}
mkdir -p "$out"
# Private copy for the anisotropy-cap A/B. Dry runs check the launch environment against a stub process and
# skip the monitor, sign-in, readbacks and timing window.
dry=${OCERZ_AB_DRY_RUN:-0}
[[ $dry == 0 || $dry == 1 ]]
repo=${0:A:h:h:h}
stub_command="${0:A:h}/stub-client.py serve"
shared='/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU'
printf '%s\n' "$out"
trial='/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth'
pid=''
watch=''
authwatch=''
cleanup() {
    if [[ -n "$pid" ]]; then
        local exe="/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU/Client/Wrath Native 5K Prefetch.app/Contents/MacOS/ocerz"
        local image=$(ps -p "$pid" -o comm= || true)
        if [[ "$image" == "$exe" || "$image" == /private"$exe" ]]; then kill -TERM "$pid" 2>/dev/null || true; fi
        if [[ $dry == 1 ]] && ps -p "$pid" -o command= | rg -qF -- "$stub_command"; then kill -TERM "$pid" 2>/dev/null || true; fi
    fi
    if [[ -n "$watch" ]]; then kill "$watch" 2>/dev/null || true; fi
    if [[ -n "$authwatch" ]]; then kill "$authwatch" 2>/dev/null || true; fi
}
trap cleanup EXIT
if [[ $dry == 0 ]]; then
"$shared/monitor" "${OCERZ_HEADLESS_MONITOR_SECONDS:-75}" > "$out/monitor.log" 2>&1 &
watch=$!
for index in {1..30}; do
    if rg -q '^Watching the headless trial' "$out/monitor.log"; then break; fi
    sleep 0.1
done
rg -q '^Watching the headless trial' "$out/monitor.log"
if [[ ! -f "$out/synthetic-login" ]]; then
    python3 "$trial/auth-watch.py" "$out" "$HOME/Library/Application Support/Wrath Trial/Test login.txt" > "$out/auth-watch.log" 2>&1 &
    authwatch=$!
    for tick in {1..20}; do
        if [[ -f "$out/auth-watch-ready" ]]; then break; fi
        sleep 0.1
    done
    test -f "$out/auth-watch-ready"
fi
fi
zsh "$0:A:h/launch.zsh" "$out"
for tick in {1..84}; do
    if [[ -s "$out/gpu.ns" ]]; then
        pid=$(awk 'NF==6 { print $1; exit }' "$out/gpu.ns")
        break
    fi
    sleep 0.25
done
[[ -n "$pid" ]]
if [[ $dry == 0 ]]; then
if [[ ! -f "$out/synthetic-login" ]]; then
    connected=0
    for tick in {1..240}; do
        if [[ -f "$out/authenticated-local" ]] ||
            lsof -nP -a -p "$pid" -iTCP -sTCP:ESTABLISHED | rg -q -- '->127\.0\.0\.1:8085'; then
            connected=1
            break
        fi
        sleep 0.25
    done
    (( connected )) || { printf 'The local realm did not confirm this sign-in\n'; exit 1; }
    touch "$out/read-character"
fi
for tick in {1..240}; do
    if [[ $(stat -f %z "$out/character.ppm" 2>/dev/null || true) == 44236817 ]]; then break; fi
    sleep 0.25
done
[[ $(stat -f %z "$out/character.ppm" 2>/dev/null || true) == 44236817 ]]
sips -s format png "$out/character.ppm" --out "$out/character.png" >/dev/null
if [[ -f "$out/synthetic-login" ]]; then
    printf 'Synthetic field state captured before any sign-in attempt\n'
    exit 0
fi
character_state=$("$trial/verify-character" "$out/character.png")
printf 'local sign-in state: %s\n' "$character_state"
if [[ "$character_state" != character ]]; then exit 1; fi
touch "$out/enter-world"
for tick in {1..200}; do
    if [[ $(stat -f %z "$out/world.ppm" 2>/dev/null || true) == 44236817 ]]; then break; fi
    sleep 0.25
done
[[ $(stat -f %z "$out/world.ppm" 2>/dev/null || true) == 44236817 ]]
sips -s format png "$out/world.ppm" --out "$out/world.png" >/dev/null
zsh "$trial/verify-fixture.zsh" "$out"
fi
case_library=$(realpath "${OCERZ_HEADLESS_WMGL_LIBRARY:?}")
lsof -nP -p "$pid" | rg -F -- "$case_library" > "$out/renderer-map.txt"
test -s "$out/renderer-map.txt"
python3 - "$pid" "${OCERZ_PREFETCH_MODE:?}" "${OCERZ_PREFETCH_LOG:?}" <<'VERIFY_PREFETCH' > "$out/scene-prefetch-mode.txt"
import re, subprocess, sys
pid,mode,log=sys.argv[1:]
row=subprocess.run(["ps","eww","-p",pid],text=True,capture_output=True,check=True).stdout
assert re.findall(r"\bOCERZ_M32_SCENE_PREFETCH=([^\s]+)",row)==[mode]
assert re.findall(r"\bOCERZ_M32_SCENE_PREFETCH_LOG=([^\s]+)",row)==(["1"] if log=="1" else [])
assert set(re.findall(r"\bOCERZ_TCACHE=([^\s]+)",row))=={"off"}
print(mode,log)
VERIFY_PREFETCH

python3 - "$pid" "${OCERZ_SCENE_HANDOFF_MODE:?}" "${OCERZ_SCENE_HANDOFF_AUDIT:?}" <<'VERIFY_HANDOFF' > "$out/resolve-handoff-mode.txt"
import re, subprocess, sys
pid,mode,audit=sys.argv[1:]
row=subprocess.run(["ps","eww","-p",pid],text=True,capture_output=True,check=True).stdout
assert re.findall(r"\bWINEMETALGL_SCENE_RESOLVE_HANDOFF=([^\s]+)",row)==[mode]
assert bool(re.findall(r"\bOCERZ_WMGL_NATIVE_SCENE_COPY_LOG=([^\s]+)",row))==(audit=="1")
print(mode,audit)
VERIFY_HANDOFF

python3 - "$pid" "${OCERZ_HEADLESS_DRAW_SETTING:?}" "${OCERZ_HEADLESS_FLAG_DEPTH:?}" "${OCERZ_HEADLESS_FIXED_UNIFORM_DIRECT:?}" "${OCERZ_HEADLESS_FORWARD_SUPERBLOCK:?}" "${OCERZ_HEADLESS_INTERACTIVE_QOS:?}" "${OCERZ_HEADLESS_CORE_SAMPLE:?}" "${OCERZ_HEADLESS_MOV_BASE_UXTW:-0}" "${OCERZ_HEADLESS_FPB_V2:?}" "${OCERZ_HEADLESS_EBP_HOIST:?}" "${OCERZ_HEADLESS_PURE_STATE_NO_POOL:?}" "${OCERZ_HEADLESS_POOL_COUNTS:?}" "${OCERZ_HEADLESS_ARB_ENV_VERSIONS:?}" "${OCERZ_HEADLESS_ENV_COUNTS:?}" "${OCERZ_HEADLESS_M32_BRANCH_PROFILE:?}" "${OCERZ_HEADLESS_M32_BRANCH_LOG:-0}" "${OCERZ_ARB_BRANCHLESS:?}" "${OCERZ_ARB_BRANCHLESS_LOG:-0}" "${OCERZ_ARB_PADDING:?}" "${OCERZ_ARB_PADDING_LOG:-0}" "${OCERZ_ARB_PACKED:?}" "${OCERZ_ARB_PACKED_LOG:-0}" "${OCERZ_IDLE_FIRST_DRAWS:?}" "${OCERZ_PREFIX_MODE:?}" "${OCERZ_PREFIX_LOG:-0}" <<'VERIFY' > "$out/completed-prefix.txt"
import re,subprocess,sys
row=subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
assert set(re.findall(r"\bOCERZ_WMGL_COMMIT_TRIANGLES=([0-9]+)\b",row))=={"0"}
assert set(re.findall(r"\bWINEMETALGL_COMMIT_DRAWS=([0-9]+)\b",row))=={sys.argv[2]}
assert set(re.findall(r"\bWINEMETALGL_ARB_UNIFORM_SEGMENTS=([^\s]+)",row))=={"1"}
blocked=set(re.findall(r"\bOCERZ_NO_XLIVE=([^\s]+)",row))
depth=set(re.findall(r"\bOCERZ_XLIVE_DEPTH=([^\s]+)",row))
assert blocked==set() and depth=={sys.argv[3]}
assert set(re.findall(r"\bWINEMETALGL_FIXED_UNIFORM_DIRECT=([01])\b",row))=={sys.argv[4]}
superblocks=set(re.findall(r"\bOCERZ_M32_FORWARD_SUPERBLOCK=([^\s]+)",row))
expected={"1"} if sys.argv[5]=="1" else set()
assert superblocks==expected
assert set(re.findall(r"\bWINEMETALGL_FIXED_UNIFORM_INVALIDATION=([^\s]+)",row))=={"1"}
for key, expected in (("OCERZ_M32_HEADLESS_INTERACTIVE_QOS",sys.argv[6]),("OCERZ_M32_HEADLESS_CORE_SAMPLE",sys.argv[7])):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row))=={expected}
uxtw=set(re.findall(r"\bOCERZ_M32_MOV_BASE_UXTW=([^\s]+)",row))
assert uxtw==({"1"} if sys.argv[8]=="1" else set())
print("i386 forward superblocks verified",sys.argv[5])
fpb=set(re.findall(r"\bOCERZ_M32_FPB_V2=([^\s]+)",row))
assert fpb==({"1"} if sys.argv[9]=="1" else set())
print("i386 MOV base UXTW verified",sys.argv[8])
ebp=set(re.findall(r"\bOCERZ_M32_EBP_HOIST=([^\s]+)",row))
assert ebp==({"1"} if sys.argv[10]=="1" else set())
print("i386 FP batching v2 verified",sys.argv[9])
for key, expected in (("WINEMETALGL_PURE_STATE_NO_POOL",sys.argv[11]),("WINEMETALGL_PURE_STATE_POOL_COUNTS",sys.argv[12])):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row))=={expected}
print("i386 EBP hoist verified",sys.argv[10])
for key, expected in (("WINEMETALGL_ARB_ENV_VERSIONS",sys.argv[13]),("WINEMETALGL_ARB_ENV_VERSION_COUNTS",sys.argv[14])):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row))=={expected}
print("Pure state pool omission verified",sys.argv[11])
print("ARB environment versions verified",sys.argv[13])
for key, expected in (("OCERZ_M32_BRANCH_PROFILE",sys.argv[15]),("OCERZ_FLIPLOG",sys.argv[16])):
    available=set(re.findall(r"\b"+key+r"=([^\s]+)",row))
    assert available == ({"1"} if expected=="1" else set())
print("i386 profile-guided branches verified",sys.argv[15])
print("i386 branch log verified",sys.argv[16])
for key, expected in (("WINEMETALGL_ARB_BRANCHLESS_SEGMENTS",sys.argv[17]),("WINEMETALGL_ARB_BRANCHLESS_SEGMENTS_LOG",sys.argv[18])):
    assert set(re.findall(r"\b"+key+r"=([^\s]+)",row)) == {expected}
print("ARB branchless segments verified",sys.argv[17])
print("ARB branchless compile log verified",sys.argv[18])
for key, expected in (("WINEMETALGL_ARB_UNIFORM_PADDING",sys.argv[19]),("WINEMETALGL_ARB_UNIFORM_PADDING_LOG",sys.argv[20])):
    assert set(re.findall(r"\b"+key+r"=([^\s]+)",row)) == {expected}
print("ARB uniform padding verified",sys.argv[19])
print("ARB padding log verified",sys.argv[20])
for key, expected in (("WINEMETALGL_ARB_CONTIGUOUS_SEGMENTS",sys.argv[21]),("WINEMETALGL_ARB_CONTIGUOUS_SEGMENTS_LOG",sys.argv[22])):
    assert set(re.findall(r"\b"+key+r"=([^\s]+)",row)) == {expected}
print("ARB packed segments verified",sys.argv[21])
print("ARB packed compile log verified",sys.argv[22])
assert set(re.findall(r"\bWINEMETALGL_IDLE_FIRST_DRAWS=([^\s]+)",row)) == {sys.argv[23]}
print("Idle first draw threshold verified",sys.argv[23])
for key, expected in (("WINEMETALGL_COMPLETED_SERIAL_FAST_PATH",sys.argv[24]),("WINEMETALGL_COMPLETED_SERIAL_LOG",sys.argv[25])):
    assert set(re.findall(r"\b"+key+r"=([^\s]+)",row)) == {expected}
print("Completed serial fast path verified",sys.argv[24])
print("Completed serial log verified",sys.argv[25])
VERIFY


python3 - "$pid" "${OCERZ_SHARED_BASE_MODE:?}" "${OCERZ_SHARED_BASE_LOG:-0}" "${OCERZ_BASE_HANDOFF_MODE:?}" "${OCERZ_BASE_HANDOFF_LOG:-0}" "${OCERZ_BASE_HANDOFF_VERIFY:-0}" <<'VERIFY' > "$out/shared-base.txt"
import re, subprocess, sys
row = subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
keys = ("OCERZ_M32_GENERAL_BASE_HOIST", "OCERZ_M32_GENERAL_BASE_HOIST_LOG", "OCERZ_M32_BASE_HANDOFF", "OCERZ_M32_BASE_HANDOFF_LOG", "OCERZ_M32_BASE_HANDOFF_VERIFY")
for key, expected in zip(keys, sys.argv[2:]):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row)) == ({"1"} if expected == "1" else set())
    print(key,expected)
VERIFY

python3 - "$pid" "${OCERZ_POOL_MODE:?}" "${OCERZ_POOL_LOG:-0}" <<'VERIFY' > "$out/pool-mode.txt"
import re, subprocess, sys
row = subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
for key, expected in (("OCERZ_M32_HEADLESS_FRAME_BATCH",sys.argv[2]),("OCERZ_M32_HEADLESS_FRAME_BATCH_LOG",sys.argv[3])):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row)) == {expected}
print(sys.argv[2],sys.argv[3])
VERIFY

python3 - "$pid" "${OCERZ_CLIENT_INDEX_MODE:?}" "${OCERZ_CLIENT_INDEX_LOG:-0}" <<'VERIFY' > "$out/client-index.txt"
import re, subprocess, sys
row = subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
for key, expected in (("WINEMETALGL_DIRECT_CLIENT_INDICES",sys.argv[2]),("WINEMETALGL_DIRECT_CLIENT_INDICES_LOG",sys.argv[3])):
    assert set(re.findall(r"\b"+key+r"=([01])\b",row)) == {expected}
print(sys.argv[2],sys.argv[3])
VERIFY

python3 - "$pid" "${OCERZ_SHARE_LOCK_MODE:?}" "${OCERZ_SHARE_LOCK_LOG:-0}" <<'VERIFY' > "$out/share-lock.txt"
import re, subprocess, sys
row = subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
for key, expected in (("WINEMETALGL_FAST_SHARE_LOCK",sys.argv[2]),("WINEMETALGL_FAST_SHARE_LOCK_LOG",sys.argv[3])):
    assert set(re.findall(r"\b"+key+r"=([0-9]+)\b",row)) == {expected}
print(sys.argv[2],sys.argv[3])
VERIFY

python3 - "$pid" "${OCERZ_MAP_SHADOW_REUSE:-0}" "${OCERZ_MAP_SHADOW_LOG:-0}" <<'VERIFY' > "$out/map-shadow-mode.txt"
import re
import subprocess
import sys
text = subprocess.run(["ps", "eww", "-p", sys.argv[1]], check=True, capture_output=True, text=True).stdout
for name, expected in zip(("OCERZ_M32_REUSE_GL_SHADOW_STORAGE", "OCERZ_M32_GL_MAP_STATS"), sys.argv[2:]):
    found = re.findall(r"\b" + name + r"=([^\s]+)", text)
    assert found == (["1"] if expected == "1" else []), name
print(*sys.argv[2:])
VERIFY

python3 - "$pid" "${OCERZ_HEADLESS_DRAW_SETTING:?}" "${OCERZ_PASS_SUBMISSION_TRACE:?}" <<'VERIFY' > "$out/pass-mode.txt"
import re, subprocess, sys
row = subprocess.run(["ps", "eww", "-p", sys.argv[1]], check=True, capture_output=True, text=True).stdout
setting, trace = sys.argv[2:]
assert re.findall(r"\bWINEMETALGL_COMMIT_DRAWS=([^\s]+)", row) == [setting]
assert bool(re.findall(r"\bOCERZ_WMGL_SUBMISSION_LOG=([^\s]+)", row)) == (trace == "1")
assert not re.findall(r"\bOCERZ_WMGL_ENCODER_WORK_LOG=([^\s]+)", row)
print(setting, trace)
VERIFY

python3 - "$pid" "${OCERZ_RUNTIME_PGO_KIND:?}" <<'VERIFY' > "$out/pgo-mode.txt"
import re, subprocess, sys
pid, mode = sys.argv[1:]
row = subprocess.run(["ps", "eww", "-p", pid],check=True,capture_output=True,text=True).stdout
enabled = bool(re.findall(r"\bLLVM_PROFILE_FILE=([^\s]+)",row))
assert enabled == (mode == "training")
print(mode, int(enabled))
VERIFY

python3 - "$pid" "${OCERZ_SHADOW_BUCKET_MODE:?}" "${OCERZ_SHADOW_BUCKET_LOG:?}" <<'VERIFY' > "$out/shadow-bucket-mode.txt"
import re,subprocess,sys
row = subprocess.run(["ps","eww","-p",sys.argv[1]],text=True,capture_output=True,check=True).stdout
for name, value in zip(("OCERZ_M32_GL_SHADOW_EMPTY","OCERZ_M32_GL_SHADOW_EMPTY_LOG"),sys.argv[2:]):
    assert re.findall(r"\b"+name+r"=([^\s]+)",row) == (["1"] if value=="1" else [])
print(*sys.argv[2:])
VERIFY

python3 - "$pid" "${OCERZ_QUEUED_RENDER_CHOICE:?}" "${OCERZ_QUEUED_RENDER_TRACE:?}" <<'VERIFY' > "$out/render-end-mode.txt"
import re, subprocess, sys
row = subprocess.run(["ps", "eww", "-p", sys.argv[1]], text=True, capture_output=True, check=True).stdout
variant, trace = sys.argv[2:]
assert re.findall(r"\bWINEMETALGL_QUEUED_RENDER=([^\s]+)",row) == (["0"] if variant=="control" else ["1"])
assert re.findall(r"\bWINEMETALGL_QUEUED_RENDER_REUSE=([^\s]+)",row) == ([] if variant=="control" else ["1"])
assert re.findall(r"\bWINEMETALGL_DEFER_RENDER_END=([^\s]+)",row) == (["1"] if variant=="deferred" else [])
assert bool(re.findall(r"\bOCERZ_WMGL_RENDER_FINALIZE_LOG=([^\s]+)",row)) == (trace=="1")
assert bool(re.findall(r"\bOCERZ_WMGL_DEFER_RENDER_END_LOG=([^\s]+)",row)) == (trace=="1" and variant=="deferred")
print(variant,trace)
VERIFY
[[ $dry == 1 ]] || python3 - "$shared/Client" "$out" "$repo/benchmarks/verify-raid-native-5k.py" <<'VERIFY'
import json,sys
from pathlib import Path
from runpy import run_path
root,case,verifier=map(Path,sys.argv[1:])
witnesses=list((root/"WTF").rglob("WrathNative5KWitness.lua"))
if len(witnesses)!=1 or witnesses[0].stat().st_mtime < case.stat().st_birthtime:
    raise SystemExit("Missing a fresh in-client graphics witness")
target=case/"graphics-settings.lua"
target.write_bytes(witnesses[0].read_bytes())
api=run_path(str(verifier))
settings=api["check_graphics"](api["read_saved_variables"](target))
(case/"graphics-status.json").write_text(json.dumps(settings,indent=2)+"\n")
if settings["issues"]:
    raise SystemExit("Graphics witness differs from requested supported maxima: "+str(settings["issues"]))
print("In-client graphics and supported quality maxima verified")
VERIFY
python3 - "$pid" "${COLOR_ONLY_MSAA_MODE:?}" "${COLOR_ONLY_MSAA_LOG:?}" <<'DEPTH' > "$out/color-only-msaa-mode.txt"
import re, subprocess, sys
pid, mode, log = sys.argv[1:]
row = subprocess.run(["ps", "eww", "-p", pid], check=True, capture_output=True, text=True).stdout
for name, value in (("WINEMETALGL_COLOR_ONLY_MSAA", mode), ("WINEMETALGL_COLOR_ONLY_MSAA_LOG", log)):
    assert re.findall(r"\b" + name + r"=([^\s]+)", row) == [value], name
print(mode, log)
DEPTH
python3 - "$pid" "${DEFER_SWAP_MODE:?}" "${DEFER_SWAP_LOG:?}" <<'SHORT_BASE' > "$out/deferred-swap-mode.txt"
import re, subprocess, sys
pid, mode, log = sys.argv[1:]
text = subprocess.run(["ps", "eww", "-p", pid], check=True, text=True, capture_output=True).stdout
for name, expected in (("WINEMETALGL_DEFER_SWAP_RESOLVE", mode), ("WINEMETALGL_DEFER_SWAP_RESOLVE_LOG", log)):
    if re.findall(r"\b" + name + r"=([^\s]+)", text) != [expected]:
        raise ValueError("Unexpected swap resolve process environment for " + name)
print(mode, log)
SHORT_BASE
python3 "$0:A:h/verify-anisotropy-env.py" "$pid" "${OCERZ_ANISOTROPY_CAP:?}" "${OCERZ_SCENE_HANDOFF_MODE:?}" > "$out/anisotropy-mode.txt"
if [[ $dry == 1 ]]; then
    printf 'Dry run: launch environment witnessed for anisotropy %s\n' "$OCERZ_ANISOTROPY_CAP"
    exit 0
fi
sleep 12
start=''
for attempt in {1..70}; do
    start=$(tail -80 "$out/gpu.ns" | awk -v want="$pid" 'NF==6 && $1==want && $5>=600 && $6==21990232558400 { s=$3; } END { print s; }')
    [[ -z "$start" ]] || break
    sleep .2
done
[[ -n "$start" ]]
touch "$out/trace-ready"
printf 'World readback and fixture anchor ready
'
duration=${OCERZ_HEADLESS_CAPTURE_SECONDS:-10}
[[ "$duration" == <-> ]] && (( duration > 0 ))
cutoff=$((SECONDS + duration + 2))
if [[ ${OCERZ_POOL_MEMORY:-0} == 1 ]]; then
    python3 "$shared/sample-memory.py" "$pid" "$duration" > "$out/memory.tsv"
fi
while (( SECONDS < cutoff )); do sleep 2; done
python3 "$repo/benchmarks/trace-frames.py" "$out/gpu.ns" "$pid" 5120 2880 --wmgl-log --start-sequence "$start" --seconds "$duration" > "$out/window.json"
cat "$out/window.json"
ps -p "$pid" -o rss= > "$out/post-window-rss-kib.txt"
wait "$watch"
watch=''
tail -1 "$out/monitor.log"
