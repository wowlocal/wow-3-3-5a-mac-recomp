"""Compare guest-backed storage for the observed small vertex-buffer maps at native 5K."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
STORAGE = run_path(str(HERE / "summarize-raid-native-5k-particle-batches.py"))
POST = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
BINS = run_path(str(HERE / "summarize-raid-native-5k-guarded-descriptor-ab.py"))["completion_bins"]
VERIFY = STORAGE["VERIFY"]
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")
FOCUSED = "gpu_small_write_map_keeps_queued_vertices_and_unwritten_bytes"


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_tests(scratch):
    result = {}
    for mode in (0, 1):
        i386 = (scratch / f"i386-{mode}.log").read_text()
        gpu = (scratch / f"gpu-tests-{mode}.log").read_text()
        unit = re.search(r"^test_m32: (\d+) checks, 0 failed$", i386, re.M)
        render = re.search(r"^(\d+) tests, 0 failed checks$", gpu, re.M)
        if not (unit and render and f"PASS {FOCUSED}" in gpu):
            raise ValueError(f"The focused map test or either full suite failed in mode {mode}")
        result[mode] = {"i386_checks_passed": int(unit[1]), "gpu_tests_passed": int(render[1])}
    if result[0] != result[1]:
        raise ValueError("The two modes ran different correctness checks")
    return result


def check_mode(case, expected, diagnostic):
    if (case / "small-vertex-mode.txt").read_text().split() != [str(expected), str(int(diagnostic))]:
        raise ValueError(f"The process selected the wrong small vertex storage mode in {case.name}")


def read_diagnostic(case, baseline, artifacts, mode):
    check_mode(case, mode, True)
    observed = STORAGE["read_case"](case, baseline, artifacts)
    counts = observed["counts"]
    groups = counts["matched_m32_mapping_pairs"]
    direct = sum(gate["storage_kinds"]["direct_guest_storage"] for gate in observed["gates"])
    if (direct > 0) != bool(mode):
        raise ValueError("The opt-in did not change the actual mapped particle storage")
    reused = sum(gate["reuse_within_output"]["groups_reusing_prior_guest_output_bytes_within_output"]
                 for gate in observed["gates"])
    outputs = [output for gate in observed["gates"] for output in gate["output_frames"]]
    copies = counts["map_copy_in_bytes"] + counts["unmap_cpu_copy_bytes"] + counts["flush_cpu_copy_bytes"]
    return {
        "mode": mode, "window": observed["gpu_window"], "cast_rows": observed["cast_rows"],
        "matched_storage_groups": groups, "groups_with_direct_guest_storage": direct,
        "groups_reusing_prior_guest_output_bytes_within_output": reused,
        "observed_outputs_with_matching_groups": len(outputs),
        "copy_bytes_before_map_return": counts["map_copy_in_bytes"],
        "copy_bytes_on_unmap": counts["unmap_cpu_copy_bytes"],
        "copy_bytes_on_explicit_flush": counts["flush_cpu_copy_bytes"],
        "mean_bridge_copy_bytes_per_observed_output": copies / len(outputs),
        "median_groups_with_disjoint_direct_output_ranges": median(
            output.get("direct_groups_with_disjoint_output_ranges", 0) for output in outputs
        ),
        "median_quads_in_disjoint_direct_output_ranges": median(
            output.get("quads_in_direct_groups_with_disjoint_output_ranges", 0) for output in outputs
        ),
        "diagnostic_counts": counts,
        "groups_per_gate": [gate["storage_kinds"] for gate in observed["gates"]],
    }


def read_run(case, baseline, artifacts, mode):
    check_mode(case, mode, False)
    result = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=60)
    if any((case / name).exists() for name in ("particle-storage.tsv", "phase-calls.bin", "particle-plan.bin")):
        raise ValueError(f"The timed arm used diagnostic logging in {case.name}")
    window = result["verified_gpu_window"]
    return {"mode": mode, "window": window, "cast_rows": result["verified_cast_rows"],
            "world_readback_sha256": result["world_readback_sha256"],
            "resident_kib_after_window": int((case / "post-window-rss-kib.txt").read_text()),
            "completed_outputs_per_10s": BINS(case, window)}


def summarize(root, legacy_pid, diagnostic_only):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    scratch = root / "small-vertex-storage-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    expected = {key: baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")}
    if (restored != expected or sha(scratch / "runtime-source/ocerz") != artifacts["runtime_unsigned_sha256"]
            or sha(scratch / "renderer-build/libwinemetalgl.dylib") != artifacts["renderer_sha256"]):
        raise ValueError("The selected trial binaries or restored original differ")
    result = {
        "artifact_sha256": artifacts, "restored_reference_runtime": restored,
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_graphics": baseline["graphics"]["actual"], "correctness": validate_tests(scratch),
        "mapping_diagnostics": {mode: read_diagnostic(
            root / f"native-5k-small-vertex-storage-diagnostic-{mode}", baseline, artifacts, mode
        ) for mode in (0, 1)},
    }
    if diagnostic_only:
        return result
    modes = (0, 1, 1, 0)
    cases = [root / f"native-5k-small-vertex-storage-{i}-{mode}" for i, mode in enumerate(modes, 1)]
    runs = [read_run(case, baseline, artifacts, mode) for case, mode in zip(cases, modes)]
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
            run["mode"]: POST(case, run["window"], legacy_pid) for case, run in zip(cases[2:], runs[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--legacy-pid", type=int)
    parser.add_argument("--diagnostic-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.legacy_pid, args.diagnostic_only), indent=2))
