"""Verify the early scene submission and compare paired native 5K timing windows."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
PHASE = run_path(str(HERE / "summarize-raid-native-5k-phase-overlap.py"))
POST = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
BINS = run_path(str(HERE / "summarize-raid-native-5k-guarded-descriptor-ab.py"))["completion_bins"]
VERIFY = PHASE["VERIFY"]
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")
GPU_TEST = "arb_native_5k_scene_commit_preserves_color_depth_stencil"
DRAW_LOG = re.compile(r"^ocerz: early scene commit draws=(\d+)$", re.M)


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tests(scratch):
    results = {}
    for mode in (0, 1):
        i386 = (scratch / f"i386-{mode}.log").read_text()
        gpu = (scratch / f"gpu-tests-{mode}.log").read_text()
        aarchx_checks = re.search(r"^test_m32: (\d+) checks, 0 failed$", i386, re.M)
        gpu_checks = re.search(r"^(\d+) tests, 0 failed checks$", gpu, re.M)
        color = re.search(r"^Scene split 5K RGBA FNV-1a ([0-9a-f]{16})$", gpu, re.M)
        if not (aarchx_checks and gpu_checks and color and f"PASS {GPU_TEST}" in gpu):
            raise ValueError(f"The i386, GPU or native 5K attachment test failed in mode {mode}")
        results[mode] = {"i386_checks_passed": int(aarchx_checks[1]), "gpu_tests_passed": int(gpu_checks[1]),
                         "native_5k_complete_rgba_fnv1a": color[1]}
    if results[0] != results[1]:
        raise ValueError("The early command buffer changed color, depth or stencil in the fixed 5K test")
    return results


def read_run(case, baseline, artifacts, mode, diagnostic):
    report = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                    measurement_seconds=25 if diagnostic else 60, submission_logging=diagnostic)
    if (case / "scene-split-mode.txt").read_text().split() != [str(mode), str(int(diagnostic))]:
        raise ValueError(f"The process selected a different early-scene mode in {case.name}")
    events = list(map(int, DRAW_LOG.findall((case / "client.log").read_text())))
    if bool(events) != bool(mode and diagnostic) or any(draws < 64 for draws in events):
        raise ValueError(f"Unexpected early-submission activation or diagnostic mode in {case.name}")
    window = report["verified_gpu_window"]
    result = {"mode": mode, "window": window, "cast_rows": report["verified_cast_rows"],
              "world_readback_sha256": report["world_readback_sha256"]}
    if diagnostic:
        phases = PHASE["measure"](case, window)
        counts = phases["counts"]
        actual = counts["outputs_with_render_submit_before_last_dispatch_return"]
        joined = counts["joined_output_intervals"]
        if (mode and (actual < 0.9 * joined or len(events) < actual)) or (not mode and actual):
            raise ValueError(f"The admitted scene split did not change the actual submission in {case.name}")
        result["early_submit_draw_log"] = {"rows_in_launch": len(events),
                                           "median_draws_in_early_submit": median(events) if events else None}
        result["phases"] = phases
    else:
        result["completed_outputs_per_10s"] = BINS(case, window)
    return result


def summarize(root, legacy_pid, only_diagnostic):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    scratch = root / "scene-split-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    expected = {key: baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")}
    if (restored != expected
            or artifacts["runtime_unsigned_sha256"] != sha(scratch / "runtime-source/ocerz")
            or artifacts["renderer_sha256"] != sha(scratch / "renderer-build/libwinemetalgl.dylib")):
        raise ValueError("The restored reference or measured scene-split build differs")
    result = {
        "artifact_sha256": artifacts, "restored_reference_runtime": restored,
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_graphics": baseline["graphics"]["actual"], "correctness": tests(scratch),
        "paired_diagnostics": {mode: read_run(
            root / f"native-5k-scene-split-5k-diagnostic-{mode}", baseline, artifacts, mode, True
        ) for mode in (0, 1)},
    }
    if only_diagnostic:
        return result
    modes = (0, 1, 1, 0)
    cases = [root / f"native-5k-scene-split-5k-{i}-{mode}" for i, mode in enumerate(modes, 1)]
    runs = [read_run(case, baseline, artifacts, mode, False) for case, mode in zip(cases, modes)]
    result.update({
        "runs_in_capture_order": runs,
        "medians_by_mode": {
            mode: {metric: median(run["window"][metric] for run in runs if run["mode"] == mode) for metric in METRICS}
            for mode in (0, 1)
        },
        "absolute_control_repeat_spread": {
            metric: abs(runs[0]["window"][metric] - runs[3]["window"][metric]) for metric in METRICS
        },
        "paired_enabled_minus_disabled": [
            {metric: runs[b]["window"][metric] - runs[a]["window"][metric] for metric in METRICS}
            for a, b in ((0, 1), (3, 2))
        ],
    })
    if legacy_pid is not None:
        result["post_window_gpu_profiles"] = {
            run["mode"]: POST(case, run["window"], legacy_pid) for run, case in zip(runs[2:], cases[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--legacy-pid", type=int)
    parser.add_argument("--diagnostic-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.legacy_pid, args.diagnostic_only), indent=2))
