"""Verify the queued MSAA swap resolve and bound CPU/GPU overlap in the native 5K raid."""

import argparse
from bisect import bisect_left
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent
DEFERRED = run_path(str(HERE / "summarize-raid-deferred-tail.py"))
SYSTEM = DEFERRED["SYSTEM"]
LIFE = DEFERRED["LIFE"]
CAPTURE = run_path(str(HERE / "summarize-metal-frame-capture.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))
ACTIVATION = re.compile(r"^winemetalgl: deferred swap resolves (\d+)$", re.M)
FOCUSED_TEST = "arb_msaa_swap_defers_resolve_without_reordering"
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")


def bounds_between_swaps(frames, buffers, activity, witness, used_submission_ids):
    """CPU-clock deltas bound intersection with traced GPU intervals on the same wall clock."""
    outputs = [f.final.end for f in frames if witness["begin_uptime_ns"] <= f.final.end <= witness["end_uptime_ns"]]
    offset, tolerance, alignment = CAPTURE["align_capture_stages"](buffers, outputs)
    fragment_ends = sorted({max(times) for intervals in buffers.values()
                            if (times := [end for _, end, stage, _ in intervals if stage == "Fragment"])})
    active = activity["client"]
    first, last = min(lo for lo, _ in active), max(hi for _, hi in active)
    current, longest = [], []
    for frame in frames:
        end = frame.final.end - offset
        ix = bisect_left(fragment_ends, end)
        near = fragment_ends[max(0, ix - 1):ix + 1]
        if not near or min(abs(end - n) for n in near) > tolerance or not first <= frame.entry - offset <= last:
            current = []
            continue
        if current and frame.sequence != current[-1].sequence + 1:
            current = []
        current.append(frame)
        if len(current) > len(longest):
            longest = current.copy()
    if len(longest) < 100:
        raise ValueError("The Metal clock has no continuous matched interval with CPU swap timestamps")

    gpu = interval_coverage(active)
    fragment = interval_coverage(activity["Fragment"])
    vertex = interval_coverage(activity["Vertex"])
    desktop = interval_coverage(activity["windowserver"])
    rows = []
    for before, after in zip(longest, longest[1:]):
        a, b = before.entry - offset, after.entry - offset
        wall = b - a
        dt = after.cpu - before.cpu
        if wall <= 0 or dt <= 0 or dt > wall + 1000:
            raise ValueError("The thread CPU delta lies outside the measured wall interval")
        dt = min(dt, wall)
        work = gpu(a, b)
        lower, upper = max(0, dt + work - wall), min(dt, work)
        sa, sb = before.final.end - offset, after.final.end - offset
        rows.append({
            "swap_entry_interval_ns": wall, "calling_thread_cpu_ns": dt,
            "client_gpu_active_between_swaps_ns": work,
            "cpu_gpu_overlap_lower_bound_ns": lower, "cpu_gpu_overlap_upper_bound_ns": upper,
            "gpu_inactive_while_caller_runs_lower_bound_ns": dt - upper,
            "gpu_inactive_while_caller_runs_upper_bound_ns": dt - lower,
            "gpu_completion_interval_ns": sb - sa,
            "client_gpu_active_per_completion_ns": gpu(sa, sb),
            "fragment_active_per_completion_ns": fragment(sa, sb),
            "vertex_active_per_completion_ns": vertex(sa, sb),
            "windowserver_active_per_completion_ns": desktop(sa, sb),
        })
    return {
        "consecutive_outputs": len(longest), "matched_clock": {**alignment, "offset_ns": offset},
        "worker_final_buffers_in_matched_outputs": sum(frame.final.serial in used_submission_ids for frame in longest[1:]),
        "phase_distributions_ns": {key: LIFE["distribution"]([row[key] for row in rows]) for key in rows[0]},
    }


def verify_tests(output):
    result = {}
    for mode in (0, 1):
        text = (output / f"gpu-tests-{mode}.log").read_text()
        focused = (output / f"focused-{mode}.log").read_text()
        tests = re.search(r"^(\d+) tests, 0 failed checks$", text, re.M)
        checksum = re.search(r"^Deferred swap RGBA FNV-1a ([0-9a-f]{16})$", focused, re.M)
        if not tests or not checksum or f"PASS {FOCUSED_TEST}" not in text or f"PASS {FOCUSED_TEST}" not in focused:
            raise ValueError("The offscreen 4× MSAA swap test or GPU suite failed")
        active = [int(n) for n in ACTIVATION.findall(focused)]
        if bool(active) != bool(mode):
            raise ValueError("The focused swap test used the wrong resolve policy")
        result[mode] = {"gpu_tests_passed": int(tests[1]), "focused_rgba_fnv1a": checksum[1], "worker_resolve_witness": active}
    if any(result[0][field] != result[1][field] for field in ("gpu_tests_passed", "focused_rgba_fnv1a")):
        raise ValueError("The two swap policies produced different focused readbacks")
    return result


def verify_policy(case, mode, logging):
    if (case / "deferred-swap-mode.txt").read_text().split() != [str(mode), str(logging)]:
        raise ValueError(f"The wrong swap policy ran in {case.name}")
    records = [int(n) for n in ACTIVATION.findall((case / "client.log").read_text())]
    if not logging and records:
        raise ValueError("A timed capture enabled the diagnostic swap log")
    return records


def summarize_diagnostic(case, mode, baseline, artifacts, legacy_pid):
    report = VERIFY["verify"](case, case / "graphics-settings.lua", measurement_seconds=25)
    if report["graphics"]["issues"] or report["graphics"]["actual"] != baseline["graphics"]["actual"] or report["artifact_sha256"] != artifacts:
        raise ValueError("The instrumented swap run used a different 5K configuration or binary")
    if ((case / "pass-mode.txt").read_text().split() != ["2048", "1"]
            or (case / "render-end-mode.txt").read_text().split() != ["deferred", "1"]
            or (case / "color-only-msaa-mode.txt").read_text().split() != ["1", "0"]):
        raise ValueError("The swap instrumentation differs between comparison runs")
    requests = verify_policy(case, mode, 1)
    window = report["verified_gpu_window"]
    pid = window["pid"]
    witness = json.loads((case / "trace-witness.json").read_text())
    if (witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or witness["requested_seconds"] != 6 or witness["begin_uptime_ns"] >= witness["end_uptime_ns"]):
        raise ValueError("The GPU recorder did not trace the verified client")
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, has_cpu = LIFE["read_frames"](case, window, by_end, False)
    if not has_cpu:
        raise ValueError("The diagnostic has no game-thread CPU clocks")
    serials = {int(row[1]) for row in LIFE["rows"](case / "render-worker.tsv", 6)}
    marked = [frame.final for frame in frames if frame.final.serial in serials]
    matched = DEFERRED["worker_timings"](case, marked)
    if (mode and (not requests or max(requests) < 4096 or len(matched) < .9 * len(frames))
            or not mode and (requests or len(matched) > .1 * len(frames))):
        raise ValueError("The renderer did not apply the expected final buffer policy")
    cpu_reserve = [left[1] - left[0] for left in matched.values()]
    worker_drain = [left[4] - left[3] for left in matched.values()]
    buffers, activity, counts = SYSTEM["gpu_activity"](case / "gpu-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("Earlier GPU work overlapped the swap diagnostic")
    return {
        "mode": mode, "verified_fixture": report, "trace_witness": witness,
        "activation_log_high_water_mark": max(requests, default=0),
        "final_buffers_closed_on_worker": len(matched),
        "game_thread_finalization_ns": LIFE["distribution"](cpu_reserve) if cpu_reserve else {},
        "worker_drain_and_close_ns": LIFE["distribution"](worker_drain) if worker_drain else {},
        "simultaneous_cpu_gpu_bounds": bounds_between_swaps(frames, buffers, activity, witness, set(matched)),
    }


def summarize(root, legacy_pid):
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    output = root / "deferred-swap-5k"
    artifacts = json.loads((output / "artifact-sha256.json").read_text())
    if any(artifacts[key] != baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("The comparison used a different original runtime")
    modes = (0, 1, 1, 0)
    captures = []
    cases = []
    for index, mode in enumerate(modes, 1):
        case = root / f"native-5k-deferred-swap-5k-{index}-{mode}"
        report = VERIFY["verify_renderer_mode"](case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0)
        verify_policy(case, mode, 0)
        captures.append({"mode": mode, "gpu_window": report["verified_gpu_window"], "cast_rows": report["verified_cast_rows"],
                         "world_readback_sha256": report["world_readback_sha256"]})
        cases.append(case)

    result = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_settings": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "renderer_validation": verify_tests(output),
        "diagnostics": {
            mode: summarize_diagnostic(root / f"native-5k-deferred-swap-5k-{name}", mode, baseline, artifacts, legacy_pid)
            for mode, name in enumerate(("reference", "diagnostic"))
        },
        "runs_in_capture_order": captures,
        "medians_by_mode": {
            mode: {metric: median(run["gpu_window"][metric] for run in captures if run["mode"] == mode) for metric in METRICS}
            for mode in (0, 1)
        },
        "paired_enabled_minus_disabled": [
            {metric: captures[enabled]["gpu_window"][metric] - captures[disabled]["gpu_window"][metric] for metric in METRICS}
            for disabled, enabled in ((0, 1), (3, 2))
        ],
    }
    if all((case / "gpu-intervals.xml").is_file() for case in cases[2:]):
        read_gpu = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
        result["post_window_gpu_profiles"] = {
            run["mode"]: read_gpu(case, run["gpu_window"], legacy_pid)
            for case, run in zip(cases[2:], captures[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.root, args.legacy_pid), indent=2))
