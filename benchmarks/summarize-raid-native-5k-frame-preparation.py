"""Measure the large native 5K frame-preparation branch without counting nested samples twice."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from runpy import run_path

HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-guest-profile.py"))
GUEST = PROFILE["GUEST"]
MIXED = PROFILE["MIXED"]
PARENT = 0x61C110
PRIMARY_SITE = 0x61C482
DISPATCH_SITES = {0x61C512, 0x61C57A, 0x61C5A5}
ROOTS = (0x73F8E0, 0x97DBC0)
SITES = {
    0x6227B8: 0x621B20, 0x6227C5: PARENT,
    PRIMARY_SITE: 0x721DB0, 0x721DC3: ROOTS[0],
    **dict.fromkeys(DISPATCH_SITES, ROOTS[1]),
}
GROUP_NAMES = ("scene_pass", "item_dispatch", "remaining_parent")
CONTROL = {"b", "bl", "br", "blr", "ret", "cbz", "cbnz", "tbz", "tbnz"}


def load(path):
    return json.loads(path.read_text())


def entry_at(ranges):
    starts = [start for start, _ in ranges]

    def lookup(pc):
        i = bisect_right(starts, pc) - 1
        return starts[i] if i >= 0 and pc < ranges[i][1] else None

    return lookup


def verified_captures(root, reference):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    old = load(root / "guest-5k-profile/artifact-sha256.json")
    new = load(root / "frame-preparation-5k/artifact-sha256.json")
    restored = load(root / "frame-preparation-5k/restored-runtime.json")
    expected_runtime = {key: baseline["artifact_sha256"][key]
                        for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")}
    if old != new or old != reference["artifact_sha256"] or restored != expected_runtime:
        raise ValueError("The two captures used different runtime or renderer artifacts")
    runs = []
    for name in ("native-5k-guest-profile", "native-5k-frame-preparation-profile"):
        for index in (1, 2):
            case = root / f"{name}-{index}"
            verified, rows, periods = PROFILE["read_run"](case, baseline, old)
            runs.append((case.name, verified, rows, periods))
    return runs, new


def classified_instructions(row, guest_ops, host_ops):
    guest_op, guest_args = guest_ops.get(row.leaf, ("unknown", ""))
    arm, args = host_ops[row.host_instruction]
    if arm.startswith(("ld", "st")) and MIXED["CPU_STATE_MEMORY"].search(args):
        return "direct_cpu_state_memory"
    if arm in CONTROL or arm.startswith("b."):
        return "arm64_control_transfer"
    if PROFILE["movl_address_calculation"](guest_op, guest_args, arm, args):
        return "movl_displacement_address"
    return "other_sampled_work"


def summarize_one(verified, rows, periods, calls, entry, guest_ops, host_ops, critical):
    window = verified["verified_gpu_window"]
    completions = window["verified_completed_renders"]
    denominator = completions * 1000
    total = sum(row.weight for row in rows)
    parent_samples = 0
    main_roots = Counter()
    by_site = Counter()
    by_phase = defaultdict(Counter)
    hot_in_phase = defaultdict(Counter)
    time_hosts = defaultdict(Counter)
    cpu_state_offsets = Counter()
    missing_leaf_ranges = defaultdict(Counter)
    ancestry_overlap = 0
    for row in rows:
        if not row.leaf:
            continue
        stack = [(entry(row.leaf), None)]
        for return_address in row.returns:
            if return_address not in calls:
                break
            site = calls[return_address]
            stack.append((entry(site), site))
        members = {first for first, _ in stack}
        for first in members.intersection(ROOTS):
            main_roots[first] += row.weight
        ancestry_overlap += row.weight if set(ROOTS).issubset(members) else 0

        parent_index = next((i for i, (first, _) in enumerate(stack) if first == PARENT), None)
        if parent_index is None:
            continue
        parent_samples += row.weight
        site = stack[parent_index][1]
        child = stack[parent_index - 1][0] if parent_index else None
        by_site[(site, child)] += row.weight
        group = ("scene_pass" if site == PRIMARY_SITE else
                 "item_dispatch" if site in DISPATCH_SITES else "remaining_parent")
        classification = classified_instructions(row, guest_ops, host_ops)
        by_phase[group][classification] += row.weight
        hot_in_phase[group][stack[0][0]] += row.weight
        time_hosts[group][host_ops[row.host_instruction][0]] += row.weight
        if classification == "direct_cpu_state_memory":
            match = MIXED["CPU_STATE_MEMORY"].search(host_ops[row.host_instruction][1])
            cpu_state_offsets[int(match[1] or "0", 0)] += row.weight
        if stack[0][0] is None:
            missing_leaf_ranges[group][stack[1][1]] += row.weight

    if not parent_samples or not all(main_roots[root] for root in ROOTS):
        raise ValueError("The sampler did not validate both frame-preparation roots")
    totals = {}
    for group in GROUP_NAMES:
        category = by_phase[group]
        subtotal = sum(category.values())
        totals[group] = {
            "weighted_cpu_ms_per_completion": subtotal / denominator,
            "share_of_all_sampled_cpu": subtotal / total,
            "weighted_cpu_ms_by_host_instruction_class": {key: value / denominator for key, value in category.items()},
            "largest_exclusive_guest_ranges": [
                {"entry": hex(pc) if pc else None, "weighted_cpu_ms_per_completion": weight / denominator}
                for pc, weight in hot_in_phase[group].most_common(8)
            ],
            "largest_arm64_mnemonics": [
                {"mnemonic": mnemonic, "weighted_cpu_ms_per_completion": weight / denominator}
                for mnemonic, weight in time_hosts[group].most_common(10)
            ],
            "unwind_unmapped_leaf_cpu_ms_per_completion": hot_in_phase[group][None] / denominator,
            "nearest_call_sites_for_unwind_unmapped_leaves": [
                {"call_site": hex(site), "static_direct_target": direct_call_target(guest_ops.get(site)),
                 "weighted_cpu_ms_per_completion": weight / denominator}
                for site, weight in missing_leaf_ranges[group].most_common(6)
            ],
        }
    modeled_direct = sum(phase["direct_cpu_state_memory"] + phase["arm64_control_transfer"]
                         for phase in by_phase.values()) / denominator
    ideal_phase_overlap = min(totals[group]["weighted_cpu_ms_per_completion"] for group in GROUP_NAMES[:2])
    return {
        "verified_gpu_window": window, "verified_cast_rows": verified["verified_cast_rows"],
        "hot_sampler_periods": periods, "samples": len(rows),
        "all_sampled_cpu_ms_per_completion": total / denominator,
        "parent_sampled_cpu_ms_per_completion": parent_samples / denominator,
        "sampled_root_membership_ms_per_completion": {hex(r): main_roots[r] / denominator for r in ROOTS},
        "sampled_membership_in_both_roots_ms_per_completion": ancestry_overlap / denominator,
        "parent_by_disjoint_site": [
            {"call_site": hex(site) if site else None, "observed_child": hex(child) if child else None,
             "weighted_cpu_ms_per_completion": weight / denominator}
            for (site, child), weight in by_site.most_common(16)
        ],
        "phase_partition": totals,
        "largest_direct_cpu_state_access_offsets": [
            {"byte_offset": offset, "weighted_cpu_ms_per_completion": weight / denominator}
            for offset, weight in cpu_state_offsets.most_common(12)
        ],
        "model": {
            "observed_state_and_control_ms_per_completion": modeled_direct,
            "ideal_fps_after_removing_that_sampled_weight_with_gpu_unchanged": 1000 / max(
                critical["gpu_ms"], critical["cpu_ms"] - modeled_direct),
            "optimistic_overlap_if_both_large_phases_were_independent_ms": ideal_phase_overlap,
            "ideal_fps_if_that_overlap_was_possible_with_gpu_unchanged": 1000 / max(
                critical["gpu_ms"], critical["cpu_ms"] - ideal_phase_overlap),
            "ideal_fps_if_entire_parent_cost_disappeared_with_gpu_unchanged": 1000 / max(
                critical["gpu_ms"], critical["cpu_ms"] - parent_samples / denominator),
        },
    }


def direct_call_target(operation):
    if operation and operation[0] == "calll":
        operand = operation[1].split()[0]
        if operand.startswith("0x"):
            return operand
    return None


def summarize(root, binary):
    reference = load(HERE / "results/raid-native-5k-guest-profile.json")
    image_sha256 = hashlib.sha256(binary.read_bytes()).hexdigest()
    if image_sha256 != reference["guest_image_sha256"]:
        raise ValueError("The supplied i386 image differs from the native 5K capture")
    captures, artifacts = verified_captures(root, reference)
    selected_rows = [row for _, _, samples, _ in captures for row in samples if row.leaf]
    calls = GUEST["find_i386_call_sites"](binary, {pc for row in selected_rows for pc in row.returns})
    guest_ops = MIXED["guest_instructions"](binary, {row.leaf for row in selected_rows} | set(calls.values()) | set(SITES))
    for site, target in SITES.items():
        if direct_call_target(guest_ops[site]) != hex(target):
            raise ValueError(f"The recorded i386 call boundary changed at {site:#x}")
    host_ops = MIXED["host_instructions"]({row.host_instruction for row in selected_rows})
    entry = entry_at(GUEST["read_unwind_ranges"](binary))
    # From the clean CPU clock run and the verified native 5K Metal trace.
    # These resources overlap. The modeled throughput uses the slower one.
    critical_name = "raid-native-5k-critical-path.json"
    timing = load(HERE / "results" / critical_name)
    critical = {
        "cpu_ms": timing["clocked_overlap"]["phase_distributions_ns"]["main_thread_running_ns"]["mean"] / 1e6,
        "gpu_ms": timing["primary_metal_trace"]["metrics"]["client_gpu_active_ns"]["mean"] / 1e6,
        "source": critical_name,
    }
    return {
        "native_5k_client_sha256": image_sha256, "profiling_artifacts": artifacts,
        "viewport": reference["viewport"], "samples_per_pixel": reference["multisample_count"],
        "parent_guest_entry": hex(PARENT), "measured_cpu_gpu_inputs": critical,
        "static_guest_call_targets": {hex(site): hex(target) for site, target in sorted(SITES.items())},
        "captures": {name: summarize_one(verified, rows, periods, calls, entry, guest_ops, host_ops, critical)
                     for name, verified, rows, periods in captures},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
