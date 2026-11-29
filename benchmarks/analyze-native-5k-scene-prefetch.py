"""Verify the scene prefetch instructions and paired live native 5K windows."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import mean


HERE = Path(__file__).resolve().parent
EXPECTED = {
    0x980636: (0x10, 0x17c),
    0x97e6b0: (0x10, 0x2a4),
    0x964cd5: (0x10, 0),
    0x967f46: (0x108, 0),
}
SITE = re.compile(
    r"^ocerz: scene prefetch emitted at (0x[0-9a-f]+) with W(\d+) offsets (0x[0-9a-f]+) "
    r"(0x[0-9a-f]+|0) words ([0-9a-f]{8}),([0-9a-f]{8})$", re.M)
ISOLATED = {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}


def load(path):
    return json.loads(path.read_text())


def verified(case, mode, diagnostic, reference):
    fixture = load(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    if ((case / "scene-prefetch-mode.txt").read_text().split() != [str(mode), str(diagnostic)]
            or (case / "resolve-handoff-mode.txt").read_text().split() != ["1", "0"]
            or (case / "pass-mode.txt").read_text().split() != ["2048", "0"]
            or (case / "deferred-swap-mode.txt").read_text().split() != ["0", "0"]
            or load(case / "legacy.json") != ISOLATED
            or fixture["graphics"]["issues"]
            or fixture["graphics"]["actual"] != reference["graphics"]["actual"]
            or fixture["verified_cast_rows"] != 26 or fixture["multisample_count"] != 4
            or fixture["viewport"] != [0, 0, 5120, 2880]
            or window["window_size"] != [5120, 2880] or window["missing_sequences"]
            or window["measurement_duration_ns"] != (25 if diagnostic else 60) * 1_000_000_000):
        raise ValueError(f"The actual native raid controls changed in {case.name}")
    artifacts = fixture["artifact_sha256"]
    if (artifacts != load(case / "artifact-sha256.json")
            or artifacts["renderer_sha256"] != reference["artifact_sha256"]["renderer_sha256"]
            or hashlib.sha256((case / "world.ppm").read_bytes()).hexdigest() != fixture["world_readback_sha256"]):
        raise ValueError(f"The code or verified world readback changed in {case.name}")
    return fixture


def emitted(case):
    observed = {}
    for address, register, first, second, add, fetch in SITE.findall((case / "client.log").read_text()):
        pc = int(address, 16)
        offsets = (int(first, 16), int(second, 16))
        reg = int(register)
        expected_add = 0x11000000 | (offsets[0] << 10) | (reg << 5) | 9
        if (EXPECTED.get(pc) != offsets or int(add, 16) != expected_add
                or int(fetch, 16) != 0xf8a94800):
            raise ValueError("The actual generated W-add or PRFM instruction differs")
        observed.setdefault(pc, set()).add(reg)
    if set(observed) != set(EXPECTED):
        raise ValueError("The expected original per-object loops did not generate their hints")
    return [{"site": hex(pc), "source_registers": sorted(regs),
             "offsets": [offset for offset in EXPECTED[pc] if offset]} for pc, regs in sorted(observed.items())]


def reference_service(case, legacy_pid):
    cpu_partition = run_path(str(HERE / "analyze-native-5k-cpu-partition.py"))
    gaps = cpu_partition["GAPS"]
    lifecycle = gaps["LIFE"]
    fixture, witness = cpu_partition["fixture"](case, "Metal System Trace")
    window = fixture["verified_gpu_window"]
    pid = window["pid"]
    by_end, streams = lifecycle["render_submissions"](case / "submissions.ns", pid)
    frames, has_cpu = lifecycle["read_frames"](case, window, by_end, False)
    if not has_cpu:
        raise ValueError("The reference lacks its calling-thread clocks")
    submissions = streams[frames[0].final.stream]
    buffers, activity, counts = gaps["SYSTEM"]["gpu_activity"](case / "gpu-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("Earlier client work overlapped the reference")
    first, last = witness["begin_uptime_ns"], witness["end_uptime_ns"]
    offset, tolerance, alignment = gaps["align_dense"](buffers, submissions, first, last)
    commits = gaps["read_commits"](case / "gpu-commits.xml", pid)
    renders = gaps["match_renders"](submissions, buffers, commits, offset, tolerance)
    measure = gaps["coverage_metrics"](activity, renders, offset)
    samples = cpu_partition["running_samples"](case / "stacks.xml", pid)
    recorded = []
    for band in gaps["complete_gap_bands"](frames, submissions, renders):
        for before, after, _ in band:
            begin, end = before.entry, after.entry
            if begin < samples[0][0] + offset or end > samples[-1][0] + offset:
                continue
            wall = end - begin
            cpu = after.cpu - before.cpu
            gpu = measure["client_gpu_active"](begin, end)
            pending = measure["pending_render"](begin, end)
            pending_gpu_idle = pending - measure["pending_with_client_active"](begin, end)
            if not (0 < cpu <= wall and 0 < gpu <= wall and 0 <= pending_gpu_idle <= wall - gpu):
                raise ValueError("The reference clocks do not partition a swap interval")
            overlap_low = max(0, cpu + gpu - wall)
            overlap_high = min(cpu, gpu)
            recorded.append({
                "swap_wall": wall, "game_thread_cpu": cpu, "game_thread_off_cpu": wall - cpu,
                "client_gpu_activity": gpu, "fragment_activity": measure["client_fragment"](begin, end),
                "cpu_gpu_overlap_lower": overlap_low, "cpu_gpu_overlap_upper": overlap_high,
                "neither_active_upper": wall - cpu - gpu + overlap_high,
                "gpu_idle_with_matched_render_pending": pending_gpu_idle,
                "gpu_idle_without_matched_render_pending": wall - gpu - pending_gpu_idle,
            })
    previous = load(HERE / "results/raid-native-5k-cpu-partition.json")["current_native_cpu_partition"]
    if not recorded or len(recorded) != previous["joined_cpu_intervals"] or fixture != previous["verified_fixture"]:
        raise ValueError("The trace does not match the current verified CPU partition")
    average = {name: mean(row[name] for row in recorded) for name in recorded[0]}
    return {
        "matched_swap_intervals": len(recorded), "clock_alignment": alignment, "mean_ns_per_output": average,
        "ideal_fps_with_fixed_remaining_work": {
            "omit_game_thread": 1e9 / average["client_gpu_activity"],
            "omit_client_gpu": 1e9 / average["game_thread_cpu"],
            "perfect_overlap_without_game_thread_wait": 1e9 / max(average["client_gpu_activity"],
                                                                  average["game_thread_cpu"]),
        },
    }


def summarize(root, work, critical_case, legacy_pid):
    reference = load(HERE / "results/raid-native-5k-resolve-handoff.json")["live_handoff"]["live_activation"]["verified_fixture"]
    focus = load(work / "focused.json")
    if focus != {"protected_page_hint_faulted": False, "guest_wrap_address": 16, "nzcv_changed": False}:
        raise ValueError("The native address hint did not preserve faults and flags")
    checks = []
    for mode in (0, 1):
        match = re.search(r"^test_m32: (\d+) checks, 0 failed$", (work / f"general-{mode}.log").read_text(), re.M)
        if not match:
            raise ValueError("The original i386 suite failed")
        checks.append(int(match[1]))
    case = root / "native-5k-scene-prefetch-diagnostic"
    activation = verified(case, 1, 1, reference)
    hints = emitted(case)
    order = (0, 1, 1, 0)
    windows = []
    for index, mode in enumerate(order, 1):
        case = root / f"native-5k-scene-prefetch-{index}-{mode}"
        fixture = verified(case, mode, 0, reference)
        if (fixture["artifact_sha256"] != activation["artifact_sha256"]
                or SITE.search((case / "client.log").read_text())):
            raise ValueError("The timed capture used different code or logged diagnostics")
        windows.append(fixture)
    fps = [x["verified_gpu_window"] for x in windows]
    metrics = ("average_completed_fps", "p99_gpu_completion_gap_ns")
    return {"arm64_protected_page_probe": focus, "general_i386_checks": checks,
            "emission_capture": activation, "generated_hints": hints,
            "reference_service_cost": reference_service(critical_case, legacy_pid),
            "paired_launch_order": list(order), "native_5k_windows": windows,
            "paired_changes": [{key: fps[b][key] - fps[a][key] for key in metrics} for a, b in ((0, 1), (3, 2))],
            "control_repeat_spread": {key: abs(fps[3][key] - fps[0][key]) for key in metrics}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("validation", type=Path)
    parser.add_argument("metal_case", type=Path)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.validation, args.metal_case, args.legacy_pid), indent=2))
