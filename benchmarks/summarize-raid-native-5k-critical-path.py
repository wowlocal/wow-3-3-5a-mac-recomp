"""Measure the 5K raid pipeline on one clock and bound its steady-state throughput."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path
from runpy import run_path
from statistics import mean

from metal_submission_log import interval_coverage

HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-profile.py"))
SYSTEM = PROFILE["METAL"]["SYSTEM"]
LIFE = SYSTEM["LIFECYCLE"]
CPU = PROFILE["CPU"]
ALIGN = run_path(str(HERE / "summarize-metal-frame-capture.py"))["align_capture_stages"]
NS_PER_SECOND = 1_000_000_000


def merged(spans):
    output = []
    for first, last in sorted(spans):
        if output and first <= output[-1][1]:
            output[-1] = output[-1][0], max(last, output[-1][1])
        else:
            output.append((first, last))
    return output


def intersect(left, right):
    spans = []
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i]
        c, d = right[j]
        if max(a, c) < min(b, d):
            spans.append((max(a, c), min(b, d)))
        i += b <= d
        j += d <= b
    return spans


def has_endpoint(ends, tick, tolerance):
    i = bisect_left(ends, tick)
    return any(abs(end - tick) <= tolerance for end in ends[max(0, i - 1):i + 1])


def complete_bands(frames, ends, states, trace_begin, trace_end, offset, tolerance):
    covered = interval_coverage(span for state in states.values() for span in state)
    bands = []
    band = []
    for frame in frames:
        end = frame.final.end - offset
        if not trace_begin <= frame.final.end <= trace_end or not has_endpoint(ends, end, tolerance):
            if len(band) >= 2:
                bands.append(band)
            band = []
            continue
        if band:
            last = band[-1]
            begin = last.final.end - offset
            if frame.sequence != last.sequence + 1 or covered(begin, end) != end - begin:
                if len(band) >= 2:
                    bands.append(band)
                band = []
        band.append(frame)
    if len(band) >= 2:
        bands.append(band)
    return bands


def stack_attribution(path, pid, begin, end, gpu):
    starts = [start for start, _ in gpu]
    grouped = defaultdict(Counter)
    columns = {"time", "thread", "thread-state", "weight", "stack"}
    for row in CPU["read_table"](path, "time-profile", columns):
        if not CPU["is_main_thread"](row["thread"][0], pid) or row["thread-state"][1] != "Running" or not row["stack"]:
            continue
        stamp = int(row["time"][1])
        if not begin <= stamp < end:
            continue
        i = bisect_right(starts, stamp) - 1
        phase = "gpu_active" if i >= 0 and stamp < gpu[i][1] else "client_gpu_inactive"
        _, function, image = row["stack"][0]
        if not image and any(im == "ocerz" and fn in ("vm_call_core", "ocerz_jit_step") for _, fn, im in row["stack"][1:]):
            kind = "unresolved_under_guest_vm"
        else:
            kind = image or "unattributed"
        grouped[phase][kind] += int(row["weight"][1])
    return {phase: dict(weights.most_common()) for phase, weights in grouped.items()}


def throughput_limits(metrics, stacks):
    cpu = metrics["main_thread_running_ns"]["mean"]
    gpu = metrics["client_gpu_active_ns"]["mean"]
    union = metrics["completion_gap_ns"]["mean"] - metrics["neither_running_ns"]["mean"]
    result = {
        "observed_fps": NS_PER_SECOND / metrics["completion_gap_ns"]["mean"],
        "remove_all_client_gpu_service_fps_upper_bound": NS_PER_SECOND / cpu,
        "remove_all_main_thread_service_fps_upper_bound": NS_PER_SECOND / gpu,
        "perfect_overlap_and_no_wait_fps_upper_bound": NS_PER_SECOND / max(cpu, gpu),
        "remove_neither_active_time_keep_observed_overlap_fps": NS_PER_SECOND / union,
    }
    total = sum(sum(weights.values()) for weights in stacks.values())
    if total:
        guest = sum(weights.get("unresolved_under_guest_vm", 0) for weights in stacks.values()) / total
        result["unresolved_guest_vm_running_share_sampled"] = guest
        result["remove_sampled_guest_vm_work_ideal_fps_upper_bound"] = NS_PER_SECOND / max(cpu * (1 - guest), gpu)
    return result


def analyze_trace(case, label, fixture, witness, earlier_pid):
    window = fixture["verified_gpu_window"]
    pid = window["pid"]
    trace_begin, trace_end = witness["begin_uptime_ns"], witness["end_uptime_ns"]
    if (witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or witness["requested_seconds"] != 6 or not trace_begin < trace_end):
        raise ValueError("The recorder did not complete on the verified native client")

    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    submissions = streams[frames[0].final.stream]
    buffers, activity, counts = SYSTEM["gpu_activity"](case / f"{label}-gpu.xml", pid, earlier_pid, True)
    if counts.get("legacy"):
        raise ValueError("Earlier trial GPU work overlapped the trace")
    outputs = [frame.final.end for frame in frames if trace_begin <= frame.final.end <= trace_end]
    offset, tolerance, alignment = ALIGN(buffers, outputs)
    ends = sorted(max(end for _, end, _, _ in rows) for rows in buffers.values())
    states = SYSTEM["main_thread_activity"](case / f"{label}-threads.xml", pid)
    bands = complete_bands(frames, ends, states, trace_begin, trace_end, offset, tolerance)
    best = max(bands, key=len, default=[])
    if len(best) < 100:
        raise ValueError(f"Only {len(best)} consecutive GPU outputs with complete scheduler and endpoint data")

    active = merged(activity["client"])
    running = merged(states["Running"])
    overlap = intersect(running, active)
    possible_pending = merged((row.submit - offset, row.end - offset) for row in submissions)
    started_pending = merged((row.start - offset, row.end - offset) for row in submissions)
    covered = {
        "main_thread_running_ns": interval_coverage(running),
        "client_gpu_active_ns": interval_coverage(active),
        "main_and_gpu_overlap_ns": interval_coverage(overlap),
        "client_fragment_active_ns": interval_coverage(activity["Fragment"]),
        "client_vertex_active_ns": interval_coverage(activity["Vertex"]),
        "windowserver_active_ns": interval_coverage(activity["windowserver"]),
        "possible_render_pending_ns": interval_coverage(possible_pending),
        "possible_pending_while_client_gpu_active_ns": interval_coverage(intersect(possible_pending, active)),
        "started_render_buffer_span_ns": interval_coverage(started_pending),
        "started_buffer_while_client_gpu_active_ns": interval_coverage(intersect(started_pending, active)),
    }
    cpu_states = {state: interval_coverage(intervals) for state, intervals in states.items()}
    samples = []
    for before, after in zip(best, best[1:]):
        begin, end = before.final.end - offset, after.final.end - offset
        wall = end - begin
        metrics = {name: measure(begin, end) for name, measure in covered.items()}
        cpu, gpu, both = (metrics[name] for name in ("main_thread_running_ns", "client_gpu_active_ns", "main_and_gpu_overlap_ns"))
        state = {name: measure(begin, end) for name, measure in cpu_states.items()}
        if sum(state.values()) != wall:
            raise ValueError("The main-thread state intervals overlap or leave a gap")
        idle_possible = metrics["possible_render_pending_ns"] - metrics["possible_pending_while_client_gpu_active_ns"]
        idle_started = metrics["started_render_buffer_span_ns"] - metrics["started_buffer_while_client_gpu_active_ns"]
        metrics.update(
            completion_gap_ns=wall, main_only_ns=cpu - both, gpu_only_ns=gpu - both,
            neither_running_ns=wall - cpu - gpu + both, main_not_running_ns=wall - cpu,
            gpu_gap_without_logged_render_pending_ns=wall - gpu - idle_possible,
            gpu_gap_with_possible_render_pending_ns=idle_possible,
            gpu_gap_with_started_buffer_ns=idle_started,
        )
        if min(metrics.values()) < 0 or idle_started > idle_possible:
            raise ValueError("The overlap breakdown does not partition the completion gap")
        samples.append((metrics, state))

    metrics = {key: LIFE["distribution"]([row[key] for row, _ in samples]) for key in samples[0][0]}
    states_summary = {state: LIFE["distribution"]([row[state] for _, row in samples]) for state in cpu_states}
    outliers = [row for row, _ in samples if row["completion_gap_ns"] >= metrics["completion_gap_ns"]["p99"]]
    profile_path = case / f"{label}-stacks.xml"
    stacks = stack_attribution(profile_path, pid, best[0].final.end - offset, best[-1].final.end - offset, active) if profile_path.is_file() else {}
    return {
        "clock_alignment": {**alignment, "offset_ns": offset},
        "matched_continuous_first_output": best[0].sequence,
        "matched_continuous_last_output": best[-1].sequence,
        "consecutive_verified_gpu_completions": len(best),
        "active_gpu_rows": counts,
        "completion_gap_phase_distributions_ns": metrics,
        "main_thread_states_ns": states_summary,
        "p99_tail_gap_count": len(outliers),
        "p99_tail_phase_means_ns": {key: mean(row[key] for row in outliers) for key in metrics},
        "cpu_stacks_sampled_by_gpu_activity_ns": stacks,
        "optimistic_fps_limits_fixed_workload": throughput_limits(metrics, stacks),
    }


def clocked_overlap(case, primary_gpu, fixture, earlier_pid):
    """Bound the simultaneous work from CPU clocks and GPU intervals on the swap clock."""
    window = fixture["verified_gpu_window"]
    pid = window["pid"]
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, has_cpu = LIFE["read_frames"](case, window, by_end, False)
    if not has_cpu:
        raise ValueError("The swap log lacks calling-thread CPU clocks")
    witness = json.loads((case / "trace-witness.json").read_text()).get("joint")
    submissions = streams[frames[0].final.stream]
    envelope = [(row.start, row.end) for row in submissions]
    selected = frames
    shader_coverage = None
    alignment = None
    source = "render_command_buffer_envelope"
    joint_path = case / "joint-gpu.xml"
    if (witness and not witness["returncode"] and witness["trace_exists"]
            and witness["attach_pid"] == pid and joint_path.is_file()):
        buffers, gpu, counts = SYSTEM["gpu_activity"](joint_path, pid, earlier_pid, True)
        if counts.get("legacy"):
            raise ValueError("Earlier GPU work overlapped the clocked trace")
        lo, hi = witness["begin_uptime_ns"], witness["end_uptime_ns"]
        try:
            offset, tolerance, aligned = ALIGN(buffers, [f.final.end for f in frames if lo <= f.final.end <= hi])
        except ValueError:
            offset = None
        if offset is not None:
            ends = sorted(max(end for _, end, _, _ in rows) for rows in buffers.values())
            spans = [(start + offset, end + offset) for start, end in gpu["client"]]
            low, high = min(a for a, _ in spans), max(b for _, b in spans)
            band = []
            for frame in frames:
                valid = (low <= frame.entry <= high and lo <= frame.final.end <= hi
                         and has_endpoint(ends, frame.final.end - offset, tolerance))
                if not valid or (band and band[-1].sequence + 1 != frame.sequence):
                    band = []
                if valid:
                    band.append(frame)
                    if len(band) >= 100 and (selected is frames or len(band) > len(selected)):
                        selected = band.copy()
            if selected is not frames:
                shader_coverage = interval_coverage(spans)
                source = "simultaneous_metal_stage_activity"
                alignment = {**aligned, "offset_ns": offset}

    cover_envelope = interval_coverage(envelope)
    cover_pending = interval_coverage((row.submit, row.end) for row in submissions)
    metrics = []
    for prior, current in zip(selected, selected[1:]):
        begin, end = prior.entry, current.entry
        wall, cpu = end - begin, current.cpu - prior.cpu
        if not wall > 0 or not 0 <= cpu <= wall + 1_000:
            raise ValueError("Calling-thread CPU time exceeds its swap interval")
        cpu = min(cpu, wall)
        gpu_envelope = cover_envelope(begin, end)
        outstanding = cover_pending(begin, end)
        if outstanding < gpu_envelope:
            raise ValueError("A render GPU interval precedes its logged submission")
        gpu = shader_coverage(begin, end) if shader_coverage else gpu_envelope
        lower, upper = max(0, cpu + gpu - wall), min(cpu, gpu)
        metrics.append({
            "swap_interval_ns": wall, "main_thread_running_ns": cpu, "main_thread_not_running_ns": wall - cpu,
            "gpu_active_or_envelope_ns": gpu, "render_gpu_envelope_ns": gpu_envelope,
            "cpu_gpu_overlap_lower_bound_ns": lower, "cpu_gpu_overlap_upper_bound_ns": upper,
            "main_only_lower_bound_ns": cpu - upper, "main_only_upper_bound_ns": cpu - lower,
            "neither_active_lower_bound_ns": wall - cpu - gpu + lower,
            "neither_active_upper_bound_ns": wall - cpu - gpu + upper,
            "without_logged_render_pending_ns": wall - outstanding,
            "outside_gpu_envelope_with_logged_render_pending_ns": outstanding - gpu_envelope,
        })
    stats = {key: LIFE["distribution"]([row[key] for row in metrics]) for key in metrics[0]}
    cpu = stats["main_thread_running_ns"]["mean"]
    gpu = (stats["gpu_active_or_envelope_ns"]["mean"] if shader_coverage else
           primary_gpu["metrics"]["client_gpu_active_ns"]["mean"])
    everything_idle_max = stats["neither_active_upper_bound_ns"]["mean"]
    every_cpu_wait = stats["main_thread_not_running_ns"]["mean"]
    swap_wall = stats["swap_interval_ns"]["mean"]
    return {
        "gpu_interval_source": source, "alignment": alignment,
        "consecutive_swap_outputs": len(selected), "phase_distributions_ns": stats,
        "p99_swap_tail_phase_means_ns": {
            key: mean(row[key] for row in metrics if row["swap_interval_ns"] >= stats["swap_interval_ns"]["p99"])
            for key in stats
        },
        "optimistic_fps_limits_fixed_workload": {
            "observed_swap_fps": NS_PER_SECOND / swap_wall,
            "remove_all_client_gpu_service_fps_upper_bound": NS_PER_SECOND / cpu,
            "remove_all_main_thread_service_fps_upper_bound": NS_PER_SECOND / gpu,
            "perfect_overlap_and_no_wait_fps_upper_bound": NS_PER_SECOND / max(cpu, gpu),
            "remove_all_main_thread_nonrunning_time_serial_optimistic_fps": NS_PER_SECOND / (swap_wall - every_cpu_wait),
            "remove_maximum_neither_active_time_at_observed_overlap_fps": NS_PER_SECOND / (swap_wall - everything_idle_max) if shader_coverage else None,
        },
    }


def summarize(case, legacy_pid, clock_case, joint_case, initial_case):
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    reference = json.loads((HERE / "results/raid-native-5k-bounds-inline-ab.json").read_text())["restored_reference_artifact_sha256"]
    fixture = PROFILE["VERIFY"]["verify"](case, case / "graphics-settings.lua", measurement_seconds=55)
    if (fixture["graphics"]["issues"] or fixture["graphics"]["actual"] != baseline["graphics"]["actual"]
            or fixture["artifact_sha256"] != reference):
        raise ValueError("The trace did not use the verified native 5K maximum-quality reference")
    witnesses = json.loads((case / "trace-witness.json").read_text())
    traces, rejected = {}, {}
    for label in (key for key in ("combined", "gpu") if key in witnesses):
        try:
            traces[label] = analyze_trace(case, label, fixture, witnesses[label], legacy_pid)
        except (OSError, ValueError) as error:
            rejected[label] = str(error)
    primary_gpu = PROFILE["METAL"]["summarize_capture"](case, False, legacy_pid, include_worker_phases=False)
    primary_cpu = PROFILE["cpu_profile"](case / "gpu-stacks.xml", fixture["verified_gpu_window"]["pid"])
    clock = PROFILE["VERIFY"]["verify"](clock_case, clock_case / "graphics-settings.lua", measurement_seconds=40)
    known_clock = json.loads((HERE / "results/raid-native-5k-deferred-swap-ab.json").read_text())["artifact_sha256"]
    if (clock["graphics"]["issues"] or clock["graphics"]["actual"] != baseline["graphics"]["actual"]
            or clock["artifact_sha256"] != known_clock
            or (clock_case / "deferred-swap-mode.txt").read_text().split() != ["0", "1"]):
        raise ValueError("The instrumented swap clock run changed graphics or the normal resolve path")
    clock_witnesses = json.loads((clock_case / "trace-witness.json").read_text())
    if "joint" in clock_witnesses:
        try:
            traces["clocked_joint"] = analyze_trace(clock_case, "joint", clock, clock_witnesses["joint"], legacy_pid)
        except (OSError, ValueError) as error:
            rejected["clocked_joint"] = str(error)
    if joint_case is not None:
        joint_fixture = PROFILE["VERIFY"]["verify"](joint_case, joint_case / "graphics-settings.lua", measurement_seconds=40)
        joint_witness = json.loads((joint_case / "trace-witness.json").read_text())["joint"]
        if joint_fixture["graphics"]["issues"] or joint_fixture["graphics"]["actual"] != baseline["graphics"]["actual"] or joint_fixture["artifact_sha256"] != known_clock:
            raise ValueError("The joint trace retry differs from the clocked fixture")
        try:
            traces["clocked_joint_retry"] = analyze_trace(joint_case, "joint", joint_fixture, joint_witness, legacy_pid)
        except (OSError, ValueError) as error:
            rejected["clocked_joint_retry"] = str(error)
        clock_witnesses["joint_retry"] = joint_witness
    initial_attempt = None
    if initial_case is not None:
        initial = PROFILE["VERIFY"]["verify"](initial_case, initial_case / "graphics-settings.lua", measurement_seconds=55)
        if initial["graphics"]["issues"] or initial["graphics"]["actual"] != baseline["graphics"]["actual"] or initial["artifact_sha256"] != reference:
            raise ValueError("The initial capture attempt differs from the 5K fixture")
        initial_attempt = json.loads((initial_case / "trace-witness.json").read_text())
        initial_attempt = {key: value for key, value in initial_attempt.items() if value["returncode"]}
    overlap = clocked_overlap(clock_case, primary_gpu, clock, legacy_pid)
    cpu_mean = overlap["phase_distributions_ns"]["main_thread_running_ns"]["mean"]
    shader_mean = primary_gpu["metrics"]["client_gpu_active_ns"]["mean"]
    guest_share = (primary_cpu["unresolved_main_running_leaves_with_guest_vm_caller_ns"] /
                   primary_cpu["main_sample_weight_ns_by_state"]["Running"])
    overlap["cross_capture_guest_vm_cost_model"] = {
        "sampled_cpu_share_unresolved_under_guest_vm": guest_share,
        "projected_guest_vm_ms_per_swap": cpu_mean * guest_share / 1e6,
        "ideal_fps_ceiling_if_that_whole_share_disappeared": NS_PER_SECOND / max(cpu_mean * (1 - guest_share), shader_mean),
    }
    return {
        "verified_fixture": fixture, "trace_witnesses": witnesses,
        "initial_recording_failures": initial_attempt,
        "joint_traces": traces, "rejected_joint_traces": rejected,
        "primary_metal_trace": primary_gpu, "time_profiler_in_primary_trace": primary_cpu,
        "clocked_fixture": clock, "clocked_trace_witnesses": clock_witnesses,
        "clocked_overlap": overlap,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--clocked", type=Path, required=True)
    parser.add_argument("--joint-check", type=Path)
    parser.add_argument("--initial-attempt", type=Path)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.legacy_pid, args.clocked, args.joint_check, args.initial_attempt), indent=2))
