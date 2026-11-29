#!/bin/zsh
set -eu
umask 077
trial='/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV'
app="/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU/Client/Wrath Native 5K Prefetch.app"
game="/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU/Client"
runtime="$HOME/Library/Application Support/Wrath Trial/Runtime/runtime"
logs=$1
# Dry runs launch stub-client.py with the same --env list instead of the client and never read credentials.
dry=${OCERZ_AB_DRY_RUN:-0}
[[ $dry == 0 || $dry == 1 ]]
credentials="$HOME/Library/Application Support/Wrath Trial/Test login.txt"
typeset -a fields_only
fields_only=()
if [[ -r "$logs/synthetic-login" ]]; then
    credentials="$logs/synthetic-login"
    fields_only=(--env OCERZ_HEADLESS_FIELDS_ONLY=1)
fi
if [[ $dry == 1 ]]; then
    credentials=/dev/null
else
test -r "$credentials"
LC_ALL=C awk 'tolower($1)=="set" && tolower($2) ~ /^(realmlist|patchlist)$/ {
    value=$3; gsub(/["\r]/,"",value); if(value!="127.0.0.1") bad=1; seen[tolower($2)]=1
} END { exit !(seen["realmlist"] && seen["patchlist"] && !bad) }' "$game/Data/ruRU/realmlist.wtf"
fi

sidecar=${OCERZ_HEADLESS_WMGL_LIBRARY:-'/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/wmgl-uniform-tail.UNDGSY/reused/libwinemetalgl.dylib'}
[[ "$sidecar" == /* && -f "$sidecar" ]]
[[ $dry == 1 ]] || codesign --verify "$app"
# The renderer reads WINEMETALGL_MAX_ANISOTROPY only when it is set; the control arm leaves it unset.
typeset -a anisotropy_options
anisotropy_options=()
case ${OCERZ_ANISOTROPY_CAP:?} in
    unset) ;;
    [1-9]|1[0-6]) anisotropy_options+=(--env "WINEMETALGL_MAX_ANISOTROPY=$OCERZ_ANISOTROPY_CAP") ;;
    *) exit 2 ;;
esac
typeset -a superblock_args
superblock_args=()
case ${OCERZ_HEADLESS_FORWARD_SUPERBLOCK:?} in
    0) ;;
    1) superblock_args+=(--env OCERZ_M32_FORWARD_SUPERBLOCK=1) ;;
    *) exit 1 ;;
esac
if [[ ${OCERZ_HEADLESS_FORWARD_SUPERBLOCK_LOG:-0} == 1 ]]; then
    superblock_args+=(--env OCERZ_M32_FORWARD_SUPERBLOCK_LOG=1)
fi
case ${OCERZ_HEADLESS_MOV_BASE_UXTW:-0} in
    0) ;;
    1) superblock_args+=(--env OCERZ_M32_MOV_BASE_UXTW=1) ;;
    *) exit 1 ;;
esac
case ${OCERZ_HEADLESS_FPB_V2:?} in
    0) ;;
    1) superblock_args+=(--env OCERZ_M32_FPB_V2=1) ;;
    *) exit 1 ;;
esac
if [[ ${OCERZ_HEADLESS_FPB_WITNESS:-0} == 1 ]]; then
    superblock_args+=(--env OCERZ_FPB_DBGPRINT=1)
fi
case ${OCERZ_HEADLESS_EBP_HOIST:?} in
    0) ;;
    1) superblock_args+=(--env OCERZ_M32_EBP_HOIST=1) ;;
    *) exit 1 ;;
esac
if [[ ${OCERZ_HEADLESS_EBP_WITNESS:-0} == 1 ]]; then
    superblock_args+=(--env OCERZ_M32_EBP_HOIST_LOG=1 --env OCERZ_LOW_HOIST_LOG=1)
fi
case ${OCERZ_HEADLESS_M32_BRANCH_PROFILE:?} in
    0) ;;
    1) superblock_args+=(--env OCERZ_M32_BRANCH_PROFILE=1) ;;
    *) exit 1 ;;
esac
if [[ ${OCERZ_HEADLESS_M32_BRANCH_LOG:-0} == 1 ]]; then
    superblock_args+=(--env OCERZ_FLIPLOG=1)
fi
shared_base_args=()
case ${OCERZ_SHARED_BASE_MODE:?} in
    0) ;;
    1) shared_base_args+=(--env OCERZ_M32_GENERAL_BASE_HOIST=1) ;;
    *) exit 2 ;;
esac
case ${OCERZ_SHARED_BASE_LOG:-0} in
    0) ;;
    1) shared_base_args+=(--env OCERZ_M32_GENERAL_BASE_HOIST_LOG=1) ;;
    *) exit 2 ;;
esac
for setting in "HANDOFF:${OCERZ_BASE_HANDOFF_MODE:?}" "HANDOFF_LOG:${OCERZ_BASE_HANDOFF_LOG:-0}" "HANDOFF_VERIFY:${OCERZ_BASE_HANDOFF_VERIFY:-0}"; do
    case ${setting##*:} in
        0) ;;
        1) shared_base_args+=(--env "OCERZ_M32_BASE_${setting%%:*}=1") ;;
        *) exit 2 ;;
    esac
done
shadow_options=()
if [[ ${OCERZ_MAP_SHADOW_REUSE:-0} == 1 ]]; then
    shadow_options+=(--env OCERZ_M32_REUSE_GL_SHADOW_STORAGE=1)
fi
if [[ ${OCERZ_MAP_SHADOW_LOG:-0} == 1 ]]; then
    shadow_options+=(--env OCERZ_M32_GL_MAP_STATS=1)
fi
shadow_bucket_options=()
if [[ ${OCERZ_SHADOW_BUCKET_MODE:?} == 1 ]]; then
    shadow_bucket_options+=(--env OCERZ_M32_GL_SHADOW_EMPTY=1)
fi
if [[ ${OCERZ_SHADOW_BUCKET_LOG:?} == 1 ]]; then
    shadow_bucket_options+=(--env OCERZ_M32_GL_SHADOW_EMPTY_LOG=1)
fi
case "${OCERZ_QUEUED_RENDER_CHOICE:?}" in
    control) pgo_options=(--env WINEMETALGL_QUEUED_RENDER=0) ;;
    reuse) pgo_options=(--env WINEMETALGL_QUEUED_RENDER=1 --env WINEMETALGL_QUEUED_RENDER_REUSE=1) ;;
    deferred) pgo_options=(--env WINEMETALGL_QUEUED_RENDER=1 --env WINEMETALGL_QUEUED_RENDER_REUSE=1
                          --env WINEMETALGL_DEFER_RENDER_END=1) ;;
    *) exit 2 ;;
esac
if [[ ${OCERZ_QUEUED_RENDER_TRACE:?} == 1 ]]; then
    pgo_options+=(--env "OCERZ_WMGL_RENDER_FINALIZE_LOG=$logs/render-finalize.tsv" --env "OCERZ_WMGL_HEADLESS_SWAP_LOG=$logs/cpu-swaps.ns")
    if [[ ${OCERZ_QUEUED_RENDER_CHOICE:?} == deferred ]]; then
        pgo_options+=(--env "OCERZ_WMGL_DEFER_RENDER_END_LOG=$logs/render-worker.tsv")
    fi
fi
if [[ ${OCERZ_RUNTIME_PGO_KIND:?} == training ]]; then
    pgo_options+=(--env "LLVM_PROFILE_FILE=$logs/wmgl-%p%c.profraw")
fi
pgo_options+=(--env OCERZ_HEADLESS_NATIVE_SIZE=5120x2880 --env OCERZ_HEADLESS_LOAD_TEST_ADDON=1 --env OCERZ_HEADLESS_MAX_MSAA=1 --env "HOME=/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU/TrialHome" --env "CFFIXED_USER_HOME=/private/var/folders/5q/vc1kqfq132l48w03831tcfz00000gp/T/wrath-sweep.RYdvkV/hidden-raid-launch.noeTiV/realm-auth/raid-native-5k.kCKPrU/TrialHome")
submission_options=(--env "WINEMETALGL_SCENE_RESOLVE_HANDOFF=${OCERZ_SCENE_HANDOFF_MODE:?}")
submission_options+=(--env "OCERZ_M32_SCENE_PREFETCH=${OCERZ_PREFETCH_MODE:?}" --env OCERZ_M32_BOUNDS_INLINE=0)
if [[ ${OCERZ_PREFETCH_LOG:?} == 1 ]]; then
    submission_options+=(--env OCERZ_M32_SCENE_PREFETCH_LOG=1)
fi

if [[ ${OCERZ_SCENE_HANDOFF_AUDIT:?} == 1 ]]; then
    submission_options+=(--env "OCERZ_WMGL_NATIVE_SCENE_COPY_LOG=$logs/scene-copy.tsv")
fi
if [[ ${OCERZ_PASS_SUBMISSION_TRACE:?} == 1 ]]; then
    submission_options+=(--env "OCERZ_WMGL_SUBMISSION_LOG=$logs/submissions.ns")
fi
typeset -a open_args
open_args=(-g -j -n "${superblock_args[@]}" --stdin "$credentials" --stdout "$logs/stdout.log" --stderr "$logs/client.log" "${fields_only[@]}" \
    --env "OCERZ_PROBE_WORKDIR=$game" --env "OCERZ_APIDB=$runtime/apis" --env "OCERZ_APIDB32=$runtime/apis32" \
    --env "OCERZ_GUEST32_ROOT=$runtime/guest32" --env OCERZ_M32_HEADLESS_TRIAL=1 --env OCERZ_M32_X86_CPU_FEATURES=1 --env OCERZ_HEADLESS_REALM_LOGIN=1 --env OCERZ_M32_LEGACY_KEY_LAYOUT=1 \
    --env OCERZ_M32_GL_BYTE_LEAF=0 --env OCERZ_DIAG_QUICKTIME_VERSION=1 --env OCERZ_DIAG_ALERT=1 \
    --env OCERZ_NO_M32_FAULT_HANDLERS=1 --env OCERZ_DIAG_KEEP_HOST_EXCEPTIONS=1 --env OCERZ_ABORT_REPORT=1 \
    --env "OCERZ_XLIVE_DEPTH=${OCERZ_HEADLESS_FLAG_DEPTH:?}" --env OCERZ_TCACHE=off --env OCERZ_NO_CACHE_HOLDER=1 --env OCERZ_M32_UNPACK_ALIAS=0 \
    --env "OCERZ_M32_HEADLESS_FRAME_BATCH=${OCERZ_POOL_MODE:?}" --env "OCERZ_M32_HEADLESS_FRAME_BATCH_LOG=${OCERZ_POOL_LOG:-0}" \
    --env "WINEMETALGL_DIRECT_CLIENT_INDICES=${OCERZ_CLIENT_INDEX_MODE:?}" \
    --env "WINEMETALGL_DIRECT_CLIENT_INDICES_LOG=${OCERZ_CLIENT_INDEX_LOG:-0}" \
    --env "WINEMETALGL_FAST_SHARE_LOCK=${OCERZ_SHARE_LOCK_MODE:?}" \
    --env "WINEMETALGL_FAST_SHARE_LOCK_LOG=${OCERZ_SHARE_LOCK_LOG:-0}" \
    "${shared_base_args[@]}" \
    --env "OCERZ_M32_FRAME_TIMES=$logs/agl.ns" --env "OCERZ_WMGL_LIBRARY=$sidecar" \
    --env "OCERZ_HEADLESS_CHARACTER_REQUEST=$logs/read-character" --env "OCERZ_HEADLESS_CHARACTER_READBACK=$logs/character.ppm" --env "OCERZ_HEADLESS_ENTER_REQUEST=$logs/enter-world" \
    --env "OCERZ_HEADLESS_WORLD_READBACK=$logs/world.ppm" --env "OCERZ_WMGL_READBACK=$logs/frame.ppm" --env "OCERZ_WMGL_GPU_LOG=$logs/gpu.ns" "${submission_options[@]}" "${anisotropy_options[@]}" "${pgo_options[@]}" "${shadow_bucket_options[@]}" \
    "${shadow_options[@]}" --env OCERZ_WMGL_GUEST_STORAGE=1 --env OCERZ_WMGL_GUEST_UNPACK_STORAGE=1 --env OCERZ_WMGL_APPLE_SUBDATA=1 \
    --env OCERZ_WMGL_ARRAY_BINDING=1 --env WINEMETALGL_STATS=0 --env "WINEMETALGL_DEFER_SWAP_RESOLVE=${DEFER_SWAP_MODE:?}" --env "WINEMETALGL_DEFER_SWAP_RESOLVE_LOG=${DEFER_SWAP_LOG:?}" --env "WINEMETALGL_COLOR_ONLY_MSAA=${COLOR_ONLY_MSAA_MODE:?}" --env "WINEMETALGL_COLOR_ONLY_MSAA_LOG=${COLOR_ONLY_MSAA_LOG:?}" --env WINEMETALGL_SETTINGS=0 \
    --env "WINEMETALGL_ARB_BRANCHLESS_SEGMENTS=${OCERZ_ARB_BRANCHLESS:?}" --env "WINEMETALGL_ARB_BRANCHLESS_SEGMENTS_LOG=${OCERZ_ARB_BRANCHLESS_LOG:-0}" --env "WINEMETALGL_ARB_UNIFORM_PADDING=${OCERZ_ARB_PADDING:?}" --env "WINEMETALGL_ARB_UNIFORM_PADDING_LOG=${OCERZ_ARB_PADDING_LOG:-0}" --env "WINEMETALGL_ARB_CONTIGUOUS_SEGMENTS=${OCERZ_ARB_PACKED:?}" --env "WINEMETALGL_ARB_CONTIGUOUS_SEGMENTS_LOG=${OCERZ_ARB_PACKED_LOG:-0}" --env "WINEMETALGL_ARB_UNIFORM_SEGMENTS=${OCERZ_HEADLESS_UNIFORM_SEGMENTS:-0}" --env WINEMETALGL_PIPELINE_CACHE=0 \
    --env WINEMETALGL_SHADER_CACHE=0 --env WINEMETALGL_CRASH_HANDLER=0 --env "WINEMETALGL_IDLE_FIRST_DRAWS=${OCERZ_IDLE_FIRST_DRAWS:?}" --env "WINEMETALGL_COMPLETED_SERIAL_FAST_PATH=${OCERZ_PREFIX_MODE:?}" --env "WINEMETALGL_COMPLETED_SERIAL_LOG=${OCERZ_PREFIX_LOG:-0}" --env "WINEMETALGL_COMMIT_DRAWS=${OCERZ_HEADLESS_DRAW_SETTING:?}" \
    --env "WINEMETALGL_FIXED_UNIFORM_DIRECT=${OCERZ_HEADLESS_FIXED_UNIFORM_DIRECT:?}" --env WINEMETALGL_FIXED_UNIFORM_INVALIDATION=1 --env "OCERZ_M32_HEADLESS_INTERACTIVE_QOS=${OCERZ_HEADLESS_INTERACTIVE_QOS:?}" --env "OCERZ_M32_HEADLESS_CORE_SAMPLE=${OCERZ_HEADLESS_CORE_SAMPLE:?}" --env "WINEMETALGL_PURE_STATE_NO_POOL=${OCERZ_HEADLESS_PURE_STATE_NO_POOL:?}" --env "WINEMETALGL_PURE_STATE_POOL_COUNTS=${OCERZ_HEADLESS_POOL_COUNTS:?}" --env "WINEMETALGL_ARB_ENV_VERSIONS=${OCERZ_HEADLESS_ARB_ENV_VERSIONS:?}" --env "WINEMETALGL_ARB_ENV_VERSION_COUNTS=${OCERZ_HEADLESS_ENV_COUNTS:?}" --env OCERZ_WMGL_COMMIT_TRIANGLES=0 "$app" --args -native "$game/World of Warcraft.app" -nosound)
if [[ $dry == 1 ]]; then
    exec python3 "$0:h/stub-client.py" launch "$logs" "$sidecar" "${open_args[@]}"
fi
/usr/bin/env -u OCERZ_M32_HEADLESS_FRAME_BATCH -u OCERZ_M32_HEADLESS_FRAME_BATCH_LOG -u OCERZ_M32_BASE_HANDOFF -u OCERZ_M32_BASE_HANDOFF_LOG -u OCERZ_M32_BASE_HANDOFF_VERIFY -u OCERZ_M32_GENERAL_BASE_HOIST -u OCERZ_M32_GENERAL_BASE_HOIST_LOG -u OCERZ_M32_BRANCH_PROFILE -u OCERZ_FLIPLOG -u OCERZ_FLIP_JCC -u OCERZ_NO_FLIP -u OCERZ_FLIP_NORETIRE -u OCERZ_M32_EBP_HOIST -u OCERZ_M32_EBP_HOIST_LOG -u OCERZ_LOW_HOIST_LOG -u OCERZ_NO_XLIVE -u OCERZ_M32_FORWARD_SUPERBLOCK -u OCERZ_M32_FORWARD_SUPERBLOCK_LOG -u OCERZ_M32_MOV_BASE_UXTW -u OCERZ_M32_MOV_BASE_UXTW_LOG -u OCERZ_M32_FPB_V2 -u OCERZ_FPB_V1 -u OCERZ_FPB_DBGPRINT -u OCERZ_FPB_FORCEREPLAY -u OCERZ_NO_FPBATCH -u WINEMETALGL_MAX_ANISOTROPY \
    /usr/bin/open "${open_args[@]}"
