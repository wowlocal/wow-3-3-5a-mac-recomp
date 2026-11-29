"""Partition the game's running CPU time inside verified native 5K output intervals."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from runpy import run_path
from statistics import median


HERE = Path(__file__).resolve().parent
GAPS = run_path(str(HERE / "analyze-native-5k-commit-gaps.py"))
CRITICAL = GAPS["CRITICAL"]
CPU = CRITICAL["CPU"]
LIFE, LOAD = GAPS["LIFE"], GAPS["load"]
RUNNING = ("ocerz", "libwinemetalgl.dylib")
GUEST_TAIL = run_path(str(HERE / "analyze-native-5k-guest-tail.py"))
PREPARATION_CALL = 0x6227C5
FRAME_OUTER = {0x622650, 0x80BF10}


def fixture(case, template):
    common = LOAD(case / "verified-fixture.json")
    witness = LOAD(case / "trace-witness.json")
    window = common["verified_gpu_window"]
    reference = LOAD(HERE / "results/raid-native-5k-resolve-handoff.json")["live_handoff"]["live_activation"]["verified_fixture"]
    if (window["window_size"] != [5120, 2880] or common["multisample_count"] != 4
            or common["verified_cast_rows"] != 26 or common["graphics"]["issues"]
            or window["missing_sequences"] or common["artifact_sha256"] != reference["artifact_sha256"]
            or common["graphics"]["actual"] != reference["graphics"]["actual"]
            or witness["attach_pid"] != window["pid"] or witness["returncode"]
            or not witness["trace_exists"] or witness["template"] != template
            or LOAD(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}
            or (case / "resolve-handoff-mode.txt").read_text().split() != ["1", "0"]):
        raise ValueError("Expected the current verified native 5K raid and copy-free renderer")
    return common, witness


def owner(stack):
    _, leaf, image = stack[0]
    if not image and any(binary == "ocerz" and name in ("vm_call_core", "ocerz_jit_step") for _, name, binary in stack[1:]):
        return "translated_guest"
    calls = {name for _, name, binary in stack if name and binary in RUNNING}
    if any(name.startswith(("sp_glMapBuffer", "sp_glUnmapBuffer")) for name in calls):
        return "map_buffer_bridge"
    if any(name.startswith(("wmgl::DrawState::draw", "wmgl::DrawState::issue(",
                            "e_glDraw", "sp_glDraw")) for name in calls):
        return "draw_submission"
    if any(binary == "libwinemetalgl.dylib" for _, _, binary in stack):
        return "other_renderer"
    if image == "ocerz" or any(binary == "ocerz" for _, _, binary in stack):
        return "other_runtime"
    return image or leaf or "unresolved"


def running_samples(path, pid):
    groups, threads = [], Counter()
    columns = {"time", "thread", "thread-state", "weight", "stack"}
    for row in CPU["read_table"](path, "time-profile", columns):
        thread = row["thread"][0]
        if not CPU["is_main_thread"](thread, pid) or row["thread-state"][1] != "Running" or not row["stack"]:
            continue
        stack = row["stack"]
        category = owner(stack)
        _, symbol, binary = stack[0]
        weight = int(row["weight"][1])
        groups.append((int(row["time"][1]), weight, category, binary or "", symbol or ""))
        threads[thread] += weight
    if len(threads) != 1 or not groups:
        raise ValueError("The recorded running stacks lack one verified game thread")
    return sorted(groups)


def summarize_metal(case, legacy_pid):
    verified, witness = fixture(case, "Metal System Trace")
    window = verified["verified_gpu_window"]
    pid = window["pid"]
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, clocked = LIFE["read_frames"](case, window, by_end, False)
    if not clocked:
        raise ValueError("The CPU clocks were not logged at the original swap boundary")
    stream = streams[frames[0].final.stream]
    serials = [row.serial for row in stream]
    buffers, _, counts = GAPS["SYSTEM"]["gpu_activity"](case / "gpu-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("Earlier client work overlapped the trace")
    offset, tolerance, clock_alignment = GAPS["align_dense"](buffers, stream, witness["begin_uptime_ns"], witness["end_uptime_ns"])
    commits = GAPS["read_commits"](case / "gpu-commits.xml", pid)
    renders = GAPS["match_renders"](stream, buffers, commits, offset, tolerance)
    samples = running_samples(case / "stacks.xml", pid)
    sample_times = [row[0] for row in samples]
    records = []
    exclusive = Counter()
    leaves = Counter()
    for band in GAPS["complete_gap_bands"](frames, stream, renders):
        for before, after, _ in band:
            begin, end = before.entry - offset, after.entry - offset
            if begin < sample_times[0] or end > sample_times[-1]:
                continue
            first, last = bisect_left(sample_times, begin), bisect_left(sample_times, end)
            weights = Counter()
            for _, ns, category, image, symbol in samples[first:last]:
                weights[category] += ns
                if category != "translated_guest":
                    leaves[(category, image, symbol)] += ns
            exclusive.update(weights)
            draw_signature = tuple(row.draws for row in stream[
                bisect_right(serials, before.final.serial):bisect_right(serials, after.final.serial)
            ])
            cpu = after.cpu - before.cpu
            if cpu <= 0 or not weights:
                raise ValueError("An aligned game-thread interval has no running samples or CPU time")
            records.append((after.sequence, cpu, end - begin, draw_signature, weights))
    if not records:
        raise ValueError("No actual frame intervals join the native running sample stream")
    cpu_stats = LIFE["distribution"]([row[1] for row in records])
    ordinary = defaultdict(list)
    for row in records:
        if row[1] <= cpu_stats["median"]:
            ordinary[row[3]].append(row)
    pairs = [(row, min(ordinary[row[3]], key=lambda other: abs(row[0]-other[0])))
             for row in records if row[1] >= cpu_stats["p99"] and ordinary[row[3]]]
    delay = {}
    if pairs:
        delay = {
            "draw_split_matched_cpu_p99_pairs": len(pairs),
            "paired_median_cpu_increase_ns": median(a[1] - b[1] for a, b in pairs),
            "paired_median_wall_increase_ns": median(a[2] - b[2] for a, b in pairs),
            "paired_category_sample_weight_change_ns": {
                key: median(a[4][key]-b[4][key] for a, b in pairs) for key in exclusive
            },
        }
    return {"verified_fixture": verified, "clock_alignment": clock_alignment,
            "joined_cpu_intervals": len(records), "cpu_swap_intervals_ns": cpu_stats,
            "wall_swap_intervals_ns": LIFE["distribution"]([row[2] for row in records]),
            "sampled_cpu_ns_per_output": sum(exclusive.values()) / len(records),
            "exclusive_cpu_ns_per_output": {key: ns / len(records) for key, ns in exclusive.most_common()},
            "highest_nontranslated_leaves": [
                {"category": key[0], "image": key[1], "symbol": key[2], "weight_ns_per_output": weight / len(records)}
                for key, weight in leaves.most_common(45)
            ], "matched_late_cpu_intervals": delay}


def summarize_counters(case, mode):
    verified, _ = fixture(case, "CPU Counters")
    pid = verified["verified_gpu_window"]["pid"]
    if mode != "bottlenecks":
        options = LOAD(case / "recording-options.json")["CPU Counters"]
        if options["selectedCountingMode"] != {"analysisMode": "bottleneck", "countingMode": mode}:
            raise ValueError("The detailed counter mode differs from the captured recording")
    counters = CPU["summarize_counters"](case / "thread-metrics.xml", pid, mode)
    scheduling = CPU["summarize_states"](case / "thread-state.xml", pid)
    return {"verified_fixture": verified, "counters": counters, "scheduling": scheduling}


def outside_preparation(case, binary):
    # This comparison uses the earlier guest sampler. Native symbol sampling in
    # Instruments cannot identify guest i386 call sites.
    capture = LOAD(case / "verified-fixture.json")
    published = LOAD(HERE / "results/raid-native-5k-live-tail-attribution.json")["linked_cpu_and_guest_profile"]
    original = LOAD(HERE / "results/raid-native-5k-guest-profile.json")
    if (capture["artifact_sha256"] != published["artifact_sha256"]
            or capture["verified_gpu_window"] != published["verified_gpu_window"]
            or capture["graphics"]["issues"] or capture["verified_cast_rows"] != 26
            or hashlib.sha256(binary.read_bytes()).hexdigest() != original["guest_image_sha256"]):
        raise ValueError("The earlier guest stacks differ from the verified i386 fixture")
    rows = GUEST_TAIL["collect"](case, capture["verified_gpu_window"])
    guest = GUEST_TAIL["GUEST"]
    ranges = guest["read_unwind_ranges"](binary)
    starts = [start for start, _ in ranges]
    returns = {ret for row in rows for sample in row.samples for ret in sample.returns}
    calls = guest["find_i386_call_sites"](binary, returns)

    def entry(pc):
        index = bisect_right(starts, pc) - 1
        return starts[index] if index >= 0 and pc < ranges[index][1] else 0

    totals = Counter()
    outer_edges = Counter()
    for row in rows:
        for sample in row.samples:
            if not sample.leaf:
                continue
            stack = [(entry(sample.leaf), sample.leaf)]
            for address in sample.returns:
                if address not in calls:
                    break
                pc = calls[address]
                stack.append((entry(pc), pc))
            if any(start == GUEST_TAIL["FRAME_PREPARATION"] or pc == PREPARATION_CALL for start, pc in stack):
                totals["frame_preparation"] += sample.weight
                continue
            other = next(((start, pc) for start, pc in stack[1:] if start in FRAME_OUTER), None)
            if other:
                totals["other_edge_in_verified_outer_callers"] += sample.weight
                outer_edges[other] += sample.weight
            else:
                totals["unresolved_ancestry"] += sample.weight
    denominator = len(rows)
    return {"original_guest_sha256": original["guest_image_sha256"],
            "verified_gpu_window": capture["verified_gpu_window"],
            "joined_intervals": denominator,
            "translated_weight_ns_per_output": {key: count * 1000 / denominator for key, count in totals.items()},
            "highest_weight_nonpreparation_call_sites": [
                {"caller": hex(start), "call_site": hex(pc), "weight_ns_per_output": count * 1000 / denominator}
                for (start, pc), count in outer_edges.most_common(20)
            ]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metal_case", type=Path)
    parser.add_argument("--counters", type=Path, required=True)
    parser.add_argument("--processing", type=Path, required=True)
    parser.add_argument("--delivery", type=Path, required=True)
    parser.add_argument("--guest-profile", type=Path, required=True)
    parser.add_argument("--i386", type=Path, required=True)
    parser.add_argument("--tso-witness", type=Path, required=True)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    native = summarize_metal(args.metal_case, args.legacy_pid)
    counters = {mode: summarize_counters(case, mode) for mode, case in (
        ("bottlenecks", args.counters), ("processing", args.processing), ("delivery", args.delivery)
    )}
    useful = counters["bottlenecks"]["counters"]["cycle_weighted_bandwidth_shares"]["useful"]
    fixed_instruction_ns = native["cpu_swap_intervals_ns"]["mean"] * useful
    print(json.dumps({
        "current_native_cpu_partition": native,
        "current_native_cpu_counters": counters,
        "earlier_guest_call_ancestry": outside_preparation(args.guest_profile, args.i386),
        "native_helper_tso_availability": LOAD(args.tso_witness),
        "illustrative_full_instruction_slot_utilization": {
            "assumptions": "Same useful instruction work, core clock and sustainable bandwidth",
            "model_cpu_ns_per_output": fixed_instruction_ns,
            "cpu_only_fps": 1_000_000_000 / fixed_instruction_ns,
        },
    }, indent=2))
