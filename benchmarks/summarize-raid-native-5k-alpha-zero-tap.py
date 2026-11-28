"""Verify the quad-uniform alpha tap trial and compare native 5K completion and GPU timings."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
STAGE = run_path(str(HERE / "summarize-raid-native-5k-bounds-stage.py"))
VERIFY = STAGE["PROFILE"]["VERIFY"]
BINS = run_path(str(HERE / "summarize-raid-native-5k-guarded-descriptor-ab.py"))["completion_bins"]
POST = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
METRICS = STAGE["METRICS"]
TEST = "arb_alpha_zero_tap_preserves_filtered_msaa_color"
LINKED = "winemetalgl: alpha-zero tap shader linked"
SAMPLE = re.compile(r"^winemetalgl: alpha-zero tap eligible=(\d+)$", re.M)
WORLD = "native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1"


def read_json(path):
    return json.loads(path.read_text())


def renderer_tests(scratch):
    per_mode = {}
    for mode in (0, 1):
        suite = (scratch / f"gpu-tests-{mode}.log").read_text()
        focused = (scratch / f"focused-{mode}.log").read_text()
        tests = re.search(r"^(\d+) tests, 0 failed checks$", suite, re.M)
        hashes = re.findall(r"^Alpha-zero tap RGBA pass ([01]) FNV-1a ([0-9a-f]{16})$", focused, re.M)
        if (not tests or f"PASS {TEST}" not in suite or f"PASS {TEST}" not in focused
                or [tag for tag, _ in hashes] != ["0", "1"] or (LINKED in focused) != bool(mode)
                or "shader fallback" in focused):
            raise ValueError("The renderer or quad-uniform shader focused validation failed")
        per_mode[mode] = {"gpu_tests_passed": int(tests[1]), "complete_rgba_hashes": dict(hashes)}
    if per_mode[0] != per_mode[1]:
        raise ValueError("The active shader changed the focused MSAA image")
    quad = (scratch / "quad-probe.log").read_text().strip()
    match = re.search(r"samples=4, pixels=(\d+), complete=(\d+), skipped=(\d+), inconsistent=0$", quad)
    if not match or not 0 < int(match[3]) < int(match[2]) == int(match[1]):
        raise ValueError("The Apple GPU did not validate its 2×2 lane mapping")
    return {**per_mode[0], "quad_probe_validated_pixels": int(match[1]), "quad_probe_skipped_pixels": int(match[3])}


def read_case(case, mode, baseline, artifacts, seconds):
    out = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=seconds)
    if (case / "alpha-tap-mode.txt").read_text().split() != [str(mode), "off"]:
        raise ValueError(f"The shader selection or cache policy differs in {case.name}")
    log = (case / "client.log").read_text()
    if (LINKED in log) != bool(mode) or bool(SAMPLE.search(log)) != (mode == 2) or "alpha-zero tap shader fallback" in log:
        raise ValueError(f"The selected shader was inactive or fell back in {case.name}")
    STAGE["gpu_ticks"](case, out["verified_gpu_window"])
    return out, log


def summarize(root, legacy_pid, diagnostic_only):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    reference = read_json(HERE / "results/raid-native-5k-bounds-inline-ab.json")["restored_reference_artifact_sha256"]
    diag = root / "native-5k-alpha-tap-diagnostic"
    artifacts = read_json(diag / "artifact-sha256.json")
    scratch = root / "alpha-zero-tap-5k"
    actual = hashlib.sha256((scratch / "build/libwinemetalgl.dylib").read_bytes()).hexdigest()
    if (actual != artifacts["renderer_sha256"]
            or any(artifacts[key] != reference[key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256"))):
        raise ValueError("The measured shader or original CPU runtime identity differs")
    fixture, log = read_case(diag, 2, baseline, artifacts, 25)
    active = max(map(int, SAMPLE.findall(log)), default=0)
    in_world = [int(value) for value in SAMPLE.findall(log.partition(WORLD)[2])]
    if active < 1024 or len(in_world) < 2 or in_world[-1] <= in_world[0]:
        raise ValueError("The eligible shader did not cover a warmed raid scene")

    result = {
        "artifact_sha256": artifacts,
        "renderer_test_results": renderer_tests(scratch),
        "diagnostic_fixture": fixture,
        "diagnostic_shader_links": log.count(LINKED),
        "diagnostic_eligible_request_counter": active,
        "eligible_requests_between_two_in_world_counter_rows": in_world[-1] - in_world[0],
    }
    if diagnostic_only:
        return result
    cases, runs = [], []
    for order, mode in enumerate((0, 1, 1, 0), 1):
        case = root / f"native-5k-alpha-tap-{order}-{mode}"
        run, _ = read_case(case, mode, baseline, artifacts, 60)
        window = run["verified_gpu_window"]
        cases.append(case)
        runs.append({"mode": mode, "gpu_window": window,
                     "verified_cast_rows": run["verified_cast_rows"], "world_readback_sha256": run["world_readback_sha256"],
                     "completed_outputs_per_10s": BINS(case, window)})
    result.update({
        "runs_in_capture_order": runs,
        "medians_by_mode": {mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode)
                                   for metric in METRICS} for mode in (0, 1)},
        "absolute_control_repeat_spread": {metric: abs(runs[0]["gpu_window"][metric] - runs[3]["gpu_window"][metric])
                                           for metric in METRICS},
        "paired_enabled_minus_disabled": [
            {metric: runs[candidate]["gpu_window"][metric] - runs[control]["gpu_window"][metric] for metric in METRICS}
            for control, candidate in ((0, 1), (3, 2))
        ],
    })
    if legacy_pid is not None:
        result["post_window_gpu_profiles"] = {
            run["mode"]: POST(case, run["gpu_window"], legacy_pid)
            for run, case in zip(runs[2:], cases[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--legacy-pid", type=int)
    parser.add_argument("--diagnostic-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.legacy_pid, args.diagnostic_only), indent=2))
