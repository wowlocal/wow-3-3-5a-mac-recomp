"""Verify the native 5K opaque depth prepass experiment."""

import argparse
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median


HERE = Path(__file__).resolve().parent
previous = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))
VERIFY = previous["VERIFY"]
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")
GROUP = re.compile(r"^winemetalgl: opaque depth prepass groups=(\d+) draws=(\d+)$", re.M)
VIEWPORT_WITNESS = "native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1"
FOCUSED_TEST = "arb_opaque_prepass_keeps_color_order_and_depth"


def replay_counts(text):
    records = [tuple(map(int, pair)) for pair in GROUP.findall(text)]
    if any(groups <= 0 or draws < 8 * groups for groups, draws in records):
        raise ValueError("A reported depth prepass is smaller than the active replay threshold")
    return {
        "encoders_with_prepass": len(records),
        "groups": sum(groups for groups, _ in records),
        "draws": sum(draws for _, draws in records),
        "median_draw_count_per_encoder": median(draws for _, draws in records) if records else 0,
        "largest_draw_count_per_encoder": max((draws for _, draws in records), default=0),
    }


def verified_window(case, mode, log, baseline, artifacts, duration):
    report = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=duration)
    if (case / "opaque-prepass-mode.txt").read_text().split() != [str(mode), str(log)]:
        raise ValueError(f"The wrong opaque prepass comparison mode ran in {case.name}")
    client = (case / "client.log").read_text()
    if "opaque depth pipeline unavailable" in client or (not log and GROUP.search(client)):
        raise ValueError(f"The prepass did not run with the expected logging and pipeline policy in {case.name}")
    result = {
        "mode": mode,
        "gpu_window": report["verified_gpu_window"],
        "cast_rows": report["verified_cast_rows"],
        "world_readback_sha256": report["world_readback_sha256"],
    }
    if log:
        counts = replay_counts(client.partition(VIEWPORT_WITNESS)[2])
        if counts["encoders_with_prepass"] < 100 or counts["draws"] < 5000:
            raise ValueError("The native 5K diagnostic did not exercise enough depth prepasses")
        result["prepasses_after_viewport_witness"] = counts
    return result


def verify_tests(output):
    validation = {}
    for mode in (0, 1):
        complete = (output / f"gpu-tests-{mode}.log").read_text()
        focused = (output / f"focused-{mode}.log").read_text()
        count = re.search(r"^(\d+) tests, 0 failed checks$", complete, re.M)
        checksum = re.search(r"^Opaque prepass RGBA FNV-1a ([0-9a-f]{16})$", focused, re.M)
        if (not count or not checksum or f"PASS {FOCUSED_TEST}" not in complete or
                f"PASS {FOCUSED_TEST}" not in focused or "1 tests, 0 failed checks" not in focused):
            raise ValueError(f"The 4× MSAA test or full GPU suite failed in mode {mode}")
        calls = replay_counts(focused)
        if (mode == 0 and calls["draws"]) or (mode == 1 and (calls["draws"] < 270 or calls["groups"] < 3)):
            raise ValueError(f"The focused test did not use the expected GPU path in mode {mode}")
        validation[mode] = {"gpu_tests_passed": int(count[1]), "focused_rgba_fnv1a": checksum[1], "focused_prepass": calls}
    if (validation[0]["gpu_tests_passed"] != validation[1]["gpu_tests_passed"] or
            validation[0]["focused_rgba_fnv1a"] != validation[1]["focused_rgba_fnv1a"]):
        raise ValueError("The opaque depth prepass changed the focused 4× MSAA color output")
    return validation


def summarize(root, legacy_pid):
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    label = "opaque-prepass-5k"
    artifacts = json.loads((root / label / "artifact-sha256.json").read_text())
    if any(artifacts[key] != baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("The native 5K prepass experiment did not use the verified original runtime")

    diagnostic = verified_window(root / f"native-5k-{label}-diagnostic", 1, 1, baseline, artifacts, 25)
    modes = (0, 1, 1, 0)
    cases = [root / f"native-5k-{label}-{index}-{mode}" for index, mode in enumerate(modes, 1)]
    runs = [verified_window(case, mode, 0, baseline, artifacts, 60) for case, mode in zip(cases, modes)]
    result = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_settings": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "renderer_validation": verify_tests(root / label),
        "diagnostic_run": diagnostic, "runs_in_capture_order": runs,
        "medians_by_mode": {
            mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode) for metric in METRICS}
            for mode in (0, 1)
        },
        "paired_enabled_minus_disabled": [
            {metric: runs[enabled]["gpu_window"][metric] - runs[disabled]["gpu_window"][metric] for metric in METRICS}
            for disabled, enabled in ((0, 1), (3, 2))
        ],
    }
    if legacy_pid is not None:
        result["post_window_gpu_profiles"] = {
            run["mode"]: previous["read_post_window_gpu"](case, run["gpu_window"], legacy_pid)
            for case, run in zip(cases[2:], runs[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--legacy-pid", type=int, help="verify the paired post-window GPU traces")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.legacy_pid), indent=2))
