"""Verify the native 5K zero-weight terrain sampling comparison."""

import argparse
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median


HERE = Path(__file__).resolve().parent
EARLY_DEPTH = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))
FPS, P99 = "average_completed_fps", "p99_gpu_completion_gap_ns"
COMPILE = re.compile(r"^winemetalgl: zero-weight terrain shader (\d+) layers=(\d+)$", re.M)
REQUEST = re.compile(r"^winemetalgl: zero-weight terrain requests (\d+)$", re.M)
FOCUSED_TEST = "arb_zero_weight_layer_preserves_filtered_msaa_color"
VIEWPORT = "native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1"


def read_log(text):
    if "zero-weight terrain shader fallback" in text or "MSL compile failed" in text:
        raise ValueError("A zero-weight terrain shader fell back or failed validation")
    return {
        "compiled_shaders": sorted({tuple(map(int, entry)) for entry in COMPILE.findall(text)}),
        "eligible_calls_after_viewport": [int(n) for n in REQUEST.findall(text.partition(VIEWPORT)[2])],
        "eligible_calls_high_water_mark": max(map(int, REQUEST.findall(text)), default=0),
    }


def verify_tests(path):
    modes = {}
    for mode in (0, 1):
        full = (path / f"gpu-tests-{mode}.log").read_text()
        focus = (path / f"focused-{mode}.log").read_text()
        tests = re.search(r"^(\d+) tests, 0 failed checks$", full, re.M)
        checksum = re.search(r"^Zero-weight terrain RGBA FNV-1a ([0-9a-f]{16})$", focus, re.M)
        if not tests or not checksum or f"PASS {FOCUSED_TEST}" not in full or f"PASS {FOCUSED_TEST}" not in focus:
            raise ValueError(f"Missing the full or focused per-mode 4× MSAA test in mode {mode}")
        witness = read_log(focus)
        if bool(witness["compiled_shaders"]) != bool(mode):
            raise ValueError("The focused check used the wrong texture shader")
        modes[mode] = {"tests_passed": int(tests[1]), "focused_rgba_fnv1a": checksum[1], "shader_log": witness}
    if modes[0]["focused_rgba_fnv1a"] != modes[1]["focused_rgba_fnv1a"] or modes[0]["tests_passed"] != modes[1]["tests_passed"]:
        raise ValueError("Zero-weight texture sampling changed the checked framebuffer")
    return modes


def verify_quad_probe(path):
    message = (path / "quad-lane-order.log").read_text().strip()
    match = re.fullmatch(r"(.+), samples=(\d+), pixels=(\d+), complete=(\d+), skipped=(\d+), inconsistent=(\d+)", message)
    if not match:
        raise ValueError("The device quad probe output is missing")
    samples, pixels, complete, skipped, inconsistent = map(int, match.groups()[1:])
    if samples != 4 or pixels != 32768 or complete != pixels or skipped * 2 != complete or inconsistent:
        raise ValueError("The device probe did not confirm the ballot grouping and conditional branch")
    return {"device": match[1], "samples": samples, "pixels": pixels, "complete_quad_pixels": complete,
            "pixels_taking_skip_branch": skipped, "pixels_with_inconsistent_quad_lanes": inconsistent}


def summarize(root, legacy_pid):
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    output = root / "terrain-zero-5k"
    artifacts = json.loads((output / "artifact-sha256.json").read_text())
    if any(artifacts[key] != baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("The comparison used a different original runtime")

    def read_case(case, mode, log, duration):
        checked = EARLY_DEPTH["VERIFY"](case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                                        measurement_seconds=duration)
        if (case / "terrain-zero-mode.txt").read_text().split() != [str(mode), str(log)]:
            raise ValueError(f"Incorrect terrain shader mode in {case.name}")
        witness = read_log((case / "client.log").read_text())
        if log:
            if ({layers for _, layers in witness["compiled_shaders"]} != {1, 2, 3}
                    or len(witness["eligible_calls_after_viewport"]) < 2):
                raise ValueError("The native 5K diagnostic did not exercise all measured terrain shaders")
        elif any(witness.values()):
            raise ValueError("A timed window used diagnostic logging")
        return {"mode": mode, "gpu_window": checked["verified_gpu_window"], "cast_rows": checked["verified_cast_rows"],
                "world_readback_sha256": checked["world_readback_sha256"], "shader_log": witness}

    modes = (0, 1, 1, 0)
    cases = [root / f"native-5k-terrain-zero-5k-{index}-{mode}" for index, mode in enumerate(modes, 1)]
    runs = [read_case(case, mode, 0, 60) for case, mode in zip(cases, modes)]
    result = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_settings": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "renderer_validation": verify_tests(output),
        "native_metal_quad_probe": verify_quad_probe(output),
        "diagnostic_run": read_case(root / "native-5k-terrain-zero-5k-diagnostic", 1, 1, 25),
        "runs_in_capture_order": runs,
        "medians_by_mode": {
            mode: {key: median(item["gpu_window"][key] for item in runs if item["mode"] == mode) for key in (FPS, P99)}
            for mode in (0, 1)
        },
        "paired_enabled_minus_disabled": [
            {key: runs[enabled]["gpu_window"][key] - runs[disabled]["gpu_window"][key] for key in (FPS, P99)}
            for disabled, enabled in ((0, 1), (3, 2))
        ],
    }
    if legacy_pid is not None:
        result["post_window_gpu_profiles"] = {
            run["mode"]: EARLY_DEPTH["read_post_window_gpu"](case, run["gpu_window"], legacy_pid)
            for case, run in zip(cases[2:], runs[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--legacy-pid", type=int, help="verify the paired post-window GPU traces")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.legacy_pid), indent=2))
