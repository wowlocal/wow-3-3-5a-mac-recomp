"""Locate the synchronous encoder-worker waits between native 5K game swaps."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path
from runpy import run_path
from statistics import median
from typing import NamedTuple

from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
MATCH_WORK = run_path(str(HERE / "analyze-native-5k-guest-tail.py"))["workload_controls"]


class Drain(NamedTuple):
    kind: str
    serial: int
    generation: int
    width: int
    height: int
    samples: int
    entry: int
    worker: int
    closed: int
    resume: int
    commands: int
    batches: int


class Interval(NamedTuple):
    sequence: int
    draw_signature: tuple
    values: dict


def read_drains(path):
    waits = []
    finished = set()
    for fields in LIFE["rows"](path, 12):
        tag, *numbers = fields
        row = Drain(tag, *map(int, numbers))
        if (tag not in ("E", "F", "D") or min(row.serial, row.generation, row.width, row.height, row.samples) < 1
                or not 0 < row.entry <= row.worker <= row.closed <= row.resume):
            raise ValueError("Invalid ordered encoder-drain clocks")
        if tag != "F":
            key = row.serial, row.generation
            if key in finished:
                raise ValueError("The same encoder ended more than once")
            finished.add(key)
        waits.append(row)
    return waits


def covers(waits):
    spans = defaultdict(list)
    for row in waits:
        if row.kind == "D":
            continue  # Deferred closure happens after the original caller returns.
        native = (row.width, row.height, row.samples) == (5120, 2880, 4)
        spans["synchronous_encoder_ns"].append((row.entry, row.resume))
        spans["worker_arrival_ns"].append((row.entry, row.worker))
        spans["inside_metal_encoder_call_ns"].append((row.worker, row.closed))
        spans["game_thread_resumption_ns"].append((row.closed, row.resume))
        target = "native_5k_4x" if native else "other"
        spans[f"{target}_synchronous_ns"].append((row.entry, row.resume))
        if row.kind == "E":
            spans["end_encoding_sync_ns"].append((row.entry, row.resume))
            if native:
                spans["native_5k_4x_end_arrival_ns"].append((row.entry, row.worker))
        else:
            spans["forward_invocation_sync_ns"].append((row.entry, row.resume))
    return {name: interval_coverage(items) for name, items in spans.items()}


def build_intervals(case, window):
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, has_cpu = LIFE["read_frames"](case, window, by_end, False)
    if not has_cpu:
        raise ValueError("The verified GPU stream has no corresponding calling-thread CPU clock")
    draws = streams[frames[0].final.stream]
    serials = [batch.serial for batch in draws]
    admitted = set(serials)
    all_waits = read_drains(case / "encoder-drain.tsv")
    begin, end = frames[0].entry, frames[-1].entry
    waits = [row for row in all_waits if row.serial in admitted and row.resume > begin and row.entry < end]
    measure = covers(waits)
    if not waits or "native_5k_4x_end_arrival_ns" not in measure:
        raise ValueError("No synchronous 5K pass closure overlapped the verified game clocks")
    result = []
    for prev, frame in zip(frames, frames[1:]):
        work = draws[bisect_right(serials, prev.final.serial):bisect_right(serials, frame.final.serial)]
        split = tuple(row.draws for row in work)
        if not split or sum(split) != frame.draws:
            raise ValueError("The matched Metal draws disagree with the native completed frame")
        wall = frame.entry - prev.entry
        cpu = frame.cpu - prev.cpu
        gpu = frame.final.end - prev.final.end
        if min(wall, cpu, gpu) <= 0:
            raise ValueError("A verified producer interval runs backward")
        values = {key: f(prev.entry, frame.entry) for key, f in measure.items()}
        values.update(calling_thread_wall_ns=wall, calling_thread_cpu_ns=cpu, gpu_gap_ns=gpu,
                      wall_minus_cpu_ns=wall - cpu)
        result.append(Interval(frame.sequence, split, values))
    return result, waits


def metrics(intervals):
    return {key: LIFE["distribution"]([row.values[key] for row in intervals]) for key in intervals[0].values}


def tail(intervals, field):
    distribution = LIFE["distribution"]([row.values[field] for row in intervals])
    late = [row for row in intervals if row.values[field] >= distribution["p99"]]
    typical = [row for row in intervals if row.values[field] <= distribution["median"]]
    pairs, _ = MATCH_WORK(typical, late)
    result = {
        "intervals": len(late),
        "latency_field": field, "cutoff_ns": distribution["p99"],
        "tail_medians_ns": {key: median(row.values[key] for row in late) for key in late[0].values},
        "exact_draw_split_pairs": len(pairs),
    }
    if pairs:
        result["same_draw_split_paired_delta_ns"] = {
            key: median(a.values[key] - b.values[key] for a, b in pairs) for key in late[0].values
        }
    return result


def check_case(case):
    fixture = json.loads((case / "verified-fixture.json").read_text())
    window = fixture["verified_gpu_window"]
    if (window["window_size"] != [5120, 2880] or fixture["graphics"]["issues"]
            or fixture["multisample_count"] != 4 or fixture["verified_cast_rows"] != 26):
        raise ValueError("The live encoder scope differs from the native 5K raid")
    if json.loads((case / "legacy.json").read_text()) != {
        "legacy_paused": True, "legacy_completed_frames_during_launch": 0,
    }:
        raise ValueError("The earlier trial rendered during the encoder diagnostic")
    intervals, waits = build_intervals(case, window)
    return {
        "verified_gpu_window": window, "artifact_sha256": fixture["artifact_sha256"],
        "cpu_intervals": len(intervals), "actual_encoder_events": dict(Counter(row.kind for row in waits)),
        "native_5k_4x_encoder_events": sum((r.width, r.height, r.samples) == (5120, 2880, 4) for r in waits),
        "observed_interval_ns": metrics(intervals),
        "game_thread_wall_tail": tail(intervals, "calling_thread_wall_ns"),
        "gpu_completion_tail": tail(intervals, "gpu_gap_ns"),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("captures", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps({"raid_trials": [check_case(case) for case in args.captures]}, indent=2))
