"""Verify native 5K particle publication and paired worker replacement timings."""

import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
SHADOW = run_path(str(HERE / "summarize-raid-native-5k-emitter-shadow.py"))
AUDIT, LIFE, Job = (SHADOW[k] for k in ("AUDIT", "LIFE", "Job"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
READBACK_BYTES = 44236817


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_worker(case, mode, warm):
    rows = (case / "worker.log").read_text().splitlines()
    if json.loads(rows[0]) != warm or (case / "worker.stderr").read_text().strip():
        raise ValueError("Worker warmup or execution did not pass")
    summary = json.loads(rows[-1])
    if (load(case / "publish-counts.json") != summary or summary["mode"] != mode or not summary["worker_pid"]
            or summary["produced"] != summary["completed"] or summary["reclaimed"] != summary["completed"]
            or not summary["bytes_applied"] or not summary["applied"] or summary["notify_errors"]
            or summary["applied"] + summary["used_original"] != summary["produced"]
            or summary["skipped"] != (0 if mode == 1 else summary["applied"])):
        raise ValueError("The original fallback and worker publication counts are inconsistent")
    return summary, rows[1:-2] if mode < 3 else []


def check_case(case, mode, seconds, baseline, artifacts):
    if ((case / "publish-mode.txt").read_text().strip() != str(mode)
            or load(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}
            or (case / "small-vertex-mode.txt").read_text().split() != ["1", "1" if mode in (1, 2) else "0"]):
        raise ValueError("The measured renderer process and native isolation switches differ")
    return VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                  measurement_seconds=seconds, submission_logging=mode in (1, 2))


def read_diagnostic(case, mode, baseline, artifacts, warm):
    check_case(case, mode, 45, baseline, artifacts)
    stats, packets = read_worker(case, mode, warm)
    ranges = []

    def observe(region, first_submission):
        ranges.append((region, first_submission))

    # The first short gate acquires the active native readback and can straddle
    # the synchronous readback flush without a complete preparation call.
    verified = AUDIT["read_case"](case, baseline, artifacts, observe=observe, gate_indices=(1, 2))
    if len(packets) != stats["produced"] * 3 or stats["worker_pid"] == verified["verified_gpu_window"]["pid"]:
        raise ValueError("Worker output does not cover the measured process queue")
    ranges.sort(key=lambda item: item[0].mapped.tick)
    map_ticks = [region.mapped.tick for region, _ in ranges]
    found = Counter()
    margins, active_waits = [], []
    for i in range(0, len(packets), 3):
        tag, *row = packets[i].split()
        job = Job(*map(int, row))
        ref, ref_seq, orig_done = packets[i + 1].split()
        apply, seq, skipped, status, at = packets[i + 2].split()
        skipped, status, at, orig_done = map(int, (skipped, status, at, orig_done))
        if (tag != "ROW" or ref != "VERIFY" or apply != "APPLY"
                or job.sequence != 1 + i // 3 or int(ref_seq) != job.sequence or int(seq) != job.sequence
                or job.worker_status != 1 or skipped != (mode == 2) or status not in (1, 2)
                or (mode == 1 and (job.original_status != 1 or job.output_difference or job.cpu_difference))
                or (mode == 2 and (job.original_status or orig_done))):
            raise ValueError("The eligible calls disagreed or the old emitter executed in the replacement arm")
        if status == 2:
            if at or skipped:
                raise ValueError("A skipped original was lost or an unpublished output was counted")
            found["retained_original"] += 1
            continue
        if not job.enqueued <= job.started <= job.published <= at:
            raise ValueError("The renderer copied bytes before the worker published them")
        found["applied"] += 1
        index = bisect_right(map_ticks, job.enqueued) - 1
        if index < 0:
            continue
        mapped, first = ranges[index]
        host = mapped.mapped.host + job.destination - mapped.mapped.guest
        if (mapped.mapped.cpu != job.cpu or
                not mapped.host_start <= host <= mapped.host_end - job.vertex_bytes or
                not job.enqueued <= mapped.closed.tick):
            continue
        found["applied_matched_to_first_metal_submission"] += 1
        found["applied_by_first_metal_submission"] += at <= first.submit
        found["after_original_unmap"] += at > mapped.closed.tick
        margins.append(first.submit - at)
        if mode == 2 and job.published > mapped.closed.tick:
            active_waits.append(job.published - mapped.closed.tick)
    if (found["applied"] != stats["applied"] or found["retained_original"] != stats["used_original"]
            or not found["applied_matched_to_first_metal_submission"]
            or found["applied_by_first_metal_submission"] != found["applied_matched_to_first_metal_submission"]):
        raise ValueError("The observed render commands read a native vertex payload outside the checked handoff")
    readback = case / "particle-frame.ppm"
    with readback.open("rb") as file:
        if readback.stat().st_size != READBACK_BYTES or file.read(17) != b"P6\n5120 2880\n255\n":
            raise ValueError("Missing active native-resolution readback")
    return {
        "mode": mode, "gpu_window": verified["verified_gpu_window"], "cast_rows": verified["cast_rows"],
        "counts": stats, "particular_buffer_publications": found,
        "median_apply_to_first_metal_submit_ns": median(margins), "minimum_apply_to_first_metal_submit_ns": min(margins),
        "median_worker_ready_after_unmap_ns_when_later": median(active_waits) if active_waits else None,
        "active_render_readback_sha256": sha(readback),
    }


def read_timing(case, mode, baseline, artifacts, warm):
    run = check_case(case, mode, 60, baseline, artifacts)
    stats = None
    active = None
    if mode:
        stats, _ = read_worker(case, mode, warm)
        interval = load(case / "active-window.json")
        active = interval["applied_at_end"] - interval["applied_at_start"]
        if (not 0 < active <= stats["applied"] or
                interval["skipped_at_end"] - interval["skipped_at_start"] <= 0):
            raise ValueError("The timed particle worker was inactive inside the verified capture")
    return {"mode": mode, "gpu_window": run["verified_gpu_window"], "cast_rows": run["verified_cast_rows"],
            "overall_worker_counts": stats, "applied_in_measured_window_bracket": active}


def paired_timings(runs):
    def fps(r):
        return r["gpu_window"]["average_completed_fps"]

    def p99(r):
        return r["gpu_window"]["p99_gpu_completion_gap_ns"]

    return {
        "control_repeat_difference_fps": abs(fps(runs[0]) - fps(runs[3])),
        "control_repeat_difference_p99_ns": abs(p99(runs[0]) - p99(runs[3])),
        "pairs": [{"candidate_minus_original_fps": fps(runs[c]) - fps(runs[a]),
                   "candidate_minus_original_p99_ns": p99(runs[c]) - p99(runs[a])}
                  for a, c in ((0, 1), (3, 2))],
        "median_fps": {str(mode): median(fps(run) for run in runs if run["mode"] == mode) for mode in (0, 3)},
        "median_p99_ns": {str(mode): median(p99(run) for run in runs if run["mode"] == mode) for mode in (0, 3)},
    }


def summarize(root, guest, include_timings):
    results = HERE / "results"
    baseline = load(results / "raid-native-5k-max-baseline.json")
    reference = load(results / "raid-native-5k-guest-profile.json")
    warm = load(results / "raid-native-5k-early-inputs.json")
    local = root / "emitter-publish-5k"
    artifacts = load(local / "artifact-sha256.json")
    restored = load(local / "restored-runtime.json")
    image = sha(guest)
    worker = local / "runtime-source/tests/unit/bin/test_emitter_replay"
    if (image != reference["guest_image_sha256"] or restored != reference["restored_runtime_sha256"]
            or artifacts["runtime_unsigned_sha256"] != sha(local / "runtime-source/ocerz")
            or artifacts["renderer_sha256"] != sha(local / "renderer-build/libwinemetalgl.dylib")
            or sha(root / "emitter-early-5k/cases.bin") != warm["early_replay_file_sha256"]
            or not (local / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")
            or not (local / "gpu-tests.log").read_text().endswith("345 tests, 0 failed checks\n")):
        raise ValueError("The native runtime, GPU suite, renderer or restored reference differs")
    report = {
        "guest_image_sha256": image, "measured_artifacts": artifacts, "worker_sha256": sha(worker),
        "restored_runtime": restored, "i386_checks_passed": 812, "gpu_checks_passed": 345,
        "diagnostic_cases": [read_diagnostic(root / f"native-5k-emitter-publish-verify-{mode}", mode,
                                            baseline, artifacts, warm["isolated_worker"]) for mode in (1, 2)],
    }
    if include_timings:
        runs = [read_timing(root / f"native-5k-emitter-publish-timed-{order}-{mode}", mode, baseline, artifacts,
                            warm["isolated_worker"]) for order, mode in enumerate((0, 3, 3, 0), 1)]
        report["timing_cases"] = runs
        report["paired_timings"] = paired_timings(runs)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--include-timings", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.include_timings), indent=2))
