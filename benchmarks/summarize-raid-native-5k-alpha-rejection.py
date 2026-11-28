"""Join the native 5K alpha audit with completed outputs and report rejection rates."""

import argparse
from bisect import bisect_right
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify"]
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
PROBE = re.compile(r"^Alpha audit (depth-filtered )?group ([01]) verified (\d+) rejected of (\d+) sampled fragments and (\d+) matching RGBA bytes$", re.M)
PROGRAMS = ("14", "20")


def verify_probe(scratch):
    rows = [(bool(depth), *map(int, raw)) for depth, *raw in PROBE.findall((scratch / "probe.log").read_text())]
    checks = re.search(r"^(\d+) tests, 0 failed checks$", (scratch / "gpu-tests.log").read_text(), re.M)
    if ([row[:2] for row in rows] != [(False, 0), (False, 1), (True, 0), (True, 1)] or not checks
            or any(not 0 < rejected < sampled or size != 65536 for _, _, rejected, sampled, size in rows)):
        raise ValueError("The Metal rejection counter or renderer GPU suite did not pass")
    return {
        "gpu_tests_passed": int(checks[1]),
        "focused_4x_msaa_checks": [
            {"depth_filtered": depth, "group": group, "rejected": rejected, "sampled": sampled, "match_rgba_bytes": size}
            for depth, group, rejected, sampled, size in rows
        ],
    }


def read_counts(case, pid):
    records = {}
    for raw in LIFE["rows"](case / "alpha-counts.tsv", 9):
        owner, serial, end, group, draws, tried, rejected = map(int, raw[:7])
        if owner != pid:
            raise ValueError("Unexpected process in the alpha rejection log")
        lower, upper = map(float, raw[7:])
        key = serial, end, group
        if (serial <= 0 or end <= 0 or group not in (0, 1) or draws <= 0 or not 0 <= rejected <= tried
                or not math.isfinite(lower) or not math.isfinite(upper) or not 0 <= lower <= upper <= 1
                or key in records):
            raise ValueError("Invalid or duplicate alpha counter row")
        records[key] = draws, tried, rejected, lower, upper
    return records


def summarize_case(case, baseline, original, renderer, shaders):
    artifact = json.loads((case / "artifact-sha256.json").read_text())
    checked = VERIFY(case, case / "graphics-settings.lua", measurement_seconds=25)
    if (checked["graphics"]["issues"] or checked["graphics"]["actual"] != baseline["graphics"]["actual"]
            or artifact["renderer_sha256"] != renderer
            or any(artifact[k] != original[k] for k in ("runtime_unsigned_sha256", "runtime_signed_sha256"))
            or (case / "color-only-msaa-mode.txt").read_text().split() != ["1", "0"]
            or (case / "pass-mode.txt").read_text().split() != ["2048", "1"]
            or (case / "render-end-mode.txt").read_text().split() != ["deferred", "1"]):
        raise ValueError("The alpha counters did not run in the selected maximum-quality 5K fixture")
    window = checked["verified_gpu_window"]
    by_end, by_stream = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    submissions = by_stream[frames[0].final.stream]
    LIFE["explain_intervals"](frames, False, submissions)
    counts = read_counts(case, window["pid"])
    completed = {(cmd.serial, cmd.end): cmd for cmd in submissions}
    selected = {key: val for key, val in counts.items() if
                (key[0], key[1]) in completed and frames[0].final.serial < key[0] <= frames[-1].final.serial}
    if {group for _, _, group in selected} != {0, 1}:
        raise ValueError("One of the two selected ARB shaders produced no completed counter rows")

    ends = [frame.final.serial for frame in frames]
    by_program = defaultdict(list)
    per_frame = defaultdict(lambda: [0, 0])
    audited_draws_by_buffer = defaultdict(int)
    for (serial, end, group), (draws, tried, rejected, lower, upper) in selected.items():
        audited_draws_by_buffer[serial, end] += draws
        frame_index = bisect_right(ends, serial - 1)
        per_frame[group, frame_index][0] += tried
        per_frame[group, frame_index][1] += rejected
        by_program[group].append((draws, tried, rejected, lower, upper))
    if any(draws > completed[key].draws for key, draws in audited_draws_by_buffer.items()):
        raise ValueError("Audited draws outnumber the completed command buffer's draws")

    programs = {}
    for group in range(2):
        source = shaders[PROGRAMS[group]]
        rows = by_program[group]
        tried = sum(row[1] for row in rows)
        rejected = sum(row[2] for row in rows)
        frame_ratios = [refused / attempted for (which, _), (attempted, refused) in per_frame.items()
                        if which == group and attempted]
        if not tried or not frame_ratios:
            raise ValueError("The GPU did not write the selected counters")
        programs[PROGRAMS[group]] = {
            "source_sha256": source["source_sha256"],
            "source_texture_reads": source["texture_reads_for_output"],
            "completed_command_buffer_rows": len(rows),
            "audited_draws": sum(row[0] for row in rows),
            "sampled_alpha_test_invocations": tried,
            "sampled_alpha_test_rejections": rejected,
            "sampled_rejection_fraction": rejected / tried,
            "alpha_reference_bounds": [min(row[3] for row in rows), max(row[4] for row in rows)],
            "frames_with_nonzero_samples": len(frame_ratios),
            "per_frame_rejection_fraction": {"min": min(frame_ratios), "median": median(frame_ratios), "max": max(frame_ratios)},
        }
    return {
        "verified_fixture": checked,
        "completed_outputs_with_full_submission_bands": len(frames) - 1,
        "total_draws_in_full_submission_bands": sum(f.draws for f in frames[1:]),
        "programs": programs,
    }


def summarize(root, repeats):
    reference = json.loads((HERE / "results/raid-native-5k-bounds-inline-ab.json").read_text())["restored_reference_artifact_sha256"]
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    shaders = json.loads((HERE / "results/raid-native-5k-arb-textures.json").read_text())["programs"]
    scratch = root / "alpha-rejection-5k"
    renderer = hashlib.sha256((scratch / "build/libwinemetalgl.dylib").read_bytes()).hexdigest()
    return {
        "fragment_sampling_pattern": "one in 128 hashed pixel positions, at the invocation rate of the instrumented shader",
        "color_and_counter_validation": verify_probe(scratch),
        "captures": [summarize_case(root / f"native-5k-alpha-rejection-{i}", baseline, reference, renderer, shaders)
                     for i in range(1, repeats + 1)],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--repeats", type=int, default=2, choices=(1, 2))
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.repeats), indent=2))
