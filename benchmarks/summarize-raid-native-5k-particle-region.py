"""Describe the complete mapped particle-fill region before changing its AArchX compiler."""

import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import subprocess

HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-guest-profile.py"))
GUEST = PROFILE["GUEST"]
CPU = run_path(str(HERE / "summarize-raid-cpu-trace.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify"]
ENTRY = 0x97C340
REGION = (ENTRY, 0x8832A0, 0x882F20, 0x882C80, 0x880C70, 0x877BB0)
# These two decoded functions have no FDE. Their final transfer precedes padding.
DECODED_ONLY = {0x8832A0: 0x883348, 0x877BB0: 0x877D45}
ANCHOR = 0x97CEF0
INSTRUCTION = re.compile(r"^\s*([0-9a-f]+):\s+([a-f0-9 ]+)\t(\S+)\s*(.*)")
ADDRESS = re.compile(r"^0x[0-9a-f]+$")
STOP = {"retl", "lretl", "ud2", "hlt", "int3"}


def load(path):
    return json.loads(path.read_text())


def bounds_for(ranges):
    starts = [first for first, _ in ranges]

    def containing(pc):
        i = bisect_right(starts, pc) - 1
        return starts[i] if i >= 0 and pc < ranges[i][1] else None

    return containing


def decode_region(binary, expected):
    decoded = {first: [] for first in REGION}
    in_text = False
    cmd = ["xcrun", "llvm-objdump", "--arch=i386", "-d", str(binary)]
    with subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE) as process:
        for line in process.stdout:
            if line.startswith("(") and " section" in line:
                in_text = line.strip() == "(__TEXT,__text) section"
            match = INSTRUCTION.match(line) if in_text else None
            if not match:
                continue
            pc = int(match[1], 16)
            for first, stop in expected.items():
                if first <= pc < stop:
                    args = match[4].split("##", 1)[0].strip()
                    target = int(args, 16) if ADDRESS.fullmatch(args) else None
                    decoded[first].append((pc, bytes.fromhex(match[2]), match[3], target))
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, cmd)
    for first, instructions in decoded.items():
        if not instructions or instructions[0][0] != first or any(
            pc + len(raw) != next_pc for (pc, raw, _, _), (next_pc, _, _, _) in zip(instructions, instructions[1:])
        ) or instructions[-1][0] + len(instructions[-1][1]) != expected[first]:
            raise ValueError(f"The region range at {first:#x} was not decoded contiguously")
    return decoded


def branch_kind(op):
    if op in STOP:
        return "return" if "ret" in op else "stop"
    if op in {"jmp", "jmpl", "ljmpl"}:
        return "jump"
    if op.startswith(("j", "loop")):
        return "conditional"
    if op.startswith("call"):
        return "call"
    return ""


def block_graph(decoded):
    decoded_pcs = {pc for instructions in decoded.values() for pc, _, _, _ in instructions}
    leaders = set(decoded)
    for instructions in decoded.values():
        for pc, raw, op, target in instructions:
            transfer = branch_kind(op)
            if transfer:
                if pc + len(raw) in decoded_pcs:
                    leaders.add(pc + len(raw))
                if target in decoded_pcs:
                    leaders.add(target)
    result = {}
    for first, instructions in decoded.items():
        blocks = []
        start = first
        count = 0
        for i, (pc, raw, op, target) in enumerate(instructions):
            count += 1
            after = pc + len(raw)
            transfer = branch_kind(op)
            if not transfer and after not in leaders and i + 1 < len(instructions):
                continue
            edges = []
            if transfer in {"call", "conditional", "jump"}:
                edges.append({"kind": transfer, "target": None if target is None else hex(target),
                              "inside_selected_region": target in decoded_pcs})
            if transfer in {"", "call", "conditional"}:
                edges.append({"kind": "continuation" if transfer == "call" else "fallthrough",
                              "target": hex(after), "inside_selected_region": after in decoded_pcs})
            if transfer in {"return", "stop"}:
                edges.append({"kind": transfer, "target": None, "inside_selected_region": False})
            blocks.append({"entry": hex(start), "end_exclusive": hex(after), "instructions": count,
                           "terminal_pc": hex(pc), "edges": edges})
            start = after
            count = 0
        result[first] = blocks
    block_entries = {block["entry"] for blocks in result.values() for block in blocks}
    if any(edge["inside_selected_region"] and edge["target"] not in block_entries
           for blocks in result.values() for block in blocks for edge in block["edges"]):
        raise ValueError("A linked region edge targets the middle of a compiled block")
    return result


