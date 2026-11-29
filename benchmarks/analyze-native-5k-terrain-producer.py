"""Measure the original game-thread terrain producer and its validated guest call tree."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
from runpy import run_path
from typing import NamedTuple


HERE = Path(__file__).resolve().parent
TAIL = run_path(str(HERE / "analyze-native-5k-guest-tail.py"))
LIFE, MIXED, GUEST = TAIL["LIFE"], TAIL["MIXED"], TAIL["GUEST"]
TERRAIN_DRAWS = (22, 57, 52)


class Span(NamedTuple):
    first: int
    last: int
    next_program: int
    draws: tuple


class Window(NamedTuple):
    sequence: int
    wall: int
    cpu: int
    gpu_gap: int
    before_terrain_wall: int
    terrain_wall: int
    after_terrain_wall: int
    after_last_draw_ns: int
    samples: list
    before_samples: list
    after_samples: list


def load(path):
    return json.loads(path.read_text())


def draw_spans(path):
    result = []
    for row in LIFE["rows"](path, 6):
        first, last, next_program, *counts = map(int, row)
        if not 0 < first <= last <= next_program or min(counts) < 0:
            raise ValueError("An original terrain submission window is inverted")
        result.append(Span(first, last, next_program, tuple(counts)))
    if not result or any(a.next_program > b.first for a, b in zip(result, result[1:])):
        raise ValueError("Expected serial terrain groups on the single game render thread")
    return result


def collect(case, window):
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, has_cpu = LIFE["read_frames"](case, window, by_end, False)
    if not has_cpu:
        raise ValueError("The original swap clock log is missing")
    groups = draw_spans(case / "terrain-producer.ns")
    group_starts = [span.first for span in groups]
    timed = MIXED["read_timestamped_samples"](case)
    times = [tick for tick, _ in timed]
    _, probe_begin, probe_end = GUEST["read_stack_window_bounds"](case)
    useful = []
    declined = Counter()
    for previous, frame in zip(frames, frames[1:]):
        begin, end = previous.entry, frame.entry
        if not probe_begin <= begin < end <= probe_end:
            declined["outside_profile_window"] += 1
            continue
        groups_in_frame = groups[bisect_left(group_starts, begin):bisect_left(group_starts, end)]
        if len(groups_in_frame) != 1:
            declined["zero_or_multiple_terrain_groups"] += 1
            continue
        span = groups_in_frame[0]
        if span.draws != TERRAIN_DRAWS or span.next_program > end:
            declined["different_shader_program_order_or_scope"] += 1
            continue
        a, first = bisect_left(times, begin), bisect_left(times, span.first)
        last, b = bisect_right(times, span.last), bisect_left(times, end)
        current = Window(frame.sequence, end - begin, frame.cpu - previous.cpu,
                         frame.final.end - previous.final.end, span.first - begin, span.last - span.first,
                         end - span.last, span.next_program - span.last,
                         [sample for _, sample in timed[first:last]],
                         [sample for _, sample in timed[a:first]],
                         [sample for _, sample in timed[last:b]])
        if min(current.wall, current.cpu, current.gpu_gap, current.terrain_wall) <= 0:
            raise ValueError("The native frame or terrain group ran backward")
        useful.append(current)
    if not useful:
        raise ValueError("No original 131-draw terrain group matched a measured CPU frame")
    return useful, dict(declined)


def observed_guest_entries(items, ranges, calls):
    starts = [start for start, _ in ranges]

    def entry(pc):
        i = bisect_right(starts, pc) - 1
        return starts[i] if i >= 0 and pc < ranges[i][1] else None

    result = Counter()
    for sample in items:
        if not sample.leaf:
            continue
        ancestors = {entry(sample.leaf)}
        for address in sample.returns:
            caller = calls.get(address)
            if caller is None:
                break
            ancestors.add(entry(caller))
        for function in ancestors - {None}:
            result[function] += sample.weight
    return result


def summarize(case, image, native):
    fixture = load(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    original = load(HERE / "results/raid-native-5k-guest-profile.json")
    if (window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4 or fixture["verified_cast_rows"] != 26
            or fixture["graphics"]["issues"] or (case / "deferred-swap-mode.txt").read_text().split() != ["0", "1"]
            or any(fixture["artifact_sha256"][k] != original["artifact_sha256"][k]
                   for k in ("runtime_unsigned_sha256", "runtime_signed_sha256"))):
        raise ValueError("The native 5K raid or original guest profiler differs")
    if hashlib.sha256(image.read_bytes()).hexdigest() != original["guest_image_sha256"]:
        raise ValueError("Expected the original i386 guest executable")
    log = (case / "client.log").read_text()
    threads = TAIL["HOT_THREAD"].findall(log[log.index(TAIL["VIEWPORT"]):])
    if len(threads) < 4 or len(set(threads)) != 1 or int(threads[0][0]) != window["pid"]:
        raise ValueError("The CPU sample did not remain on the observed guest game thread")
    useful, declined = collect(case, window)
    terrain = [sample for row in useful for sample in row.samples]
    before = [sample for row in useful for sample in row.before_samples]
    after = [sample for row in useful for sample in row.after_samples]
    ranges = GUEST["read_unwind_ranges"](image)
    returns = {address for sample in terrain + before + after for address in sample.returns}
    calls = GUEST["find_i386_call_sites"](image, returns)
    inside_weight = observed_guest_entries(terrain, ranges, calls)
    before_weight = observed_guest_entries(before, ranges, calls)
    after_weight = observed_guest_entries(after, ranges, calls)
    ranked = [{"entry": hex(pc), "inside_usec_per_output": weight / len(useful),
               "before_usec_per_output": before_weight[pc] / len(useful),
               "after_usec_per_output": after_weight[pc] / len(useful),
               "inside_fraction": weight / (weight + before_weight[pc] + after_weight[pc])}
              for pc, weight in inside_weight.most_common(24)]
    total = sum(sample.weight for sample in terrain)
    leaves = Counter()
    for sample in terrain:
        if sample.leaf:
            leaves[sample.leaf] += sample.weight
    region = GUEST["attribute_weights"](leaves, ranges)
    by_wall = LIFE["distribution"]([row.wall for row in useful])
    delayed = [row for row in useful if row.wall >= by_wall["p99"]]
    result = {
        "viewport": window["window_size"], "multisample_count": 4, "cast_rows": 26,
        "artifact_sha256": fixture["artifact_sha256"], "verified_gpu_window": window,
        "matched_terrain_groups": len(useful), "excluded_cpu_intervals": declined,
        "observed_shader_draw_counts": list(TERRAIN_DRAWS),
        "calling_thread_cpu_ns": LIFE["distribution"]([row.cpu for row in useful]),
        "before_first_terrain_prepare_ns": LIFE["distribution"]([row.before_terrain_wall for row in useful]),
        "terrain_first_to_last_prepare_ns": LIFE["distribution"]([row.terrain_wall for row in useful]),
        "after_last_terrain_prepare_ns": LIFE["distribution"]([row.after_terrain_wall for row in useful]),
        "terrain_last_prepare_to_next_program_ns": LIFE["distribution"]([row.after_last_draw_ns for row in useful]),
        "terrain_scope_in_calling_thread_wall_p99_ns": LIFE["distribution"]([row.terrain_wall for row in delayed]),
        "total_terrain_sample_usec_per_completed_output": total / len(useful),
        "terrain_translation_budget_usec_per_output": TAIL["translation_budget"](useful, ranges, calls),
        "hottest_inclusive_guest_entries": ranked,
        "hottest_exclusive_guest_ranges": [{"start": hex(start), "end": hex(end), "weight_usec_per_output": value / len(useful)}
                                           for (start, end), value in region.most_common(16)],
    }
    if native:
        replay = load(native)
        isolation = load(native.with_suffix(".isolation.json"))
        if (replay["viewport"] != [5120, 2880] or replay["msaa"] != 4 or len(replay["frames"]) != 4
                or any(frame["archive_export_mismatch"] for frame in replay["frames"])
                or isolation != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
            raise ValueError("The exact native encoding probe must be isolated and reproduce the original pixels")
        timing = replay["original_producer_cost_ns"]
        if len(timing) != 128 or any(len(row) != 3 or min(row) <= 0 or row[1] < row[0] for row in timing):
            raise ValueError("The native encoding timing is incomplete")
        result["prepared_original_draw_list"] = {
            "archived_sample_exports": replay["frames"],
            "isolation": isolation,
            "completed_measurements": len(timing),
            "cost_ns": {
                name: LIFE["distribution"]([row[index] for row in timing])
                for index, name in enumerate(("cpu_through_encode", "cpu_through_commit", "wall_through_commit"))
            },
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("original_i386_image", type=Path)
    parser.add_argument("--native-cost", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.original_i386_image, args.native_cost), indent=2))
