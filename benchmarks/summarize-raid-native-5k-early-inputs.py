"""Compare pre-call emitter input snapshots and measure copying on the game thread."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import mmap
from pathlib import Path
from runpy import run_path
import struct
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPLAY = run_path(str(HERE / "export-raid-native-5k-emitter-replay.py"))
FOOTPRINT, LIFE = REPLAY["FOOTPRINT"], REPLAY["LIFE"]
HEADER = struct.Struct("<8Q")
RECORD = struct.Struct("<5Q6I")
REGION = struct.Struct("<2I")
PAYLOAD_OFFSET = RECORD.size + 288 * REGION.size
VERIFY_STRIDE, VERIFY_CAPACITY, CLOCK_CAPACITY = 22848, 1 << 12, 1 << 17
STATUS = {0: "unsupported", 1: "ready", 2: "mapping_busy", 3: "unreadable"}


class Row(NamedTuple):
    sequence: int
    call: int
    begin: int
    end: int
    cpu: int
    bytes: int
    ranges: int
    selected: int
    flags: int
    stride: int
    status: int


@dataclass
class OutputCost:
    total_ns: int = 0
    attempted: int = 0
    copied_ns: int = 0
    copies: int = 0
    heavy_ns: int = 0
    heavy_copies: int = 0


def bytes_at(spans):
    values = {}
    for address, data in spans:
        for i, value in enumerate(data, address):
            if values.setdefault(i, value) != value:
                raise ValueError("Two captured ranges alias with different bytes")
    return values


def decode_spans(mapping, offset, row):
    consumed = 0
    spans = []
    for slot in range(row.ranges):
        guest, size = REGION.unpack_from(mapping, offset + RECORD.size + slot * REGION.size)
        if guest < 4096 or not size or guest + size > 1 << 32 or consumed + size > row.bytes:
            raise ValueError("Invalid early source span")
        start = offset + PAYLOAD_OFFSET + consumed
        spans.append((guest, mapping[start:start + size]))
        consumed += size
    if consumed != row.bytes:
        raise ValueError("Early span coverage differs from its declared byte count")
    return spans


def read_rows(case, compare):
    mode = "1" if compare else "0"
    if (case / "early-mode.txt").read_text().strip() != mode:
        raise ValueError("The client did not run the intended capture mode")
    gates = REPLAY["load"](case / "early-gates.json")
    stride, cap = (VERIFY_STRIDE, VERIFY_CAPACITY) if compare else (RECORD.size, CLOCK_CAPACITY)
    if len(gates) != 3:
        raise ValueError("Expected three non-overlapping capture gates")
    parsed = []
    producer = None
    previous = previous_tick = 0
    with (case / "early-inputs.bin").open("rb") as file:
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as buf:
            final, armed, *_ = HEADER.unpack_from(buf)
            if len(buf) != HEADER.size + cap * stride or armed or not 0 < final < cap:
                raise ValueError("The input recorder did not close cleanly")
            for gate in gates:
                first, end = gate["rows"]
                if first != previous or not first < end <= final or gate["begin_ns"] < previous_tick:
                    raise ValueError("The early recorder's gates are discontinuous")
                entries = []
                for index in range(first, end):
                    offset = HEADER.size + stride * index
                    row = Row(*RECORD.unpack_from(buf, offset))
                    if producer is None:
                        producer = row.cpu
                    if (row.sequence != index + 1 or not row.cpu or row.cpu != producer or
                            not gate["begin_ns"] <= row.begin <= row.end <= gate["end_ns"] or row.begin < previous_tick or
                            row.status not in STATUS or bool(row.call) != compare or row.call > row.begin or
                            row.bytes > 20 * 1024 or row.ranges > 288):
                        raise ValueError("The early recorder logged an invalid row")
                    if row.status == 1 and (not 0 < row.selected <= 256 or row.stride not in (24, 36)):
                        raise ValueError("The reported staged input has an unsupported emitter shape")
                    previous_tick = row.end
                    spans = decode_spans(buf, offset, row) if compare else []
                    entries.append((row, spans))
                previous = end
                parsed.append((gate, entries))
            if previous != final:
                raise ValueError("The early recorder published a row outside the captured gates")
    return parsed


def distribution(values):
    return LIFE["distribution"](values) if values else {}


def match_sources(captured, samples):
    rows = {(row.cpu, row.call): (row, spans) for _, entries in captured for row, spans in entries}
    if len(rows) != sum(len(entries) for _, entries in captured):
        raise ValueError("Multiple early snapshots claim the same original call")
    counts = Counter()
    refused, discrepancies = Counter(), Counter()
    missing_image = set()
    verified = []
    for sample, reference in samples:
        _, start, stop, cpu, *_ = REPLAY["ROW_HEADER"].unpack_from(sample)
        counts["reference_calls"] += 1
        lookup = rows.get((cpu, start))
        if lookup is None:
            counts["reference_without_early_row"] += 1
            continue
        row, spans = lookup
        if not start <= row.begin <= row.end <= stop:
            raise ValueError("The early capture was outside the original call boundary")
        if row.status != 1:
            refused[STATUS[row.status], hex(row.flags)] += 1
            counts["reference_declined_early"] += 1
            continue
        stride, flags = struct.unpack_from("<2I", sample, REPLAY["FORMAT_OFFSET"])
        if (stride, flags) != (row.stride, row.flags):
            raise ValueError("The early copy belongs to a different original emitter layout")
        expected, copied = bytes_at(reference), bytes_at(spans)
        missing = expected.keys() - copied.keys()
        wrong = {address for address in expected.keys() & copied.keys() if expected[address] != copied[address]}
        counts["reference_bytes_for_ready_copies"] += len(expected)
        if missing or wrong:
            counts["ready_snapshots_with_input_discrepancies"] += 1
            discrepancies["missing_bytes", hex(row.flags)] += len(missing)
            discrepancies["different_bytes", hex(row.flags)] += len(wrong)
            missing_image.update(
                address for address in missing if REPLAY["IMAGE_FIRST"] <= address < REPLAY["IMAGE_END"]
            )
            continue
        counts["replays_from_exact_early_copies"] += 1
        counts["reference_bytes_matched"] += len(expected)
        counts["ready_bytes_from_early_copy"] += row.bytes
        counts["particles"] += struct.unpack_from("<I", sample, REPLAY["FORMAT_OFFSET"] - 4)[0]
        counts["vertex_bytes"] += REPLAY["ROW_HEADER"].unpack_from(sample)[10]
        verified.append((sample, REPLAY["coalesce_bytes"](copied)))
    def named(metrics):
        return [{"kind": kind, "flags": flags, "count": count}
                for (kind, flags), count in sorted(metrics.items()) if count]
    image_ranges = FOOTPRINT["merge"]([(a, a + 1) for a in missing_image])
    return verified, {
        "counts": counts, "rejected": named(refused), "discrepancies": named(discrepancies),
        "uncovered_game_image_ranges": [{"address": hex(a), "bytes": b - a} for a, b in image_ranges],
    }


def timing(captured, submits):
    per_output = {}
    by_status = defaultdict(list)
    by_particle_count = defaultdict(list)
    particle_limits = (8, 32, 128, 257)
    particle_labels = ("1–7", "8–31", "32–127", "128–256")
    selected, sizes, ranges = [], [], []
    heavy_particles = 0
    for gate, entries in captured:
        first = bisect_left(submits, gate["begin_ns"]) + 1
        end = bisect_right(submits, gate["end_ns"])
        for index in range(first, end):
            per_output[index] = OutputCost()
        for row, _ in entries:
            index = bisect_right(submits, row.begin)
            metrics = per_output.get(index)
            if metrics is None or row.end > submits[index]:
                continue
            ns = row.end - row.begin
            by_status[STATUS[row.status]].append(ns)
            metrics.total_ns += ns
            metrics.attempted += 1
            if row.status == 1:
                metrics.copied_ns += ns
                metrics.copies += 1
                if row.selected >= 32:
                    metrics.heavy_ns += ns
                    metrics.heavy_copies += 1
                    heavy_particles += row.selected
                selected.append(row.selected)
                sizes.append(row.bytes)
                ranges.append(row.ranges)
                by_particle_count[particle_labels[bisect_right(particle_limits, row.selected)]].append(ns)
    if not per_output or not by_status["ready"]:
        raise ValueError("No successful staging inside completely traced Metal output intervals")
    return {
        "complete_metal_output_intervals": len(per_output), "charged_calls_by_status": {k: len(v) for k, v in by_status.items()},
        "copy_and_guard_ns_per_call": {k: distribution(v) for k, v in by_status.items()},
        "successful_copy_by_selected_particle_count": {
            label: {"calls": len(by_particle_count[label]), "ns_per_call": distribution(by_particle_count[label])}
            for label in particle_labels if by_particle_count[label]
        },
        "copy_and_guard_ns_per_output_including_fallbacks": distribution([v.total_ns for v in per_output.values()]),
        "emitter_calls_per_output": distribution([v.attempted for v in per_output.values()]),
        "successful_copy_ns_per_output": distribution([v.copied_ns for v in per_output.values()]),
        "successful_copies_per_output": distribution([v.copies for v in per_output.values()]),
        "copied_calls_with_at_least_32_selected": {
            "share_of_selected_particles_among_successful_copies": heavy_particles / sum(selected),
            "copy_ns_per_output": distribution([v.heavy_ns for v in per_output.values()]),
            "copies_per_output": distribution([v.heavy_copies for v in per_output.values()]),
        },
        "ready_selected_particles_per_call": distribution(selected),
        "ready_copy_bytes_per_call": distribution(sizes), "ready_copy_ranges_per_call": distribution(ranges),
    }


def load_case(root, name, compare, baseline, artifacts):
    case = root / f"native-5k-early-{name}"
    verified = FOOTPRINT["VERIFY"](case, case / "graphics-settings.lua", measurement_seconds=45)
    if (verified["artifact_sha256"] != artifacts or verified["graphics"]["actual"] != baseline["graphics"]["actual"]
            or verified["graphics"]["issues"] or (case / "color-only-msaa-mode.txt").read_text().split() != ["1", "0"]
            or (case / "pass-mode.txt").read_text().split() != ["2048", "1"] or
            REPLAY["load"](case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("The early input capture did not use the verified native 5K fixture")
    window = verified["verified_gpu_window"]
    captured = read_rows(case, compare)
    witness = {"case": case.name, "gpu_window": window, "cast_rows": verified["verified_cast_rows"]}
    return case, window, captured, witness


def summarize(root, guest, output, runner):
    baseline = REPLAY["load"](HERE / "results/raid-native-5k-max-baseline.json")
    reference = REPLAY["load"](HERE / "results/raid-native-5k-guest-profile.json")
    scratch = root / "emitter-early-5k"
    artifacts = REPLAY["load"](scratch / "artifact-sha256.json")
    restored = REPLAY["load"](scratch / "restored-runtime.json")
    guest_sha = REPLAY["sha"](guest)
    if (guest_sha != reference["guest_image_sha256"] or restored != reference["restored_runtime_sha256"]
            or artifacts["renderer_sha256"] != reference["artifact_sha256"]["renderer_sha256"]
            or artifacts["runtime_unsigned_sha256"] != REPLAY["sha"](scratch / "runtime-source/ocerz")
            or not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")):
        raise ValueError("The early capture binary, settings or restoration witness differs")
    pcs, _ = FOOTPRINT["TRACE"]["instruction_table"](guest, {"mapped_quad_generator": (0x882C80, 6)})
    if (scratch / "emit-pcs.bin").read_bytes() != struct.pack(f"<{len(pcs)}I", *pcs):
        raise ValueError("Original call graph scope differs")
    scope = set(pcs)
    early_runs, clock_runs, samples = [], [], []
    for index in (1, 2):
        case, window, captured, witness = load_case(root, f"verify-{index}", True, baseline, artifacts)
        original, *_ = REPLAY["read_samples"](case, scope, window)
        admitted, comparison = match_sources(captured, original)
        samples.extend(admitted)
        early_runs.append({**witness, **comparison})

        case, window, captured, witness = load_case(root, f"clock-{index}", False, baseline, artifacts)
        by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
        frames, _ = LIFE["read_frames"](case, window, by_end, False)
        submits = [frame.final.submit for frame in frames]
        clock_runs.append({**witness, **timing(captured, submits)})
    if not samples:
        raise ValueError("No original emitter matched the changes made by the early copy")
    REPLAY["write_replay_file"](guest, samples, output)
    # The common replay validator verifies the entire payload and architectural state.
    counts = sum((Counter(run["counts"]) for run in early_runs), Counter())
    checked = REPLAY["check_runner"](runner, output, len(samples), counts["particles"], counts["vertex_bytes"])
    negative = REPLAY["check_changed_vertex"](runner, output, len(samples))
    return {
        "guest_image_sha256": guest_sha, "artifact_sha256": artifacts, "restored_reference_runtime": restored,
        "i386_checks_passed": 812, "validation_captures": early_runs, "timing_captures": clock_runs,
        "isolated_worker": checked, "negative_comparison": negative, "early_replay_file_sha256": REPLAY["sha"](output),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runner", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.output, args.runner), indent=2))
