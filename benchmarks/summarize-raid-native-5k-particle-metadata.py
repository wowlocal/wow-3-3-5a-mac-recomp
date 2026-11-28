"""Locate guest accesses that an asynchronous particle fill would have to preserve."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import mmap
from pathlib import Path
import re
from runpy import run_path
import struct
import subprocess
from typing import Optional

HERE = Path(__file__).resolve().parent
AUDIT = run_path(str(HERE / "summarize-raid-native-5k-vertex-consumers.py"))
MEMORY = run_path(str(HERE / "summarize-raid-native-5k-frame-dependencies.py"))
STORAGE = AUDIT["STORAGE"]
PLAN, LIFE = STORAGE["PLAN"], AUDIT["LIFE"]
MODE_START, MODE_STOP = STORAGE["MODE1"], STORAGE["MODE1_RETURN"]
ENTER, LEAVE = 0x6227C5, 0x6227FF
COUNT_CONSUMER = 0x97CA00
BOUNDARIES = (*MEMORY["BOUNDARIES"], LEAVE)
LINE = re.compile(r"^\s*([0-9a-f]+):\t[0-9a-f ]+\t(\S+)\s+(.+)")
BOUNDS_OPERAND = re.compile(r"(?<![0-9a-f])0x(?:21[89a-f]|22[0-9a-f])\(%(?:eax|ecx|edx|ebx|esi|edi)[,)]")
COUNT_OPERAND = re.compile(r"(?<![0-9a-f])0x1c\(%(?:eax|ecx|edx|ebx|esi|edi)[,)]")


@dataclass
class Fill:
    base: int
    begin: int
    plan: Optional[list]
    call: int = 0
    returned: int = 0
    end: int = 0
    count: int = 0
    index_factor: int = 0


def prepare_scope(root, binary):
    broad = MEMORY["read_scope"](root / "frame-dependencies-5k/scope-pcs.bin")
    pcs = {COUNT_CONSUMER, 0x8831EB, 0x8831F6}
    command = ["xcrun", "llvm-objdump", "--arch=i386", "-d", str(binary)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        in_text = False
        for line in process.stdout:
            if line.startswith("(") and " section" in line:
                in_text = line.strip() == "(__TEXT,__text) section"
            match = LINE.match(line) if in_text else None
            if match is None:
                continue
            pc, operation, operands = match.groups()
            pc = int(pc, 16)
            if pc not in broad or operation.startswith("lea"):
                continue
            wrapper = 0x880C70 <= pc < 0x88329D or 0x97C340 <= pc < 0x97CA98
            if BOUNDS_OPERAND.search(operands) or (wrapper and COUNT_OPERAND.search(operands)):
                pcs.add(pc)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, command)
    output = root / "particle-metadata-5k/metadata-pcs.bin"
    output.parent.mkdir(exist_ok=True)
    output.write_bytes(b"".join(struct.pack("<I", pc) for pc in sorted(pcs)))


def read_frame(data, gate, scope):
    rows = []
    last = gate["arm_ns"]
    for index in range(gate["first"], gate["end"]):
        row = MEMORY["ROW"].unpack_from(data, (index + 1) * MEMORY["ROW"].size)
        sequence, tick, cpu, pc, *_, kind = row
        if (sequence != index + 1 or not last <= tick <= gate["closed_ns"] or not cpu
                or (kind != 6 and (kind not in (1, 2, 3, 5) or pc not in scope))):
            raise ValueError("A metadata record was incomplete, unordered or outside its gate")
        last = tick
        rows.append(row)
    if tuple(row[3] for row in rows if row[-1] == 6) != BOUNDARIES or len({row[2] for row in rows}) != 1:
        raise ValueError("Expected exactly one complete original frame prefix through render return")
    return rows


def ordered_accesses(rows, effects, counts):
    observed = []
    for _, tick, _, pc, address, size, operand, *_, kind in rows:
        if kind == 6:
            continue
        if kind not in (1, 5) or not 0 < size <= 16 or address + size > (1 << 32):
            counts["unmodeled_rows"] += 1
            continue
        effect = effects.get((pc, operand, size), "?")
        counts["unknown_effect_rows" if effect == "?" else "classified_rows"] += 1
        observed.append((address, address + size, tick, pc, effect))
    return sorted(observed)


def track_fills(raw, storage_gates, cpu, modes):
    active = None
    plans = {}
    addresses = defaultdict(list)
    fill_begins = defaultdict(list)
    for gate in storage_gates:
        for index in range(*gate["layout"]):
            seq, tick, owner, pc, _, ordinal, ready, *words = PLAN["ROW"].unpack_from(
                raw, (index + 1) * PLAN["ROW"].size,
            )
            if seq != index + 1:
                raise ValueError("Out-of-order particle boundary")
            if owner != cpu or not modes[0] <= tick <= modes[1]:
                continue
            if pc == PLAN["MAP"]:
                plans.clear()
            elif pc == PLAN["PLAN"] and ready:
                plans[ordinal] = words
            elif pc == PLAN["FILL"]:
                active = Fill(words[0], tick, plans.get(ordinal)) if ready else None
                if ready:
                    fill_begins[words[0]].append(tick)
            elif active is not None:
                if pc in (PLAN["QUAD"], PLAN["QUAD_RETURN"]):
                    slot = "call" if pc == PLAN["QUAD"] else "returned"
                    if not ready or words[0] != active.base or getattr(active, slot):
                        active = None
                    else:
                        setattr(active, slot, tick)
                elif pc == PLAN["ADVANCE"]:
                    if ready and words[0] == active.base and active.begin < active.call < active.returned < tick:
                        active.end, active.count, active.index_factor = tick, words[3], words[5]
                        addresses[active.base].append(active)
                    active = None
    return addresses, fill_begins


def covering_rows(accesses, starts, low, size):
    for hit in accesses[bisect_left(starts, low - 15):bisect_left(starts, low + size)]:
        if low < hit[1]:
            yield hit


def inspect_frame(rows, raw_plan, storage_gates, effects, commits, maps, counts, routes, sites, delays):
    markers = {row[3]: row[1] for row in rows if row[-1] == 6}
    cpu = rows[0][2]
    callsets, fill_begins = track_fills(raw_plan, storage_gates, cpu, (markers[MODE_START], markers[MODE_STOP]))
    accesses = ordered_accesses(rows, effects, counts)
    starts = [item[0] for item in accesses]
    if not callsets:
        raise ValueError("The selected complete frame has no matched mode-1 quad calls")
    for base, windows in callsets.items():
        count_accesses = list(covering_rows(accesses, starts, base + 0x1C, 4))
        bound_accesses = list(covering_rows(accesses, starts, base + 0x218, 24))
        for fill in windows:
            begin, call, returned, end = fill.begin, fill.call, fill.returned, fill.end
            counts["fills"] += 1
            if fill.count:
                counts["fills_with_nonzero_count"] += 1
            if fill.plan is not None and fill.plan[0] != base:
                raise ValueError("The count plan belongs to another emitter")
            route, size, _, _ = PLAN["predict"](fill.plan)
            routes[route] += 1
            if size is not None and fill.index_factor and size[1] == fill.count * fill.index_factor:
                counts["fills_with_exact_pre_fill_count"] += 1
                counts["particles_with_exact_pre_fill_count"] += fill.count
            elif size is not None and fill.index_factor:
                counts["fills_with_inexact_pre_fill_count"] += 1
            consumers = [hit for hit in count_accesses if returned <= hit[2] <= end
                         and hit[3] == COUNT_CONSUMER and hit[4] == "R"]
            if len(consumers) != 1:
                raise ValueError("The positive-control count read did not match its emitter fill")
            counts["immediate_count_reads"] += 1
            delays["quad_return_to_count_read_ns"].append(consumers[0][2] - returned)
            writes = [hit for hit in bound_accesses if call <= hit[2] < returned and "W" in hit[4]]
            if writes:
                counts["fills_with_observed_bounds_writes"] += 1
            next_use = bisect_right(fill_begins[base], begin)
            repeat = fill_begins[base][next_use] if next_use < len(fill_begins[base]) else markers[LEAVE]
            # Track only through this call's lifetime before another observed fill reuses the object.
            after = sorted((hit for hit in bound_accesses if returned <= hit[2] < repeat), key=lambda hit: hit[2])
            for hit in after:
                sites[f"{hit[3]:#x} {hit[4]}"] += 1
            readers = [hit for hit in after if "R" in hit[4]]
            if readers:
                counts["fills_with_observed_later_bounds_read"] += 1
                delays["quad_return_to_first_later_bounds_read_ns"].append(readers[0][2] - returned)
            if any(hit[4] == "?" for hit in after):
                counts["fills_with_unclassified_later_bounds_access"] += 1
            mapped = bisect_right(maps, begin) - 1
            if mapped >= 0:
                vertices, submit = commits[mapped]
                if vertices.mapped.cpu == cpu and end < vertices.closed.tick:
                    counts["fills_with_verified_vertex_submission"] += 1
                    if submit.submit <= repeat:
                        counts["fills_traced_through_first_vertex_submission"] += 1
                        if readers and readers[0][2] < submit.submit:
                            counts["fills_with_later_bounds_read_before_first_vertex_submission"] += 1
    return {"opened_ns": markers[ENTER], "closed_ns": markers[LEAVE], "emitter_addresses": len(callsets)}


def read_case(case, baseline, artifacts, scope, effects):
    commits = []

    def record_commit(vertices, submit):
        commits.append((vertices, submit))

    verified = AUDIT["read_case"](case, baseline, artifacts, observe=record_commit)
    commits.sort(key=lambda match: match[0].mapped.tick)
    maps = [vertices.mapped.tick for vertices, _ in commits]
    window = verified["verified_gpu_window"]
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    final = [frame.final.submit for frame in frames]
    storage_gates = MEMORY["load"](case / "storage-gates.json")
    memory_gates = MEMORY["load"](case / "memory-gates.json")
    if len(memory_gates) != 9:
        raise ValueError("Expected three complete frames from each of three verified raid points")
    counts = Counter(dict.fromkeys((
        "fills_with_observed_later_bounds_read", "fills_with_unclassified_later_bounds_access",
        "fills_traced_through_first_vertex_submission", "fills_with_later_bounds_read_before_first_vertex_submission",
    ), 0))
    routes, sites, delays = Counter(), Counter(), defaultdict(list)
    checks = []
    with (case / "preparation-memory.bin").open("rb") as memory_file, (case / "particle-plan.bin").open("rb") as plans:
        with mmap.mmap(memory_file.fileno(), 0, access=mmap.ACCESS_READ) as mem:
            with mmap.mmap(plans.fileno(), 0, access=mmap.ACCESS_READ) as raw_plan:
                if struct.unpack_from("<3Q", mem) != (memory_gates[-1]["end"], 0, 0):
                    raise ValueError("Metadata recorder remained armed or changed past the verified gate bounds")
                for gate in memory_gates:
                    rows = read_frame(mem, gate, scope)
                    if not final[0] < rows[0][1] < rows[-1][1] < final[-1]:
                        raise ValueError("The selected frame is outside the verified GPU completion window")
                    checks.append(inspect_frame(rows, raw_plan, storage_gates, effects, commits, maps, counts, routes,
                                                sites, delays))
    return {
        "verified_gpu_window": window, "cast_rows": verified["cast_rows"],
        "number_of_complete_guest_prefixes": len(checks),
        "counts": counts, "count_plan_routes": routes,
        "observed_later_bounds_sites": sites, "delays": AUDIT["distributions"](delays),
        "renderer_vertex_consumer_counts": verified["mode1_vertex_consumer_counts"],
    }


def summarize(root, binary):
    reference = MEMORY["load"](HERE / "results/raid-native-5k-guest-profile.json")
    baseline = MEMORY["load"](HERE / "results/raid-native-5k-max-baseline.json")
    renderer = MEMORY["load"](HERE / "results/raid-native-5k-vertex-consumers.json")
    scratch = root / "particle-metadata-5k"
    input_sha = MEMORY["sha"](binary)
    artifacts = MEMORY["load"](scratch / "artifact-sha256.json")
    restored = MEMORY["load"](scratch / "restored-runtime.json")
    if (input_sha != reference["guest_image_sha256"] or restored != reference["restored_runtime_sha256"]
            or artifacts["runtime_unsigned_sha256"] != MEMORY["sha"](scratch / "runtime-source/ocerz")
            or artifacts["renderer_sha256"] != renderer["artifact_sha256"]["renderer_sha256"]
            or not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")):
        raise ValueError("The client, installed binaries, restored runtime or i386 test results differ")
    scope_path = scratch / "metadata-pcs.bin"
    scope = MEMORY["read_scope"](scope_path)
    effects = MEMORY["decode_effects"](binary, scope)
    if effects.get((COUNT_CONSUMER, 1, 4)) != "R":
        raise ValueError("The verified i386 count read differs")
    runs = [read_case(root / f"native-5k-particle-metadata-{n}", baseline, artifacts, scope, effects) for n in (1, 2)]
    return {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "scope_instructions": len(scope), "scope_sha256": MEMORY["sha"](scope_path),
        "guest_image_sha256": input_sha, "artifact_sha256": artifacts, "restored_reference_runtime": restored,
        "general_i386_checks_passed": 812, "captures": runs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--prepare-scope", action="store_true")
    args = parser.parse_args()
    if args.prepare_scope:
        prepare_scope(args.capture_root, args.i386_executable)
    else:
        print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
