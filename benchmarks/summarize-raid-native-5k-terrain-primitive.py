"""Verify whole-primitive terrain masks against the native 5K raid captures."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median


HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
LIFE = run_path(str(HERE / "summarize-raid-native-5k-vertex-consumers.py"))["LIFE"]
FPS = "average_completed_fps"
P99 = "p99_gpu_completion_gap_ns"
SHADER = re.compile(r"^winemetalgl: terrain primitive shader (\d+) layers=(\d+) slot=(\d+)$", re.M)
FOCUSED_TEST = "arb_terrain_primitive_masks_preserve_filtered_msaa_color"


def read_json(path):
    return json.loads(path.read_text())


def read_flags(path):
    lines = path.read_text().splitlines(keepends=True)
    # The externally terminated game can leave an incomplete final stdio write.
    if lines and not lines[-1].endswith("\n"):
        lines.pop()
    flags = defaultdict(list)
    rejected = Counter()
    for line in lines:
        kind, *fields = line.split()
        if kind == "X" and len(fields) == 1:
            rejected[fields[0]] += 1
            continue
        if kind != "D" or len(fields) != 4:
            raise ValueError(f"Unknown terrain classification record in {path.name}")
        serial, triangles, omitted, cached = map(int, fields)
        if serial <= 0 or not 0 < triangles <= 4096 or not 0 <= omitted <= 3 * triangles or cached not in (0, 1):
            raise ValueError(f"Invalid terrain classification record in {path.name}")
        flags[serial].append((triangles, omitted, cached))
    return flags, rejected


def check_run(case, mode, diagnostic, baseline, artifacts):
    if (case / "terrain-primitive-mode.txt").read_text().split() != [str(mode), str(int(diagnostic))]:
        raise ValueError(f"Incorrect terrain shader mode in {case.name}")
    if (case / "terrain-primitive.tsv").exists() != diagnostic:
        raise ValueError(f"Incorrect terrain diagnostic instrumentation in {case.name}")
    return VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                  measurement_seconds=45 if diagnostic else 60, submission_logging=diagnostic)


def activation(case, baseline, artifacts):
    verified = check_run(case, 1, True, baseline, artifacts)
    window = verified["verified_gpu_window"]
    compiled = sorted({tuple(map(int, row)) for row in SHADER.findall((case / "client.log").read_text())})
    if not compiled:
        raise ValueError("No live terrain mask shader was linked")
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    flags, rejected = read_flags(case / "terrain-primitive.tsv")
    totals = [[0, 0, 0, 0] for _ in frames]
    frame = 0
    for submission in streams[window["stream"]]:
        while frame < len(frames) and submission.submit > frames[frame].final.submit:
            frame += 1
        if frame >= len(frames):
            break
        if not frame or submission.submit <= frames[frame - 1].final.submit:
            continue
        records = flags.get(submission.serial, [])
        if len(records) > submission.draws:
            raise ValueError("Terrain classifications exceeded the authenticated submission's native draw count")
        totals[frame][0] += len(records)
        for triangles, omitted, cached in records:
            totals[frame][1] += triangles
            totals[frame][2] += omitted
            totals[frame][3] += cached
    active = [row for row in totals if row[2]]
    if len(active) <= 10:
        raise ValueError("Too few GPU-completed raid frames used nonzero primitive masks")
    return {
        "compiled_shaders": [{"serial": i, "layers": n, "buffer_slot": s} for i, n, s in compiled],
        "viewport": verified["viewport"], "cast_rows": verified["verified_cast_rows"], "window": window,
        "world_readback_sha256": verified["world_readback_sha256"],
        "rejected_draws_across_diagnostic_process": dict(sorted(rejected.items())),
        "verified_gpu_outputs_with_active_masks": len(active),
        "classified_draws": sum(row[0] for row in totals), "classified_triangles": sum(row[1] for row in totals),
        "primitive_layer_omission_flags": sum(row[2] for row in totals), "cache_hits": sum(row[3] for row in totals),
        "omission_flags_per_active_gpu_output": LIFE["distribution"]([row[2] for row in active]),
    }


def paired(runs):
    def value(run, key):
        return run["window"][key]

    return {
        "control_change": {key: abs(value(runs[0], key) - value(runs[3], key)) for key in (FPS, P99)},
        "enabled_minus_disabled": [
            {key: value(runs[b], key) - value(runs[a], key) for key in (FPS, P99)} for a, b in ((0, 1), (3, 2))
        ],
        "medians_by_mode": {
            str(mode): {key: median(value(run, key) for run in runs if run["mode"] == mode) for key in (FPS, P99)}
            for mode in (0, 1)
        },
    }


def check_pixel_proof(scratch):
    native = read_json(scratch / "native-coverage.json")
    if (native["viewport"] != [5120, 2880] or native["msaa"] != 4
            or native["bytes_per_image"] != 5120 * 2880 * 4 or native["complete_image_comparisons"] != 2
            or not native["coverage_guard"] or not native["unguarded_mismatching_pixels"]
            or not native["invalid_classification_changed_image"]):
        raise ValueError("The 5K pixel comparison did not exercise the MSAA fallback and its negative controls")
    hashes = []
    tests = []
    for mode in (0, 1):
        full = (scratch / f"gpu-coverage-{mode}.log").read_text()
        focus = (scratch / f"focused-coverage-{mode}.log").read_text()
        total = re.search(r"^(\d+) tests, 0 failed checks$", full, re.M)
        hash_ = re.search(r"^Terrain primitive RGBA FNV-1a ([a-f0-9]{16})$", focus, re.M)
        if not total or not hash_ or f"PASS {FOCUSED_TEST}" not in full or f"PASS {FOCUSED_TEST}" not in focus:
            raise ValueError(f"Missing successful full and focused renderer checks in mode {mode}")
        if bool(SHADER.search(focus)) != bool(mode):
            raise ValueError("The renderer fixture used the wrong linked terrain shader")
        tests.append(int(total[1]))
        hashes.append(hash_[1])
    flagged, rejected = read_flags(scratch / "focused-coverage-1.tsv")
    if (len(set(tests)) != 1 or len(set(hashes)) != 1
            or sorted(row for rows in flagged.values() for row in rows) != [(2, 1, 0), (2, 1, 1)]
            or rejected != {"mask-snapshot": 1}):
        raise ValueError("The renderer comparison did not use a cache hit and invalidation fallback with identical colors")
    return {"renderer_tests_per_mode": tests[0], "renderer_equal_rgba_fnv1a": hashes[0],
            "renderer_focused_matched_primitive_flags_and_invalidation": True, "native_5k_msaa_sliver": native}


def summarize(root, diagnostic, include_timings, legacy_pid):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    scratch = root / "terrain-primitive-live-5k"
    artifacts = read_json(scratch / "artifact-sha256.json")
    restored = read_json(scratch / "restored-runtime.json")
    if (artifacts["renderer_sha256"] != hashlib.sha256((scratch / "renderer-build/libwinemetalgl.dylib").read_bytes()).hexdigest()
            or set(restored) != {"runtime_unsigned_sha256", "runtime_signed_sha256"}
            or any(restored[k] != baseline["artifact_sha256"][k] or artifacts[k] != restored[k] for k in restored)):
        raise ValueError("Incorrect renderer binary or original signed runtime")
    report = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_settings": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "pixel_proof": check_pixel_proof(scratch),
        "activation": activation(root / f"native-5k-terrain-primitive-{diagnostic}", baseline, artifacts),
    }
    if include_timings:
        runs = []
        cases = []
        for i, mode in enumerate((0, 1, 1, 0), 1):
            case = root / f"native-5k-terrain-primitive-timed-{i}-{mode}"
            cases.append(case)
            verified = check_run(case, mode, False, baseline, artifacts)
            runs.append({"mode": mode, "window": verified["verified_gpu_window"], "cast_rows": verified["verified_cast_rows"],
                         "world_readback_sha256": verified["world_readback_sha256"]})
        report["runs_in_capture_order"] = runs
        report["paired_timings"] = paired(runs)
        if legacy_pid is not None:
            read_gpu = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
            report["post_window_gpu_profiles"] = {
                str(run["mode"]): read_gpu(case, run["window"], legacy_pid)
                for run, case in zip(runs[2:], cases[2:])
            }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--diagnostic", required=True, help="name appended to native-5k-terrain-primitive-")
    parser.add_argument("--include-timings", action="store_true")
    parser.add_argument("--legacy-pid", type=int, help="verify the paired GPU traces after the timed windows")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.diagnostic, args.include_timings, args.legacy_pid), indent=2))
