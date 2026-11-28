"""Summarize observed memory dependencies and draw order in complete 5K preparation calls."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
import mmap
from pathlib import Path
import struct
import subprocess
import tempfile
from runpy import run_path

from capstone import CS_ARCH_X86, CS_MODE_32, Cs
from capstone.x86_const import X86_OP_MEM

HERE = Path(__file__).resolve().parent
PHASE = run_path(str(HERE / "summarize-raid-native-5k-phase-overlap.py"))
TEXT = run_path(str(HERE / "summarize-raid-scene-footprints.py"))["text_section"]
CAPACITY = 1 << 22
ROW = struct.Struct("<QQQI9I")
BOUNDARIES = (
    0x6227C5, 0x61C482, 0x61C487, 0x61C512, 0x61C517,
    0x61C57A, 0x61C57F, 0x61C5A5, 0x61C5AA, 0x6227CA,
)
AFTER_BOUNDARY = dict(zip(BOUNDARIES, (
    "setup", "scene", "between_scene_dispatch", "dispatch0", "between_dispatch0_2",
    "dispatch2", "between_dispatch2_1", "dispatch1", "finish", "end",
)))
WORK_PHASES = ("scene", "dispatch0", "dispatch2", "dispatch1")

# Count only instructions with an unambiguous explicit memory effect.
# Exclude conditional stores, implicit memory/string and stack operations.
MOVES = {
    "mov", "movss", "movsd", "movaps", "movups", "movd", "movq", "movdqa", "movdqu",
    "movlps", "movhps", "movapd", "movupd", "movlpd", "movhpd", "movnti",
}
READS = {
    "movsx", "movzx", "test", "cmp", "comiss", "ucomiss", "comisd", "ucomisd",
    "fld", "fild", "fadd", "fsub", "fsubr", "fmul", "fdiv", "fdivr", "fcom", "fcomp",
    "ldmxcsr", "fldcw", "call", "jmp", "push", "mul", "div", "idiv",
}
ARITHMETIC = {"add", "adc", "sub", "sbb", "and", "or", "xor", "inc", "dec", "neg", "not"}
STORES = {"fst", "fstp", "fist", "fistp", "fnstcw", "fnstsw", "stmxcsr"}


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_scope(path):
    raw = path.read_bytes()
    if not raw or len(raw) % 4 or len(raw) > 1024 * 1024:
        raise ValueError("Invalid i386 instruction scope")
    pcs = [pc for pc, in struct.iter_unpack("<I", raw)]
    if any(a >= b for a, b in zip(pcs, pcs[1:])):
        raise ValueError("The i386 scope is not sorted and unique")
    return set(pcs)


def decode_effects(binary, pcs):
    with tempfile.TemporaryDirectory(prefix="raid-frame-memory.") as directory:
        thin = Path(directory) / "guest-i386"
        subprocess.run(["xcrun", "lipo", "-thin", "i386", str(binary), "-output", str(thin)], check=True)
        base, text = TEXT(thin.read_bytes())
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    decoded = {}
    for pc in pcs:
        start = pc - base
        if not 0 <= start < len(text):
            continue
        insn = next(decoder.disasm(text[start:start + 15], pc, count=1), None)
        if not insn:
            continue
        memories = [(i, operand) for i, operand in enumerate(insn.operands) if operand.type == X86_OP_MEM]
        if len(memories) != 1:
            continue
        index, operand = memories[0]
        op = insn.mnemonic
        if op in MOVES:
            effect = "W" if index == 0 else "R"
        elif op in STORES and index == 0:
            effect = "W"
        elif op in ARITHMETIC:
            effect = "RW" if index == 0 else "R"
        elif op in READS or (index > 0 and op in ("addss", "subss", "mulss", "divss", "addsd", "subsd", "mulsd", "divsd")):
            effect = "R"
        else:
            continue
        decoded[pc, index, operand.size] = effect
    return decoded


def read_gate(data, gate, scope):
    first, end = gate["first"], gate["end"]
    rows = []
    boundary_sites = []
    owner = None
    host_threads = set()
    previous_tick = gate["arm_before_ns"]
    for index in range(first, end):
        row = ROW.unpack_from(data, (index + 1) * ROW.size)
        seq, tick, cpu, pc, address, _, _, _, _, low_tid, high_tid, _, kind = row
        if seq != index + 1 or tick < previous_tick or not cpu:
            raise ValueError(f"Invalid publication or timestamp at row {index + 1}")
        previous_tick = tick
        if owner is None:
            owner = cpu
        if cpu != owner:
            raise ValueError("More than one guest CPU used the selected frame")
        if kind == 6:
            boundary_sites.append(pc)
            host_threads.add(low_tid | high_tid << 32)
        elif kind not in (1, 2, 3, 5) or pc not in scope:
            raise ValueError(f"Out-of-scope or invalid memory row at {pc:#x}")
        if kind in (1, 5) and ((address >> 6) ^ (address >> 13)) & 63:
            raise ValueError("A recorded address did not pass the cache-line selector")
        rows.append(row)
    if (tuple(boundary_sites) != BOUNDARIES or len(host_threads) != 1 or 0 in host_threads
            or not rows or rows[-1][1] > gate["observed_closed_ns"]):
        raise ValueError("The recorder did not capture the full preparation path")
    return rows, host_threads.pop()


def read_draws(case):
    draws = [tuple(map(int, row)) for row in PHASE["LIFE"]["rows"](case / "preparation-draws.tsv", 9)]
    if not draws or any(a[0] > b[0] for a, b in zip(draws, draws[1:])):
        raise ValueError("Missing or unordered Metal draw markers")
    return draws


def phase_draws(rows, host_thread, all_draws, draw_times):
    markers = [(row[1], AFTER_BOUNDARY[row[3]]) for row in rows if row[-1] == 6]
    times = [tick for tick, _ in markers]
    inner = all_draws[bisect_left(draw_times, times[0]):bisect_right(draw_times, times[-1])]
    phases = defaultdict(list)
    native_phases = defaultdict(list)
    for draw in inner:
        tick, thread, width, height, samples, resolve, serial, generation, _ = draw
        if thread != host_thread or not serial or not generation:
            raise ValueError("A draw does not originate from the traced guest CPU")
        stage = markers[bisect_right(times, tick) - 1][1]
        if stage == "end":
            raise ValueError("A draw marker coincides with preparation end")
        phases[stage].append(draw)
        if (width, height, samples, resolve) == (5120, 2880, 4, 1):
            native_phases[stage].append(draw)
    earliest = {name: events[0][0] for name, events in phases.items()}
    native_passes = {name: {(row[-3], row[-2]) for row in events} for name, events in native_phases.items()}
    return earliest, {
        "draws_by_phase": {name: len(events) for name, events in phases.items()},
        "native_5k_msaa_draws_by_phase": {name: len(events) for name, events in native_phases.items()},
        "render_passes_during_preparation": len({row[-2] for row in inner}),
        "native_5k_msaa_passes_during_preparation": len(set().union(*native_passes.values())),
        "earlier_work_phases_sharing_dispatch1_native_pass": [
            name for name in WORK_PHASES[:-1] if native_passes.get(name, set()) & native_passes.get("dispatch1", set())
        ],
        "draw_command_buffers_during_preparation": len({row[-3] for row in inner}),
    }


def dependencies(rows, effects, first_draw):
    counts = Counter()
    events = Counter()
    distinct = defaultdict(set)
    contributors = defaultdict(Counter)
    writers = {}
    readers = {}
    phase = ""
    # Exclude nearby stacks wholesale. Selection may thereby omit viable
    # dependencies, but does not attribute frame-slot reuse to object state.
    stack_floor = (min(row[7] for row in rows) & ~4095) - 4096
    stack_ceiling = ((rows[0][7] + 4095) & ~4095) + 4096
    phase_cost = {}
    phase_end = {}
    prefix_witness = {}
    for _, tick, _, pc, address, size, operand, _, _, _, _, _, kind in rows:
        if kind == 6:
            if phase:
                phase_end[phase] = tick
            phase = AFTER_BOUNDARY[pc]
            phase_cost[phase] = tick
            continue
        if kind in (2, 5):
            counts["outside_or_unresolved_transfer_sites"] += 1
        if kind not in (1, 5):
            counts["unmodeled_rows"] += 1
            continue
        effect = effects.get((pc, operand, size))
        if not effect or not 0 < size <= 16 or address + size > 1 << 32:
            counts["unclassified_flat_rows"] += 1
            continue
        counts["classified_memory_rows"] += 1
        if address < stack_ceiling and stack_floor < address + size:
            counts["classified_rows_excluded_near_stack"] += 1
            continue

        # Track effects in recorded order. A last writer is the last *observed*
        # classified guest instruction; untraced guest or native code may alter
        # the same bytes. Witnesses therefore identify ordering hazards.
        per_event = set()
        after_first_draw = tick >= first_draw.get(phase, 1 << 64)
        for byte in range(address, address + size):
            if "R" in effect:
                previous = writers.get(byte)
                if previous and previous[0] != phase:
                    key = previous[0], phase, "store_then_load"
                    per_event.add((key, previous[1], pc))
                    distinct[key].add(byte)
                    if not after_first_draw:
                        before_draw = (*key[:2], "store_then_load_before_receiver_draw")
                        per_event.add((before_draw, previous[1], pc))
                        distinct[before_draw].add(byte)
                        if phase == "dispatch1" and previous[0] in WORK_PHASES:
                            path = (previous[0], previous[1], pc)
                            if path not in prefix_witness or prefix_witness[path][0] < previous[2]:
                                prefix_witness[path] = (previous[2], tick)
                readers[byte] = (phase, pc)
            if "W" in effect:
                previous = writers.get(byte)
                if previous and previous[0] != phase:
                    key = previous[0], phase, "store_then_store"
                    per_event.add((key, previous[1], pc))
                    distinct[key].add(byte)
                previous = readers.get(byte)
                if previous and previous[0] != phase:
                    key = previous[0], phase, "load_then_store"
                    per_event.add((key, previous[1], pc))
                    distinct[key].add(byte)
                writers[byte] = (phase, pc, tick)
        for key, source, destination in per_event:
            events[key] += 1
            contributors[key][source, destination] += 1

    primary = [
        source for source in ("scene", "dispatch0", "dispatch2")
        if any(producer == source and consumer == "dispatch1" and kind == "store_then_load"
               for producer, consumer, kind in distinct)
    ]
    pairs = [
        {
            "source_phase": source, "destination_phase": destination, "recorded_effect_order": kind,
            "distinct_bytes": len(distinct[source, destination, kind]),
            "observed_instruction_pairs": events[source, destination, kind],
            "highest_weight_instruction_pairs": [
                {"source_pc": hex(a), "destination_pc": hex(b), "observations": weight}
                for (a, b), weight in sorted(contributors[source, destination, kind].items(),
                                             key=lambda item: (-item[1], item[0]))[:3]
            ],
        }
        for source, destination, kind in sorted(distinct)
        if source in WORK_PHASES and destination in WORK_PHASES
    ]
    return {
        "recorded_memory": counts, "cross_phase_overlaps": pairs,
        "prior_work_phases_with_store_then_dispatch1_load": primary,
        "instructions_with_observed_incoming_dispatch1_store_load": sorted({
            hex(pc) for (source, destination, kind), paths in contributors.items()
            if source in WORK_PHASES and destination == "dispatch1" and kind == "store_then_load"
            for path in paths for pc in path
        }),
        "draw_free_prefix_elapsed_ns": {
            name: first_draw[name] - phase_cost[name] for name in WORK_PHASES if name in first_draw
        },
        "dispatch1_prefix_timing_of_latest_observed_store_per_instruction_pair": [
            {"source_phase": name, "source_pc": hex(source), "destination_pc": hex(destination),
             "store_to_source_phase_return_ns": phase_end[name] - store,
             "store_to_matching_load_ns": read - store,
             "receiver_entry_to_matching_load_ns": read - phase_cost["dispatch1"]}
            for (name, source, destination), (store, read) in sorted(prefix_witness.items())
        ],
    }


def read_case(case, baseline, artifacts, scope, effects, scope_name="scope-pcs.bin"):
    fixture = PHASE["VERIFY"](case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                              measurement_seconds=25, submission_logging=True)
    if (case / "frame-memory-mode.txt").read_text().split() != [
        "preparation-memory.bin", "preparation-draws.tsv", scope_name,
    ]:
        raise ValueError("The process did not verify its three recording paths")
    window = fixture["verified_gpu_window"]
    draws = read_draws(case)
    draw_times = [row[0] for row in draws]
    by_end, _ = PHASE["LIFE"]["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = PHASE["LIFE"]["read_frames"](case, window, by_end, False)
    submits = [frame.final.submit for frame in frames]
    gates = load(case / "memory-gates.json")
    if len(gates) != 3 or gates[0]["first"] or any(a["end"] != b["first"] for a, b in zip(gates, gates[1:])):
        raise ValueError("Expected three disjoint complete preparation calls")
    results = []
    with (case / "preparation-memory.bin").open("rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        count, armed, owner = struct.unpack_from("<QQQ", data)
        if (len(data) != ROW.size * (CAPACITY + 1) or count != gates[-1]["end"] or not 0 < count < CAPACITY
                or armed or owner):
            raise ValueError("The memory capture did not close cleanly")
        for gate in gates:
            rows, thread = read_gate(data, gate, scope)
            first, last = rows[0][1], rows[-1][1]
            index = bisect_left(submits, last)
            if not 1 <= index < len(frames) or submits[index - 1] >= first:
                raise ValueError("The complete call spans more than one verified output interval")
            earliest, rendering = phase_draws(rows, thread, draws, draw_times)
            results.append({
                "output_sequence": frames[index].sequence, "memory_ring_rows": len(rows),
                **rendering, **dependencies(rows, effects, earliest),
            })
    return {
        "verified_gpu_window": window, "verified_cast_rows": fixture["verified_cast_rows"],
        "world_readback_sha256": fixture["world_readback_sha256"], "complete_preparation_calls": results,
    }


def confirmation_scope(runs):
    selected = set()
    for run in runs:
        for frame in run["complete_preparation_calls"]:
            for relation in frame["cross_phase_overlaps"]:
                if (relation["destination_phase"] != "dispatch1"
                        or not relation["recorded_effect_order"].startswith("store_then_load")):
                    continue
                for pair in relation["highest_weight_instruction_pairs"]:
                    selected.update((int(pair["source_pc"], 16), int(pair["destination_pc"], 16)))
    if not 2 <= len(selected) <= 128:
        raise ValueError("Expected a small confirmation of the observed producer and consumer instructions")
    return sorted(selected)


def summarize(root, binary, prepare_confirmation=False, include_confirmation=False):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    original = load(HERE / "results/raid-native-5k-guest-profile.json")
    if sha(binary) != original["guest_image_sha256"]:
        raise ValueError("The dependency decoder needs the verified original i386 image")
    scratch = root / "frame-dependencies-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    expected = {key: baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")}
    if (restored != expected or sha(scratch / "runtime-source/ocerz") != artifacts["runtime_unsigned_sha256"]
            or sha(scratch / "renderer-build/libwinemetalgl.dylib") != artifacts["renderer_sha256"]
            or not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")
            or not (scratch / "gpu-tests.log").read_text().endswith("344 tests, 0 failed checks\n")):
        raise ValueError("The probe used unexpected artifacts or failed its tests")
    scope_path = scratch / "scope-pcs.bin"
    scope = read_scope(scope_path)
    effects = decode_effects(binary, scope)
    coverage = load(scratch / "scope.json")
    if coverage["instructions"] != len(scope):
        raise ValueError("The recorded scope count differs from the installed table")
    runs = [read_case(root / f"native-5k-frame-dependencies-{i}", baseline, artifacts, scope, effects) for i in (1, 2)]
    result = {
        "artifact_sha256": artifacts, "guest_sha256": original["guest_image_sha256"],
        "restored_reference_runtime": restored,
        "viewport": baseline["viewport"], "samples_per_pixel": baseline["multisample_count"],
        "i386_test_checks": 812, "renderer_tests_with_probe_disabled": 344,
        "instruction_scope": {**coverage, "pcs_sha256": sha(scope_path), "classified_static_operands": len(effects)},
        "address_selection": "Keep a flat access when ((address >> 6) ^ (address >> 13)) & 63 == 0.",
        "captures": runs,
    }
    if prepare_confirmation or include_confirmation:
        confirm = scratch / "confirm-pcs.bin"
        if prepare_confirmation and not confirm.exists():
            proposed = confirmation_scope(runs)
            confirm.write_bytes(struct.pack(f"<{len(proposed)}I", *proposed))
        pcs = sorted(read_scope(confirm))
        observed = {
            int(pc, 16) for run in runs for frame in run["complete_preparation_calls"]
            for pc in frame["instructions_with_observed_incoming_dispatch1_store_load"]
        }
        if len(pcs) > 128 or not set(pcs) <= observed:
            raise ValueError("The confirmation scope contains unobserved producer or consumer instructions")
        result["confirmation_scope"] = {"instructions": len(pcs), "pcs_sha256": sha(confirm),
                                        "instruction_addresses": [hex(pc) for pc in pcs]}
    if include_confirmation:
        confirm_pcs = set(pcs)
        case = read_case(root / "native-5k-frame-dependencies-confirmation", baseline, artifacts,
                         confirm_pcs, decode_effects(binary, confirm_pcs), "confirm-pcs.bin")
        result["confirmation_capture"] = case
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-confirmation", action="store_true")
    mode.add_argument("--include-confirmation", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable,
                               args.prepare_confirmation, args.include_confirmation), indent=2))