def stack_paths(samples, containing, call_sites):
    total = sum(sample.weight for sample in samples)
    inclusive = 0
    wholly_inside = 0
    root_swaps = Counter()
    site_pairs = Counter()
    site_only = Counter()
    anchor_inclusive = anchor_exclusive = 0
    for row in samples:
        if not row.leaf:
            continue
        callers = []
        stack = [containing(row.leaf)]
        for pc in row.returns:
            if pc not in call_sites:
                break
            site = call_sites[pc]
            callers.append(site)
            stack.append(containing(site))
        if ANCHOR in stack:
            anchor_inclusive += row.weight
            if stack[0] == ANCHOR:
                anchor_exclusive += row.weight
        if ENTRY not in stack:
            continue
        inclusive += row.weight
        index = stack.index(ENTRY)
        path = stack[:index + 1]
        if all(entry in REGION for entry in path):
            wholly_inside += row.weight
        if index:
            root_swaps[callers[index - 1], stack[index - 1]] += row.weight
        for site, parent, callee in set(zip(callers[:index], stack[1:index + 1], stack[:index])):
            if parent in REGION:
                site_pairs[site, callee] += row.weight
        for site in set(callers[:index]):
            if containing(site) in REGION:
                site_only[site] += row.weight
    choices = [
        {"call_site": hex(pc), "sampled_callee": None if callee is None else hex(callee), "cpu_usec": weight,
         "fraction_of_site_attributed_weight": weight / site_only[pc]}
        for (pc, callee), weight in site_pairs.most_common(24)
    ]
    if not total or not wholly_inside or not inclusive or not choices:
        raise ValueError("The native 5K CPU profile has no verified stacks in the selected region")
    return {
        "sampled_cpu_usec": total,
        "dispatcher_weighted_inclusive_usec": anchor_inclusive,
        "dispatcher_weighted_exclusive_usec": anchor_exclusive,
        "grouped_fill_inclusive_cpu_usec": inclusive,
        "selected_path_cpu_usec": wholly_inside,
        "grouped_fill_share": inclusive / total,
        "selected_path_share": wholly_inside / total,
        "hottest_call_sites_and_observed_targets": choices,
        "largest_direct_subtree_at_root": [
            {"call_site": hex(pc), "sampled_entry": None if callee is None else hex(callee), "cpu_usec": weight}
            for (pc, callee), weight in root_swaps.most_common(5)
        ],
    }


