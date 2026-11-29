"""Check native raid ICB activation and the repeated end-to-end 5K comparison."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
LIFE = run_path(str(HERE / "summarize-raid-native-5k-vertex-consumers.py"))["LIFE"]


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_run(case, mode, diagnostic, baseline, artifacts):
    if ((case / "indirect-mode.txt").read_text().split() != [str(mode), str(int(diagnostic))]
            or load(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("The measured process did not use the recorded mode and isolation")
    return VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                  measurement_seconds=45 if diagnostic else 60, submission_logging=diagnostic)


def read_activation(case, mode, baseline, artifacts):
    verified = check_run(case, mode, True, baseline, artifacts)
    window = verified["verified_gpu_window"]
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    stream = streams[window["stream"]]
    by_serial = {row.serial: row for row in stream}
    records = defaultdict(list)
    lines = (case / "indirect-batch.tsv").read_text().splitlines(keepends=True)
    # The headless controller terminates the process after the verified window.
    # Only the final unterminated stdio record can be incomplete.
    if lines and not lines[-1].endswith("\n"):
        lines.pop()
    for line in lines:
        serial, active_mode, groups, draws, fallback, bytes_, failed = map(int, line.split())
        if (not serial or active_mode != mode or not 2 * groups <= draws or bool(groups) != bool(draws)
                or not 0 <= bytes_ <= 512 * 1024):
            raise ValueError("Invalid grouped encoder counters")
        if serial not in by_serial:
            continue
        records[serial].append((groups, draws, fallback, bytes_, failed))
    joins = [[0] * 5 for _ in frames]
    current_frame = 0
    for row in stream:
        while current_frame < len(frames) and row.submit > frames[current_frame].final.submit:
            current_frame += 1
        if current_frame >= len(frames):
            break
        if not current_frame or row.submit <= frames[current_frame - 1].final.submit:
            continue
        packet = records.get(row.serial, ())
        if sum(p[1] + p[2] for p in packet) > row.draws:
            raise ValueError("The grouped log exceeds the original submission's complete draw count")
        accum = joins[current_frame]
        for groups, draws, fallback, scratch, failed in packet:
            accum[0] += groups
            accum[1] += draws
            accum[2] += fallback
            accum[3] += scratch
            accum[4] = max(accum[4], failed)
    active = [row for row in joins if row[0]]
    if not active or len(active) <= 10:
        raise ValueError("The expected mode produced no sustained grouped draws in the raid")
    return {
        "mode": mode, "window": window, "cast_rows": verified["verified_cast_rows"],
        "gpu_outputs_with_grouped_draws": len(active), "groups": sum(q[0] for q in active),
        "native_draws_through_groups": sum(q[1] for q in active), "native_indexed_fallbacks_in_audited_outputs": sum(q[2] for q in active),
        "failed_opt_in_pipeline_builds_observed": max(q[4] for q in active),
        "groups_per_active_output": LIFE["distribution"]([q[0] for q in active]),
        "draws_per_active_output": LIFE["distribution"]([q[1] for q in active]),
        "scratch_bytes_per_active_output": LIFE["distribution"]([q[3] for q in active]),
    }


def pairs(runs):
    def fps(run):
        return run["window"]["average_completed_fps"]

    def p99(run):
        return run["window"]["p99_gpu_completion_gap_ns"]

    return {
        "control_change_fps": abs(fps(runs[0]) - fps(runs[3])),
        "control_change_p99_ns": abs(p99(runs[0]) - p99(runs[3])),
        "pairs": [{"candidate_minus_original_fps": fps(runs[b]) - fps(runs[a]),
                   "candidate_minus_original_p99_ns": p99(runs[b]) - p99(runs[a])}
                  for a, b in ((0, 1), (3, 2))],
        "median_fps": {str(mode): median(fps(run) for run in runs if run["mode"] == mode) for mode in (0, 2)},
        "median_p99_ns": {str(mode): median(p99(run) for run in runs if run["mode"] == mode) for mode in (0, 2)},
    }


def summarize(root, timed):
    repo = HERE / "results"
    baseline = load(repo / "raid-native-5k-max-baseline.json")
    reference = load(repo / "raid-native-5k-guest-profile.json")
    scratch = root / "native-icb-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    if (restored != reference["restored_runtime_sha256"] or any(artifacts[k] != v for k, v in restored.items())
            or artifacts["renderer_sha256"] != sha(scratch / "renderer-build/libwinemetalgl.dylib")
            or not (scratch / "gpu-tests.log").read_text().endswith("344 tests, 0 failed checks\n")):
        raise ValueError("The verified original runtime, renderer or GPU suite differs")
    probe = load(scratch / "renderer-icb-rebind.json")
    classic_fixture = load(repo / "raid-native-5k-draw-state.json")["native_indirect_rebinding_probe"]
    if probe != classic_fixture:
        raise ValueError("The queued renderer changed the known native ICB readback comparison")
    proof = []
    for line in (scratch / "renderer-icb-rebind.tsv").read_text().splitlines():
        serial, mode, groups, draws, fallback, _, failed = map(int, line.split())
        if serial != 1 or mode != 2 or not groups or draws + fallback != probe["indexed_commands"] or failed:
            raise ValueError("The native comparison lacked real ICB execution and the original fallback")
        proof.append({"groups": groups, "indirect_draws": draws, "original_draws": fallback})
    if len(proof) != probe["render_comparisons"]:
        raise ValueError("The known native readback cases did not all use the actual renderer path")
    report = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "artifact_sha256": artifacts, "restored_reference_runtime": restored,
        "gpu_suite_checks": 344, "exact_queued_renderer_probe": {**probe, "recorded_encoder_comparisons": proof},
        "activation": [read_activation(root / f"native-5k-icb-verify-{i}", i, baseline, artifacts) for i in (1, 2)],
    }
    if timed:
        timings = []
        for i, mode in enumerate((0, 2, 2, 0), 1):
            run = check_run(root / f"native-5k-icb-timed-{i}-{mode}", mode, False, baseline, artifacts)
            timings.append({"mode": mode, "cast_rows": run["verified_cast_rows"], "window": run["verified_gpu_window"]})
        report["timing_cases"] = timings
        report["paired_timings"] = pairs(timings)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--include-timings", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.include_timings), indent=2))
