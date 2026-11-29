"""Attribute guest CPU samples to measured late 5K raid producer intervals."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median
from typing import NamedTuple


HERE = Path(__file__).resolve().parent
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
MIXED = run_path(str(HERE / "summarize-raid-guest-native-stacks.py"))
GUEST = MIXED["GUEST"]
ROOTS = (0x73F8E0, 0x97DBC0)
FRAME_PREPARATION = 0x61C110
HOT_THREAD = re.compile(r"GUESTPROF\[(\d+)\] next period samples only thread (0x[0-9a-f]+)")
VIEWPORT = "native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1"


class Interval(NamedTuple):
    sequence: int
    wall: int
    cpu: int
    gpu_gap: int
    draw_signature: tuple
    submit_components: dict
    samples: list


def load(path):
    return json.loads(path.read_text())


def collect(case, window):
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, cpu_clock = LIFE["read_frames"](case, window, by_end, False)
    if not cpu_clock:
        raise ValueError("The profile needs calling-thread clocks on the measured swap stream")
    submissions = streams[frames[0].final.stream]
    serials = [row.serial for row in submissions]
    _, first_probe_tick, last_probe_tick = GUEST["read_stack_window_bounds"](case)
    timed = MIXED["read_timestamped_samples"](case)
    times = [tick for tick, _ in timed]
    intervals = []
    for previous, current in zip(frames, frames[1:]):
        if previous.entry < first_probe_tick or current.entry > last_probe_tick:
            continue
        begin = bisect_right(serials, previous.final.serial)
        end = bisect_right(serials, current.final.serial)
        signature = tuple(row.draws for row in submissions[begin:end])
        if not signature or sum(signature) != current.draws:
            raise ValueError("The native draw batches do not match the GPU-completed output")
        lo, hi = bisect_left(times, previous.entry), bisect_left(times, current.entry)
        wall = current.entry - previous.entry
        cpu = current.cpu - previous.cpu
        gpu_gap = current.final.end - previous.final.end
        if min(wall, cpu, gpu_gap) <= 0 or hi <= lo:
            raise ValueError("A fully mapped swap interval lacks CPU work or timed guest samples")
        first, last = previous.final, current.final
        components = {
            "recorded_final_submit_interval_ns": last.submit - first.submit,
            "final_queue_delay_change_ns": (last.start - last.submit) - (first.start - first.submit),
            "final_gpu_span_change_ns": (last.end - last.start) - (first.end - first.start),
        }
        if sum(components.values()) != gpu_gap:
            raise ValueError("The renderer timestamps do not balance the GPU-completion interval")
        intervals.append(Interval(current.sequence, wall, cpu, gpu_gap, signature, components,
                                  [row for _, row in timed[lo:hi]]))
    if not intervals or intervals[-1].sequence - intervals[0].sequence + 1 != len(intervals):
        raise ValueError("Expected one consecutive CPU sampling band")
    return intervals


def workload_controls(regular, late):
    indexed = defaultdict(list)
    for interval in regular:
        indexed[interval.draw_signature].append(interval)
    selected = {}
    paired = []
    for interval in late:
        candidates = indexed[interval.draw_signature]
        if not candidates:
            continue
        # Prefer comparable work close in time to the late interval.
        closest = min(candidates, key=lambda choice: abs(choice.sequence - interval.sequence))
        paired.append((interval, closest))
        selected[closest.sequence] = closest
    return paired, list(selected.values())


def profile(intervals, ranges, calls):
    items = [sample for interval in intervals for sample in interval.samples]
    weights = Counter()
    for sample in items:
        if sample.leaf:
            weights[sample.leaf] += sample.weight
    stack = GUEST["summarize_stack_samples"](
        [(sample.weight, sample.leaf, sample.returns) for sample in items], ranges, calls, ROOTS)
    accounted = GUEST["attribute_weights"](weights, ranges)
    frames = len(intervals)
    result = {
        "intervals": frames,
        "calling_thread_wall_ns": LIFE["distribution"]([row.wall for row in intervals]),
        "calling_thread_cpu_ns": LIFE["distribution"]([row.cpu for row in intervals]),
        "gpu_completion_gap_ns": LIFE["distribution"]([row.gpu_gap for row in intervals]),
        "gpu_completion_gap_components_ns": {
            key: LIFE["distribution"]([row.submit_components[key] for row in intervals])
            for key in intervals[0].submit_components
        },
        "sample_weight_usec_per_interval": stack["total_cpu_usec"] / frames,
        "translated_weight_usec_per_interval": stack["translated_cpu_usec"] / frames,
        "hottest_exclusive_i386_ranges": [
            {"start": hex(start), "end": hex(end), "weight_usec": weight, "weight_usec_per_interval": weight / frames}
            for (start, end), weight in accounted.most_common(16)
        ],
        "validated_guest_call_tree": stack,
    }
    return result


def cohort(intervals, field, ranges, calls):
    values = [getattr(row, field) for row in intervals]
    distribution = LIFE["distribution"](values)
    cutoff = distribution["p99"]
    late = [row for row in intervals if getattr(row, field) >= cutoff]
    regular = [row for row in intervals if getattr(row, field) <= distribution["median"]]
    pairs, controls = workload_controls(regular, late)
    result = {
        "p99_threshold_ns": cutoff, "tail": profile(late, ranges, calls),
        "ordinary": profile(regular, ranges, calls),
        "exact_draw_split_pairs": len(pairs),
        "exact_draw_split_controls": len(controls),
    }
    if pairs:
        result["paired_median_cpu_increase_ns"] = median(a.cpu - b.cpu for a, b in pairs)
        result["paired_median_wall_increase_ns"] = median(a.wall - b.wall for a, b in pairs)
        result["paired_median_component_change_ns"] = {
            key: median(a.submit_components[key] - b.submit_components[key] for a, b in pairs)
            for key in pairs[0][0].submit_components
        }
        result["paired_max_sequence_distance"] = max(abs(a.sequence - b.sequence) for a, b in pairs)
        result["matched_tail"] = profile([row for row, _ in pairs], ranges, calls)
        result["matched_controls"] = profile(controls, ranges, calls)
    return result


def translation_budget(intervals, ranges, calls):
    starts = [start for start, _ in ranges]

    def entry(pc):
        i = bisect_right(starts, pc) - 1
        return starts[i] if i >= 0 and pc < ranges[i][1] else None

    translated = [sample for interval in intervals for sample in interval.samples if sample.leaf]
    words = MIXED["host_instructions"]({sample.host_instruction for sample in translated})
    weights = defaultdict(Counter)
    for sample in translated:
        op, args = words[sample.host_instruction]
        groups = ["all_translated"]
        trail = {entry(sample.leaf)}
        for address in sample.returns:
            call = calls.get(address)
            if call is None:
                break
            trail.add(entry(call))
        if FRAME_PREPARATION in trail:
            groups.append("frame_preparation")
        for label in groups:
            weights[label]["translated"] += sample.weight
            if MIXED["CPU_STATE_MEMORY"].search(args):
                weights[label]["direct_cpu_state_access"] += sample.weight
            if op in ("b", "bl", "br", "blr", "ret", "cbz", "cbnz", "tbz", "tbnz") or op.startswith("b."):
                weights[label]["control_transfer"] += sample.weight
    return {group: {kind: amount / len(intervals) for kind, amount in values.items()}
            for group, values in weights.items()}


def report(case, binary):
    fixture = load(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    if (window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4
            or fixture["verified_cast_rows"] != 26):
        raise ValueError("Expected the original native 5K raid")
    if fixture["graphics"]["issues"] or (case / "deferred-swap-mode.txt").read_text().split() != ["0", "1"]:
        raise ValueError("The original swap or graphics policy differs")
    expected = load(HERE / "results/raid-native-5k-guest-profile.json")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != expected["guest_image_sha256"]:
        raise ValueError("The sampled original i386 executable differs")
    actual = fixture["artifact_sha256"]
    if any(actual[k] != expected["artifact_sha256"][k] for k in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("A different profiled runtime produced the guest samples")
    log = (case / "client.log").read_text()
    threads = HOT_THREAD.findall(log[log.index(VIEWPORT):])
    if len(threads) < 4 or len(set(threads)) != 1 or int(threads[0][0]) != window["pid"]:
        raise ValueError("The profiler moved off the observed game thread during the raid")
    intervals = collect(case, window)
    ranges = GUEST["read_unwind_ranges"](binary)
    returns = {address for interval in intervals for sample in interval.samples for address in sample.returns}
    calls = GUEST["find_i386_call_sites"](binary, returns)
    return {
        "viewport": fixture["viewport"], "msaa": fixture["multisample_count"], "cast_rows": fixture["verified_cast_rows"],
        "artifact_sha256": actual, "verified_gpu_window": window,
        "first_cpu_associated_output": intervals[0].sequence, "last_cpu_associated_output": intervals[-1].sequence,
        "consecutive_cpu_intervals": len(intervals),
        "all_calling_thread_cpu_ns": LIFE["distribution"]([row.cpu for row in intervals]),
        "all_calling_thread_wall_ns": LIFE["distribution"]([row.wall for row in intervals]),
        "sampled_translation_budget_usec_per_interval": translation_budget(intervals, ranges, calls),
        "slow_cpu_producer_intervals": cohort(intervals, "wall", ranges, calls),
        "slow_gpu_output_gaps": cohort(intervals, "gpu_gap", ranges, calls),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("capture", type=Path)
    p.add_argument("original_i386_image", type=Path)
    args = p.parse_args()
    print(json.dumps(report(args.capture, args.original_i386_image), indent=2))