def mapped_host_cost(case, baseline, containing):
    verified = VERIFY(case, case / "graphics-settings.lua", measurement_seconds=25)
    selected = load(HERE / "results/raid-native-5k-bounds-inline-ab.json")["restored_reference_artifact_sha256"]
    if (verified["graphics"]["issues"] or verified["graphics"]["actual"] != baseline["graphics"]["actual"]
            or verified["artifact_sha256"] != selected):
        raise ValueError("The JIT code map did not run the unmodified 5K reference")
    window = verified["verified_gpu_window"]
    pid = window["pid"]
    witness = load(case / "trace-witness.json")["cpu"]
    if (witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or witness["template"] != "Time Profiler" or witness["requested_seconds"] != 6
            or not witness["begin_uptime_ns"] < witness["end_uptime_ns"]):
        raise ValueError("The code inventory and CPU trace do not belong to the same process")
    header = re.compile(r"^BLOCK rip=(0x[0-9a-f]+) host=(0x[0-9a-f]+) words=(\d+) .* epilogue_words=(\d+) ")
    labels = re.compile(r"^  LABELS body_entry=(-?\d+) ")
    word_line = re.compile(r"^    ([a-f0-9]{8})$")
    spans = []
    words_by_start = {}
    block_words = None
    candidate = None
    with (case / f"jit.{pid}").open() as source:
        for line in source:
            if match := header.match(line):
                guest, host = int(match[1], 16), int(match[2], 16)
                candidate = guest, host, int(match[3]), int(match[4])
                block_words = None
            elif candidate and (match := labels.match(line)):
                guest, host, count, epilogue = candidate
                body = int(match[1])
                if not 0 <= epilogue <= count or body >= count:
                    raise ValueError("Inconsistent generated JIT range")
                entry = containing(guest)
                spans.append((host, host + 4 * count, host + 4 * max(0, body), host + 4 * (count - epilogue), entry))
                if entry in REGION:
                    block_words = words_by_start.setdefault(host, [])
                candidate = None
            elif block_words is not None and (match := word_line.match(line)):
                block_words.append(int(match[1], 16))
    spans.sort()
    if not spans or any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        raise ValueError("The recorded host JIT ranges were reused or are missing")
    starts = [row[0] for row in spans]
    cpu_weight = 0
    functions = Counter()
    phases = Counter()
    sampled_words = Counter()
    columns = {"thread", "thread-state", "weight", "stack"}
    for row in CPU["read_table"](case / "time-profile.xml", "time-profile", columns):
        if not CPU["is_main_thread"](row["thread"][0], pid) or row["thread-state"][1] != "Running":
            continue
        weight = int(row["weight"][1])
        cpu_weight += weight
        if not row["stack"] or not row["stack"][0][0]:
            continue
        ip = int(row["stack"][0][0], 16) & ~3
        i = bisect_right(starts, ip) - 1
        if i < 0:
            continue
        start, stop, body, epilogue, guest_entry = spans[i]
        if ip >= stop or guest_entry not in REGION:
            continue
        functions[hex(guest_entry)] += weight
        phases["before_body_entry" if ip < body else "epilogue" if ip >= epilogue else "translated_body"] += weight
        words = words_by_start[start]
        if len(words) != (stop - start) // 4:
            raise ValueError("An executed region block has an incomplete instruction dump")
        sampled_words[words[(ip - start) // 4]] += weight
    if not cpu_weight or not functions:
        raise ValueError("No main-thread CPU samples in the selected generated bodies")
    native = PROFILE["MIXED"]["host_instructions"](set(sampled_words))
    operations = Counter()
    state_memory = 0
    control = 0
    for word, weight in sampled_words.items():
        mnemonic, operands = native[word]
        operations[mnemonic] += weight
        if mnemonic.startswith(("ld", "st")) and re.search(r"\[x20(?:,|\])", operands):
            state_memory += weight
        if mnemonic in {"b", "br", "blr", "bl", "ret", "cbz", "cbnz", "tbz", "tbnz"} or mnemonic.startswith("b."):
            control += weight
    return {
        "verified_gpu_window": window, "trace_witness": witness,
        "mapped_host_blocks_in_region": sum(row[-1] in REGION for row in spans),
        "main_thread_running_sample_weight_ns": cpu_weight,
        "mapped_region_sample_weight_ns_by_function": functions,
        "mapped_region_sample_weight_ns_by_native_span": phases,
        "sample_weight_on_cpu_state_loads_and_stores_ns": state_memory,
        "sample_weight_on_host_control_transfer_instructions_ns": control,
        "top_host_mnemonics_by_sample_weight_ns": dict(operations.most_common(12)),
        "mapped_region_running_share": sum(functions.values()) / cpu_weight,
    }


def summarize(root, binary, full_graph, jit_capture):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    expected = load(HERE / "results/raid-native-5k-guest-profile.json")
    guest_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    if guest_sha != expected["guest_image_sha256"]:
        raise ValueError("The guest image is not the one used in the fixed 5K raid")
    ranges = sorted(GUEST["read_unwind_ranges"](binary) + list(DECODED_ONLY.items()))
    if any(a[1] > b[0] for a, b in zip(ranges, ranges[1:])):
        raise ValueError("An explicitly decoded helper overlaps an unwind range")
    ends = dict(ranges)
    region = {first: ends[first] for first in REGION}
    containing = bounds_for(ranges)
    decoded = decode_region(binary, region)
    graph = block_graph(decoded)
    captures = [PROFILE["read_run"](root / f"native-5k-guest-profile-{i}", baseline, expected["artifact_sha256"])
                for i in (1, 2)]
    pc_returns = {pc for _, samples, _ in captures for row in samples for pc in row.returns}
    call_sites = GUEST["find_i386_call_sites"](binary, pc_returns)
    runs = []
    for report, samples, _ in captures:
        run = report["verified_gpu_window"]
        measured = stack_paths(samples, containing, call_sites)
        measured["selected_path_cpu_ms_per_completed_output"] = measured["selected_path_cpu_usec"] / (1000 * run["verified_completed_renders"])
        runs.append({"verified_gpu_window": run, **measured})
    functions = []
    for first in REGION:
        blocks = graph[first]
        linked = [edge for block in blocks for edge in block["edges"] if edge["inside_selected_region"]]
        edges = Counter(edge["kind"] for block in blocks for edge in block["edges"] if not edge["inside_selected_region"])
        row = {
            "entry": hex(first), "end_exclusive": hex(region[first]),
            "decoded_code_sha256": hashlib.sha256(b"".join(raw for _, raw, _, _ in decoded[first])).hexdigest(),
            "decoded_instructions": len(decoded[first]), "basic_blocks": len(blocks),
            "internal_static_edges": len(linked), "potential_exit_or_external_call_edges_by_kind": edges,
        }
        if full_graph:
            row["blocks"] = blocks
        functions.append(row)
    summary = {"i386_executable_sha256": guest_sha, "region_entry": hex(ENTRY), "functions": functions, "profiles": runs}
    if jit_capture is not None:
        summary["fresh_host_code_profile"] = mapped_host_cost(jit_capture, baseline, containing)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--graph", action="store_true", help="Include the input basic blocks and their edges")
    parser.add_argument("--jit-capture", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.graph, args.jit_capture), indent=2))
