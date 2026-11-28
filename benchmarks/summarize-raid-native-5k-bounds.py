"""Verify native 5K bounds records and compute the CPU budget of the original routine."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import struct

HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-guest-profile.py"))
READ_GPU = run_path(str(HERE / "summarize-raid-frame-tail.py"))["rows"]
RECORD = struct.Struct("<QQQ36I")
ENTRY, RETURN = 0x740D50, 0x740DF7
BOUNDS_STRIDE = 257
BOUNDS_CAPACITY = 32768


def read_json(path):
    return json.loads(path.read_text())


def routine_cost(root, baseline, profile):
    costs = []
    for i in (1, 2):
        case = root / f"native-5k-guest-profile-{i}"
        verified, samples, _ = PROFILE["read_run"](case, baseline, profile["artifact_sha256"])
        total = sum(row.weight for row in samples)
        matching = [row for row in samples if ENTRY <= row.leaf <= RETURN]
        weight = sum(row.weight for row in matching)
        if not total or not weight:
            raise ValueError(f"Missing weighted bounds samples in {case.name}")
        window = verified["verified_gpu_window"]
        costs.append({
            "verified_gpu_window": window,
            "exclusive_samples": len(matching),
            "exclusive_cpu_usec": weight,
            "total_sampled_cpu_usec": total,
            "exclusive_share_of_sampled_cpu": weight / total,
            "exclusive_weighted_cpu_ms_per_completed_output": weight / (1000 * window["verified_completed_renders"]),
        })
    return costs


def capture_gate(case, window):
    witness = read_json(case / "bounds-witness.json")
    before, begin, end = (witness[key] for key in ("before_gate_ns", "after_gate_ns", "end_selection_ns"))
    stream = (window["pid"], window["stream"])
    first, last = window["first_sequence"], window["last_sequence"]
    completions = [(sequence, tick) for pid, channel, sequence, tick, _, _ in
                   (tuple(map(int, fields)) for fields in READ_GPU(case / "gpu.ns", 6))
                   if (pid, channel) == stream and first <= sequence <= last]
    ticks = [tick for _, tick in completions]
    if ([sequence for sequence, _ in completions] != list(range(first, last + 1))
            or len(ticks) != window["verified_completed_renders"]
            or any(a >= b for a, b in zip(ticks, ticks[1:]))
            or not ticks[0] < before <= begin < end < ticks[-1]
            or witness["pid"] != stream[0] or witness["sample_stride"] != BOUNDS_STRIDE
            or witness["record_bytes"] != RECORD.size):
        raise ValueError("The bounds capture did not occur inside the verified 5K window")
    rows = list(RECORD.iter_unpack((case / "bounds.bin").read_bytes()))
    if not rows or len(rows) > BOUNDS_CAPACITY:
        raise ValueError("Missing or oversized bounds recording")
    previous, previous_end = 0, 0
    for ordinal, start, stop, stack, caller, *words in rows:
        if ordinal <= previous or ordinal % BOUNDS_STRIDE or not previous_end <= start <= stop or not stack or not caller or words[-1]:
            raise ValueError("Invalid ordinal, timer, or stack in bounds recording")
        previous, previous_end = ordinal, stop
    gate = [row for row in rows if begin <= row[1] <= row[2] <= end]
    if len(gate) < 1000:
        raise ValueError("Missing bounds packets inside the warmed recording gate")
    first_row, last_row = gate[0], gate[-1]
    elapsed = last_row[2] - first_row[1]
    if elapsed < 7_000_000_000:
        raise ValueError("The bounds ring did not span the expected warmed scene interval")
    gated_completions = sum(first_row[1] < tick < last_row[2] for tick in ticks)
    caller_groups = Counter(row[4] for row in gate)
    return {
        **witness,
        "records_in_file": len(rows),
        "record_capacity_reached": len(rows) == BOUNDS_CAPACITY,
        "recorded_pairs_in_gate": len(gate),
        "first_to_last_record_ns": elapsed,
        "verified_gpu_completions_between_record_endpoints": gated_completions,
        "probe_entries_between_selected_ordinals": last_row[0] - first_row[0],
        "record_counts_by_i386_return_pc": {hex(pc): count for pc, count in caller_groups.most_common()},
        "distinct_numeric_inputs": len({row[11:32] for row in gate}),
        "consecutive_pairs_with_equal_numeric_inputs": sum(left[11:32] == right[11:32] for left, right in zip(gate, gate[1:])),
    }


def summarize(root, binary):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    profile = read_json(HERE / "results/raid-native-5k-guest-profile.json")
    selected = read_json(HERE / "results/raid-native-5k-guarded-descriptor.json")["verified_fixture"]
    guest_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    if guest_hash != profile["guest_image_sha256"]:
        raise ValueError("The local game executable differs from the sampled i386 image")
    scratch = root / "scene-span-5k"
    case = root / "native-5k-bounds-probe"
    artifacts = read_json(case / "artifact-sha256.json")
    restored = read_json(scratch / "restored-runtime.json")
    if restored != selected["artifact_sha256"] or restored["renderer_sha256"] != artifacts["renderer_sha256"]:
        raise ValueError("The selected renderer or restored signed runtime differs")
    checks = re.fullmatch(r"test_m32: (\d+) checks, 0 failed", (scratch / "general.log").read_text().splitlines()[-1])
    if not checks:
        raise ValueError("The diagnostic build's general i386 checks did not pass")
    verified = PROFILE["VERIFY"](case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=25)
    gate = capture_gate(case, verified["verified_gpu_window"])
    replay, sanitized = (read_json(scratch / name) for name in ("replay.json", "replay-sanitized.json"))
    fields = ("selected", "matches", "alias", "other_float_controls_or_nonfinite", "output_words", "checksum")
    if any(replay[key] != sanitized[key] for key in fields):
        raise ValueError("The ordinary and sanitized replays disagree")
    for result in (replay, sanitized):
        if (result["selected"] != gate["recorded_pairs_in_gate"]
                or result["matches"] + result["alias"] + result["other_float_controls_or_nonfinite"] != result["selected"]
                or result["matches"] * 6 != result["output_words"]
                or result["matches"] <= 0
                or result["order"] != ["scalar", "vector", "vector", "scalar"]
                or not all(ns > 0 for ns in result["thread_cpu_nanoseconds_per_call"])):
            raise ValueError("The ordered bounds replay did not match its selected data")
    return {
        "i386_executable_sha256": guest_hash,
        "original_bounds_span": {"entry": hex(ENTRY), "inclusive_return": hex(RETURN), "fnv1a64": "e4893ebfd993282a"},
        "verified_fixture": verified,
        "restored_artifact_sha256": restored,
        "general_i386_checks_passed": int(checks[1]),
        "independent_weighted_i386_profiles": routine_cost(root, baseline, profile),
        "capture_gate": gate,
        "host_only_replay": replay,
        "address_and_undefined_behavior_sanitized_replay": sanitized,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
