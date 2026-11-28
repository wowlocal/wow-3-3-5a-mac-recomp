"""Verify the fused scene bounds stage and compare four native 5K timing windows."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-guest-profile.py"))
NATIVE_CPU = run_path(str(HERE / "summarize-raid-native-5k-profile.py"))
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")
COMPARE_ROW = re.compile(r"ocerz: bounds stage compare matched=(\d+) mismatched=(\d+) declined=(\d+)")
ACTIVE = "native bounds stage active"
BEGIN, END = 0x702C9B, 0x702D3D
CALL_SITES = {0x702C9B, 0x702CBA, 0x702D38}
RETURN_SITES = {0x702CA0, 0x702CBF, 0x702D3D}


def read_json(path):
    return json.loads(path.read_text())


def gpu_ticks(case, window, through_uptime_ns=None):
    first, timed_last = window["first_sequence"], window["last_sequence"]
    rows = [tuple(map(int, fields)) for fields in LIFE["rows"](case / "gpu.ns", 6)]
    stream = [row for row in rows if row[:2] == (window["pid"], window["stream"]) and first <= row[2]]
    last = timed_last
    if through_uptime_ns is not None:
        last = next((row[2] for row in stream if row[2] >= timed_last and row[3] > through_uptime_ns), 0)
    stream = [row for row in stream if row[2] <= last]
    ticks = [row[3] for row in stream]
    if (last < timed_last or [row[2] for row in stream] != list(range(first, last + 1))
            or sum(row[2] <= timed_last for row in stream) != window["verified_completed_renders"]
            or any(a >= b for a, b in zip(ticks, ticks[1:]))
            or any(row[4] <= 0 or row[5] != (5120 << 32 | 2880) for row in stream)):
        raise ValueError("The raw GPU stream differs from its verified native 5K window")
    return ticks


def read_case(case, mode, baseline, artifacts, duration):
    report = PROFILE["VERIFY"](case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=duration)
    if (case / "bounds-stage-mode.txt").read_text().split() != [str(mode), "off"]:
        raise ValueError(f"The runtime bounds stage mode differs in {case.name}")
    log = (case / "client.log").read_text()
    if (ACTIVE in log) != (mode == 1) or bool(COMPARE_ROW.search(log)) != (mode == 2) or "bounds stage mismatch " in log:
        raise ValueError(f"Wrong or failed stage activation in {case.name}")
    ticks = gpu_ticks(case, report["verified_gpu_window"])
    return report, log, ticks


def comparison_gate(case, log, window):
    rows = [line for line in log.splitlines() if COMPARE_ROW.fullmatch(line)]
    counts = [tuple(map(int, COMPARE_ROW.fullmatch(line).groups())) for line in rows]
    if not counts or counts[-1][0] < 65536 or any(count[1] for count in counts):
        raise ValueError("The original scene bounds stage lacks an exact live comparison")
    gate = read_json(case / "comparison-gate.json")
    start, end = gate["start"], gate["end"]
    ticks = gpu_ticks(case, window, through_uptime_ns=end["after_uptime_ns"])
    if (not ticks[0] < start["before_uptime_ns"] <= start["after_uptime_ns"] < end["before_uptime_ns"]
            <= end["after_uptime_ns"] < ticks[-1]):
        raise ValueError("The snapshot time bands fall outside the verified comparison window")
    first, last = (rows.index(edge["counter_row"]) for edge in (start, end))
    if first >= last:
        raise ValueError("The stage comparison counters did not advance in the warmed gate")
    diff = [b - a for a, b in zip(counts[first], counts[last])]
    if diff[0] <= 0 or diff[1] or diff[2] < 0:
        raise ValueError("The stage comparison counters include mismatches or a reset")
    return {
        "counter_observations": gate,
        "gpu_sequence_checked_through": window["first_sequence"] + len(ticks) - 1,
        "gpu_completions_between_observations": sum(start["after_uptime_ns"] < tick < end["before_uptime_ns"] for tick in ticks),
        "matched_between_counter_rows": diff[0],
        "mismatched_between_counter_rows": diff[1],
        "declined_between_counter_rows": diff[2],
        "last_logged_counts": dict(zip(("matched", "mismatched", "declined"), counts[-1])),
    }


def original_stage_cost(root, binary, baseline, profile):
    guest = PROFILE["GUEST"]
    captures = [PROFILE["read_run"](root / f"native-5k-guest-profile-{i}", baseline, profile["artifact_sha256"])
                for i in (1, 2)]
    returns = RETURN_SITES | {pc for _, samples, _ in captures for row in samples for pc in row.returns}
    valid_calls = guest["find_i386_call_sites"](binary, returns)
    if {valid_calls.get(pc) for pc in RETURN_SITES} != CALL_SITES:
        raise ValueError("The original stage return sites do not match the local i386 image")

    def original_stage_sample(row):
        if BEGIN <= row.leaf < END:
            return True
        for ret in row.returns:
            if ret not in valid_calls:
                return False
            if ret in RETURN_SITES:
                return True
        return False

    costs = []
    for report, samples, _ in captures:
        window = report["verified_gpu_window"]
        total = sum(row.weight for row in samples)
        weight = sum(row.weight for row in samples if original_stage_sample(row))
        if not weight:
            raise ValueError("No original bounds stage samples were attributed")
        costs.append({
            "verified_gpu_window": window,
            "weighted_original_stage_cpu_usec": weight,
            "share_of_sampled_cpu": weight / total,
            "weighted_original_stage_cpu_ms_per_completed_output": weight / (1000 * window["verified_completed_renders"]),
        })
    return costs


def post_window_cpu(case, window, ticks):
    witness = read_json(case / "after-window-cpu-witness.json")
    if (witness["attach_pid"] != window["pid"] or witness["requested_seconds"] != 6
            or witness["returncode"] or not witness["trace_exists"] or witness["last_verified_gpu_completion_ns"] != ticks[-1]
            or not ticks[-1] < witness["begin_uptime_ns"] < witness["end_uptime_ns"]):
        raise ValueError(f"The post-window profile does not match {case.name}")
    path = case / "time-profile.xml"
    output = NATIVE_CPU["cpu_profile"](path, window["pid"])
    cpu = NATIVE_CPU["CPU"]
    columns = {"thread", "weight", "thread-state", "stack"}
    leaves = Counter()
    for row in cpu["read_table"](path, "time-profile", columns):
        if not cpu["is_main_thread"](row["thread"][0], window["pid"]) or row["thread-state"][1] != "Running":
            continue
        frames = row["stack"]
        if any(image == "ocerz" and function == "m32_bounds_stage_boundary" for _, function, image in frames):
            _, function, image = frames[0]
            leaves[image or "Unattributed", function or "Unresolved"] += int(row["weight"][1])
    ns = output["main_sample_weight_ns_by_state"]["Running"]
    return {
        "witness": witness,
        "process_sample_span_ns": output["in_process_sample_span_ns"],
        "running_main_thread_sample_weight_ns": ns,
        "stage_callout_inclusive_running_ns": sum(leaves.values()),
        "stage_callout_share": sum(leaves.values()) / ns,
        "top_stage_callout_leaves": [
            {"image": image, "symbol": name, "weight_ns": weight}
            for (image, name), weight in leaves.most_common(8)
        ],
    }


def summarize(root, binary, compare_only, timed_only):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    old = read_json(HERE / "results/raid-native-5k-guarded-descriptor.json")["verified_fixture"]["artifact_sha256"]
    profile = read_json(HERE / "results/raid-native-5k-guest-profile.json")
    expected = hashlib.sha256(binary.read_bytes()).hexdigest()
    scratch = root / "bounds-stage-5k"
    artifacts = read_json(scratch / "artifact-sha256.json")
    restored = read_json(scratch / "restored-runtime.json")
    checks = re.fullmatch(r"test_m32: (\d+) checks, 0 failed", (scratch / "general.log").read_text().splitlines()[-1])
    if not checks or expected != profile["guest_image_sha256"] or restored != old or artifacts["renderer_sha256"] != old["renderer_sha256"]:
        raise ValueError("The bounds stage experiment uses unexpected binaries or failed the i386 suite")
    case = root / "native-5k-bounds-stage-compare"
    report, log, _ = read_case(case, 2, baseline, artifacts, 25)
    result = {
        "i386_executable_sha256": expected,
        "restored_reference_artifact_sha256": restored,
        "artifact_sha256": artifacts,
        "general_i386_checks_passed": int(checks[1]),
        "verified_comparison_fixture": report,
        "live_comparison": comparison_gate(case, log, report["verified_gpu_window"]),
        "independent_original_stage_profile": original_stage_cost(root, binary, baseline, profile),
    }
    if compare_only:
        return result

    runs = []
    for index, mode in enumerate((0, 1, 1, 0), 1):
        case = root / f"native-5k-bounds-stage-{index}-{mode}"
        validated, _, ticks = read_case(case, mode, baseline, artifacts, 60)
        window = validated["verified_gpu_window"]
        row = {"mode": mode, "gpu_window": window,
               "world_readback_sha256": validated["world_readback_sha256"],
               "verified_cast_rows": validated["verified_cast_rows"]}
        if index >= 3 and not timed_only:
            row["after_window_time_profiler"] = post_window_cpu(case, window, ticks)
        runs.append(row)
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
    scope.add_argument("--timed-only", action="store_true", help="Verify the timing windows without reading their CPU samples")
    args = parser.parse_args()
    output = summarize(args.capture_root, args.i386_executable, args.compare_only, args.timed_only)
    print(json.dumps(output, indent=2))
