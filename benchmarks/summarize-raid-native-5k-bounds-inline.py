"""Verify the generated bounds loop and paired native 5K raid timings."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
STAGE = run_path(str(HERE / "summarize-raid-native-5k-bounds-stage.py"))
VERIFY = STAGE["PROFILE"]["VERIFY"]
COUNTER = re.compile(r"ocerz: inline bounds compare matched=(\d+) mismatched=(\d+) eligible=(\d+)")
EMITTED = "inline bounds body emitted"
METRICS = STAGE["METRICS"]
CPU = STAGE["NATIVE_CPU"]["CPU"]


def load(path):
    return json.loads(path.read_text())


def read_case(case, mode, baseline, artifacts, seconds):
    run = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=seconds)
    if (case / "bounds-inline-mode.txt").read_text().split() != [str(mode), "off"]:
        raise ValueError(f"The process mode or translation cache differs in {case.name}")
    log = (case / "client.log").read_text()
    if ((EMITTED in log) != (mode == 1) or bool(COUNTER.search(log)) != (mode == 2)
            or "inline bounds mismatch " in log):
        raise ValueError(f"Wrong inline-bounds mode or failed comparison in {case.name}")
    ticks = STAGE["gpu_ticks"](case, run["verified_gpu_window"])
    return run, log, ticks


def observe_comparisons(case, log, ticks):
    witness = load(case / "comparison-gate.json")
    start, stop = witness["start"], witness["end"]
    if not (ticks[0] < start["before_uptime_ns"] <= start["after_uptime_ns"] < stop["before_uptime_ns"]
            <= stop["after_uptime_ns"] < ticks[-1]):
        raise ValueError("The comparison observations do not fall inside the 5K verification window")
    lines = [line for line in log.splitlines() if COUNTER.fullmatch(line)]
    counts = [tuple(map(int, COUNTER.fullmatch(line).groups())) for line in lines]
    if not counts or any(
        mismatched or eligible < 64 * matched for matched, mismatched, eligible in counts
    ) or counts[-1][0] < 4096:
        raise ValueError("The generated instructions did not match the original loop")
    first, last = (lines.index(edge["counter_row"]) for edge in (start, stop))
    if first >= last:
        raise ValueError("The comparison counter did not advance in the warmed raid")
    start_count, stop_count = counts[first], counts[last]
    return {
        "gate_witness": witness,
        "gpu_completions_between_observations": sum(start["after_uptime_ns"] < tick < stop["before_uptime_ns"] for tick in ticks),
        "matches_between_counter_rows": stop_count[0] - start_count[0],
        "eligible_entries_between_counter_rows": stop_count[2] - start_count[2],
        "last_logged_counts": dict(zip(("matched", "mismatched", "eligible"), counts[-1])),
    }


def math_ranges(path):
    header = re.compile(r"^BLOCK rip=0x740d73 host=(0x[0-9a-f]+) words=(\d+) ")
    edge = re.compile(r"^  EDGE -> 0x740df0 kind=\d+ pin_class=3 side=0 pb=\+(\d+) ", re.M)
    original = re.compile(r"^  INSN 0 off=(\d+) ", re.M)
    ranges = []
    for block in re.split(r"(?m)(?=^BLOCK )", path.read_text()):
        record = header.match(block)
        resume = edge.search(block)
        if not record or not resume:
            continue
        base, size = int(record[1], 16), int(record[2])
        words = [int(word, 16) for word in re.findall(r"(?m)^    ([a-f0-9]{8})$", block)]
        end = int(resume[1])
        if len(words) != size or not 0 < end < size:
            raise ValueError("The native bounds block dump is incomplete")
        operations = [word & 0xffe0fc00 for word in words[:end]]
        if any(operations.count(op) != count for op, count in
               ((0x6e20dc00, 6), (0x4e20d400, 6), (0x6ea0e400, 3))):
            raise ValueError("The generated bounds body lacks its ordered vector arithmetic")
        begin = operations.index(0x6e20dc00)
        if any((word & 0xfc000000) == 0x94000000 or (word & 0xfffffc1f) == 0xd63f0000
               for word in words[begin:end]):
            raise ValueError("Unexpected native call in the generated bounds arithmetic")
        scalar = original.search(block)
        if not scalar:
            raise ValueError("The original instruction offset is missing")
        # The first guard branches to the scalar loop when the pinned ESI is nonzero.
        guards = []
        for index, word in enumerate(words[:begin]):
            if word & 0xff00001f != 0x3500001b:
                continue
            displacement = (word >> 5) & 0x7ffff
            if displacement & 0x40000:
                displacement -= 0x80000
            if index + displacement == int(scalar[1]):
                guards.append(index)
        if len(guards) != 1:
            raise ValueError("Could not identify the beginning of the generated guards")
        ranges.append((base + 4 * guards[0], base + 4 * begin, base + 4 * end))
    if not ranges:
        raise ValueError("No native vector body and direct epilogue edge in the JIT dump")
    return ranges


def verify_execution(case, baseline, artifacts):
    run, _, ticks = read_case(case, 1, baseline, artifacts, 25)
    pid = run["verified_gpu_window"]["pid"]
    witness = load(case / "after-window-cpu-witness.json")
    flags = load(case / "jit-disassembly-flags.json")
    if (witness["attach_pid"] != pid or witness["requested_seconds"] != 6
            or witness["returncode"] or not witness["trace_exists"]
            or witness["last_verified_gpu_completion_ns"] != ticks[-1]
            or not ticks[-1] < witness["begin_uptime_ns"] < witness["end_uptime_ns"]
            or flags != {"OCERZ_JITDIS": str(case / "jit"), "OCERZ_JITDIS_LO": "0x740d73",
                         "OCERZ_JITDIS_HI": "0x740d74"}):
        raise ValueError("The execution trace does not follow the verified native 5K run")
    spans = math_ranges(case / f"jit.{pid}")
    collected = Counter()
    guard_weight = 0
    total = 0
    columns = {"thread", "weight", "thread-state", "stack"}
    for row in CPU["read_table"](case / "time-profile.xml", "time-profile", columns):
        if not CPU["is_main_thread"](row["thread"][0], pid) or row["thread-state"][1] != "Running":
            continue
        weight = int(row["weight"][1])
        total += weight
        frames = row["stack"]
        if not frames or not frames[0][0] or frames[0][2]:
            continue
        pc = int(frames[0][0], 16) & ~3
        if any(first <= pc < end for _, first, end in spans):
            collected[pc] += weight
        elif any(guard <= pc < first for guard, first, _ in spans):
            guard_weight += weight
    if not total or not collected:
        raise ValueError("No CPU sample reached the generated vector body")
    return {
        "verified_fixture": run,
        "recording": witness,
        "validated_vector_block_variants": len(spans),
        "arithmetic_and_output_word_counts": [(end - first) // 4 for _, first, end in spans],
        "guard_and_setup_word_counts": [(first - guard) // 4 for guard, first, _ in spans],
        "sampled_arithmetic_and_output_instruction_addresses": len(collected),
        "weighted_main_thread_running_ns": total,
        "weight_in_generated_guards_and_setup_ns": guard_weight,
        "weight_in_generated_vector_body_ns": sum(collected.values()),
    }


def summarize(root, binary, compare_only, timing_only):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    reference = load(HERE / "results/raid-native-5k-bounds-stage-ab.json")
    old = reference["restored_reference_artifact_sha256"]
    scratch = root / "bounds-inline-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    tests = re.fullmatch(r"test_m32: (\d+) checks, 0 failed", (scratch / "general.log").read_text().splitlines()[-1])
    guest_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    if (not tests or old != restored or artifacts["renderer_sha256"] != old["renderer_sha256"]
            or guest_hash != reference["i386_executable_sha256"]):
        raise ValueError("The tested or restored artifacts did not match the benchmark")
    case = root / "native-5k-bounds-inline-compare"
    compare, log, ticks = read_case(case, 2, baseline, artifacts, 25)
    result = {
        "artifact_sha256": artifacts,
        "i386_executable_sha256": guest_hash,
        "restored_reference_artifact_sha256": restored,
        "general_i386_checks_passed": int(tests[1]),
        "verified_comparison_fixture": compare,
        "live_comparison": observe_comparisons(case, log, ticks),
        "bounds_code_fnv1a64": "e4893ebfd993282a",
    }
    if compare_only:
        return result

    if not timing_only:
        result["native_execution_witness"] = verify_execution(root / "native-5k-bounds-inline-emission", baseline, artifacts)
    runs = []
    for index, mode in enumerate((0, 1, 1, 0), 1):
        case = root / f"native-5k-bounds-inline-{index}-{mode}"
        run, _, _ = read_case(case, mode, baseline, artifacts, 60)
        runs.append({"mode": mode, "gpu_window": run["verified_gpu_window"],
                     "world_readback_sha256": run["world_readback_sha256"], "verified_cast_rows": run["verified_cast_rows"]})
    return {
        **result,
        "runs_in_capture_order": runs,
        "medians_by_mode": {mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode)
                                   for metric in METRICS} for mode in (0, 1)},
        "paired_enabled_minus_disabled": [
            {metric: runs[candidate]["gpu_window"][metric] - runs[control]["gpu_window"][metric] for metric in METRICS}
            for control, candidate in ((0, 1), (3, 2))
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--compare-only", action="store_true")
    scope.add_argument("--timing-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.compare_only, args.timing_only), indent=2))
