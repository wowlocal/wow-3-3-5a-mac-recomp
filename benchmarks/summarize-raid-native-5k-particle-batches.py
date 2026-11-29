"""Join the original particle groups to GL mapping lifetimes and native 5K outputs."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
import mmap
from pathlib import Path
from runpy import run_path
import struct
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
PLAN = run_path(str(HERE / "summarize-raid-particle-plans.py"))
PHASE = run_path(str(HERE / "summarize-raid-native-5k-phase-overlap.py"))
LIFE = PHASE["LIFE"]
VERIFY = PHASE["VERIFY"]
MODE1, MODE1_RETURN = 0x61C5A5, 0x61C5AA
ARRAY_BUFFER = 0x8892
KINDS = {1: "direct_guest_storage", 2: "alias", 3: "guest_shadow"}


class Mapping(NamedTuple):
    tick: int
    cpu: int
    event: str
    target: int
    buffer: int
    guest: int
    host: int
    offset: int
    length: int
    access: int
    storage: int
    copied: int

    @property
    def identity(self):
        return self.cpu, self.target, self.buffer, self.host, self.storage


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_storage(case):
    rows = []
    latest = {}
    for fields in LIFE["rows"](case / "particle-storage.tsv", 12):
        tick, cpu = map(int, fields[:2])
        row = Mapping(tick, cpu, fields[2], *map(int, fields[3:]))
        if (not cpu or tick < latest.get(cpu, 0) or row.event not in {"M", "F", "U"}
                or row.storage not in KINDS or not row.host or not 0 <= row.copied <= row.length):
            raise ValueError("Invalid native buffer map event")
        latest[cpu] = tick
        rows.append(row)
    return sorted(rows)


def read_phases(raw, gate):
    first, end = gate["phase"]
    pending = {}
    spans = []
    threads = set()
    for index in range(first, end):
        seq, tick, cpu, pc, *registers = PHASE["RECORD"].unpack_from(raw, (index + 1) * PHASE["STRIDE"])
        if seq != index + 1 or not gate["begin_ns"] <= tick <= gate["end_ns"] or not cpu:
            raise ValueError("The phase recorder did not publish an ordered gate")
        if pc not in (MODE1, MODE1_RETURN):
            continue
        key = cpu, registers[6], registers[7]
        if pc == MODE1:
            if key in pending:
                raise ValueError("Mode 1 started twice with the same guest stack")
            pending[key] = tick
        else:
            start = pending.pop(key, None)
            if start is not None:
                if start >= tick:
                    raise ValueError("Nonpositive original dispatch interval")
                spans.append((start, tick, cpu))
                threads.add(cpu)
    if len(threads) != 1 or not spans:
        raise ValueError("No complete original mode-1 dispatches on one game CPU")
    spans.sort()
    if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        raise ValueError("The captured mode-1 dispatches overlap")
    return spans


def match_storage(group, cpu, unmap_site, storage, ticks):
    start = bisect_left(ticks, group.start)
    # Find the successful group map immediately preceding the original
    # return site. Both witnesses expose the same guest pointer.
    maps = [row for row in storage[max(0, start - 12):start]
            if row.cpu == cpu and row.event == "M" and row.target == ARRAY_BUFFER and row.guest == group.mapping[0]]
    if not maps:
        return None
    opened = maps[-1]
    after = bisect_left(ticks, unmap_site)
    closed = next((row for row in storage[after:after + 12]
                   if row.event == "U" and row.identity == opened.identity), None)
    if (not closed or closed.length != opened.length
            or group.start - opened.tick > 1_000_000 or closed.tick - unmap_site > 1_000_000):
        return None
    flushes = [row for row in storage[start:after] if row.event == "F" and row.identity == opened.identity]
    if any(row.offset + row.length > opened.length for row in flushes):
        raise ValueError("A captured flush lies outside its original mapped range")
    return opened, closed, flushes


def capture_gate(layout, phase, gate, storage, ticks, submits, frames, counts, sizes, paths, failures, observe=None):
    modes = read_phases(phase, gate)
    mode_starts = [start for start, _, _ in modes]
    first, end = gate["layout"]
    calls_by_output = defaultdict(list)
    complete_from = bisect_right(submits, gate["begin_ns"]) + 1
    complete_until = bisect_right(submits, gate["end_ns"])
    in_gate = range(complete_from, complete_until)
    intersections = Counter()
    storage_types = Counter()
    mapping_shapes = Counter()
    for cpu, group, unmap_site in PLAN["mapped_groups"](layout, first, end):
        output = bisect_right(submits, unmap_site)
        if output not in in_gate or output != bisect_right(submits, group.start):
            continue
        stage = bisect_right(mode_starts, group.start) - 1
        if stage < 0 or unmap_site > modes[stage][1] or cpu != modes[stage][2]:
            continue
        counts["groups_inside_original_mode1"] += 1
        check_before = sizes["nonempty_groups_with_exact_prefix_positions"]
        PLAN["check_group"](group, sizes, paths, failures)
        if check_before == sizes["nonempty_groups_with_exact_prefix_positions"]:
            continue
        counts["groups_with_exact_size_prediction"] += 1
        if not group.fills:
            continue
        vertex_begin, vertex_end = group.fills[0].entry[1], group.fills[-1].end[1]
        if vertex_end <= vertex_begin:
            continue
        counts["nonempty_vertex_payloads"] += 1
        tracked = match_storage(group, cpu, unmap_site, storage, ticks)
        if not tracked:
            counts["unmatched_m32_mapping_pairs"] += 1
            continue
        mapped, unmapped, flushes = tracked
        if vertex_begin < mapped.guest or vertex_end > mapped.guest + mapped.length:
            raise ValueError("The original written vertices fall outside their captured GL map")
        counts["matched_m32_mapping_pairs"] += 1
        name = KINDS[mapped.storage]
        storage_types[name] += 1
        mapping_shapes[name, mapped.offset, mapped.length, mapped.access] += 1
        counts["mapped_byte_extent"] += mapped.length
        counts["original_vertex_byte_extent"] += vertex_end - vertex_begin
        counts["map_copy_in_bytes"] += mapped.copied
        counts["flush_cpu_copy_bytes"] += sum(row.copied for row in flushes)
        counts["unmap_cpu_copy_bytes"] += unmapped.copied
        counts["explicit_flushes"] += len(flushes)
        host_begin = mapped.host + (vertex_begin - mapped.guest)
        host_end = host_begin + (vertex_end - vertex_begin)
        quads = sum(fill.vertices // 4 for fill in group.fills if fill.vertices)
        if observe is not None:
            observe(frames[output], mapped, unmapped, host_begin, host_end, quads)
        calls_by_output[output].append((vertex_begin, vertex_end, host_begin, host_end, mapped, unmapped, quads))
    frames_out = []
    quad_batch_sizes = []
    cpu_to_buffer = []
    same_host_reuse = []
    for output, groups in sorted(calls_by_output.items()):
        groups.sort(key=lambda g: g[4].tick)
        direct_payloads = []
        for index, (lo, hi, hlo, hhi, mapped, unmapped, quads) in enumerate(groups):
            earlier = groups[:index]
            intersections["matched_groups"] += 1
            hits_guest = any(lo < g[1] and g[0] < hi for g in earlier)
            hits_host = any(hlo < g[3] and g[2] < hhi for g in earlier)
            intersections["groups_reusing_prior_guest_output_bytes_within_output"] += hits_guest
            intersections["groups_reusing_prior_host_output_bytes_within_output"] += hits_host
            intersections["groups_reusing_both_guest_and_host_output_bytes"] += hits_guest and hits_host
            intersections["groups_reusing_an_earlier_exact_gl_object_name"] += any(
                mapped.buffer == row[4].buffer for row in earlier
            )
            quad_batch_sizes.append(quads)
            cpu_to_buffer.append(submits[output] - unmapped.tick)
            next_use = next((row[4].tick for row in groups[index + 1:]
                             if hlo < row[3] and row[2] < hhi), None)
            if next_use is not None:
                same_host_reuse.append(next_use - unmapped.tick)
            if (mapped.storage == 1 and not any(
                (lo < prior[1] and prior[0] < hi) or (hlo < prior[3] and prior[2] < hhi) for prior in direct_payloads
            )):
                direct_payloads.append(groups[index])
        frame = {
            "sequence": frames[output].sequence,
            "matched_groups": len(groups), "original_generated_quads": sum(g[-1] for g in groups),
            "bytes_if_each_observed_payload_has_owned_storage": sum(g[1] - g[0] for g in groups),
            "last_observed_unmap_to_final_submit_ns": submits[output] - groups[-1][5].tick,
        }
        if storage_types["direct_guest_storage"]:
            frame["direct_groups_with_disjoint_output_ranges"] = len(direct_payloads)
            frame["quads_in_direct_groups_with_disjoint_output_ranges"] = sum(g[-1] for g in direct_payloads)
        frames_out.append(frame)
    return {
        "complete_mode1_calls": len(modes), "storage_kinds": storage_types, "reuse_within_output": intersections,
        "observed_mapping_shapes": [
            {"storage": kind, "offset": start, "mapped_length": length, "access": hex(access), "groups": count}
            for (kind, start, length, access), count in mapping_shapes.most_common()
        ],
        "observed_groups_per_output": LIFE["distribution"]([f["matched_groups"] for f in frames_out]) if frames_out else None,
        "quads_per_matched_group": LIFE["distribution"](quad_batch_sizes) if quad_batch_sizes else None,
        "quads_in_all_observed_groups_per_output": (
            LIFE["distribution"]([f["original_generated_quads"] for f in frames_out]) if frames_out else None
        ),
        "unmap_to_final_submit_elapsed_ns": LIFE["distribution"](cpu_to_buffer) if cpu_to_buffer else None,
        "unmap_to_next_observed_overlapping_host_map_ns": (
            LIFE["distribution"](same_host_reuse) if same_host_reuse else None
        ),
        "output_frames": frames_out,
    }


def read_case(case, baseline, artifacts, observe=None, gate_indices=None):
    full = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                  measurement_seconds=45, submission_logging=True)
    if (case / "particle-storage-mode.txt").read_text().split() != [
        "phase-calls.bin", "particle-plan.bin", "particle-storage.tsv",
    ]:
        raise ValueError("The live process did not select the intended storage probe")
    window = full["verified_gpu_window"]
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    submits = [frame.final.submit for frame in frames]
    storage = read_storage(case)
    ticks = [row.tick for row in storage]
    counts, sizes, paths, failures = (Counter() for _ in range(4))
    reports = []
    with (case / "phase-calls.bin").open("rb") as phase_file, (case / "particle-plan.bin").open("rb") as layout_file:
        with mmap.mmap(phase_file.fileno(), 0, access=mmap.ACCESS_READ) as phase:
            with mmap.mmap(layout_file.fileno(), 0, access=mmap.ACCESS_READ) as layout:
                gates = load(case / "storage-gates.json")
                heads = (struct.unpack_from("<QQ", phase), struct.unpack_from("<QQ", layout))
                if (len(gates) != 3 or heads != ((gates[-1]["phase"][1], 0), (gates[-1]["layout"][1], 0))
                        or not storage):
                    raise ValueError("The native particle record did not finish")
                for index, gate in enumerate(gates):
                    if gate_indices is not None and index not in gate_indices:
                        continue
                    reports.append(capture_gate(layout, phase, gate, storage, ticks, submits, frames,
                                                counts, sizes, paths, failures, observe))
    if counts["matched_m32_mapping_pairs"] < 50:
        raise ValueError("Insufficient verified mappings inside mode 1")
    return {"gpu_window": window, "cast_rows": full["verified_cast_rows"], "counts": counts, "size_validation": sizes,
            "gates": reports, "failed_size_models": sum(failures.values())}


def summarize(root, binary):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    reference = load(HERE / "results/raid-native-5k-guest-profile.json")
    if sha(binary) != reference["guest_image_sha256"]:
        raise ValueError("The native test used a different i386 client")
    scratch = root / "particle-batches-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    if (restored != reference["restored_runtime_sha256"]
            or artifacts["runtime_unsigned_sha256"] != sha(scratch / "runtime-source/ocerz")
            or artifacts["renderer_sha256"] != reference["artifact_sha256"]["renderer_sha256"]
            or not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")):
        raise ValueError("The measured probe, restored runtime or i386 test results differ")
    sites = PHASE["PROFILE"]["MIXED"]["guest_instructions"](binary, set(PLAN["EXPECTED"]) | {MODE1})
    expected = {**PLAN["EXPECTED"], MODE1: ("calll", "0x97dbc0")}
    if sites != expected:
        raise ValueError("The decoded GL map, emit and dispatch boundaries differ")
    runs = [read_case(root / f"native-5k-particle-batches-{index}", baseline, artifacts) for index in (1, 2)]
    return {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "artifact_sha256": artifacts, "restored_reference_runtime": restored, "guest_image_sha256": sha(binary),
        "general_i386_checks_passed": 812, "captures": runs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
