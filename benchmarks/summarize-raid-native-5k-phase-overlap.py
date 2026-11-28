"""Join exact guest preparation boundaries to Metal submission envelopes at native 5K."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
import mmap
from pathlib import Path
import struct
from runpy import run_path
from typing import NamedTuple

from metal_submission_log import interval_coverage

HERE = Path(__file__).resolve().parent
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-frame-preparation.py"))
VERIFY = PROFILE["PROFILE"]["VERIFY"]
SITES = {0x6227C5: "parent", 0x61C482: "scene",
         0x61C512: "dispatch0", 0x61C57A: "dispatch2", 0x61C5A5: "dispatch1"}
RETURNS = {site + 5: site for site in SITES}
RECORD = struct.Struct("<QQQI8I")
STRIDE = 64
CAPACITY = 1 << 16


class Call(NamedTuple):
    site: int
    start: int
    end: int
    context: int

    @property
    def duration(self):
        return self.end - self.start


def load(path):
    return json.loads(path.read_text())


def read_calls(case):
    gate = load(case / "phase-gate.json")
    pending = {}
    paired = defaultdict(list)
    unmatched = Counter()
    last = {}
    first_tick = None
    last_tick = None
    with (case / "phase-calls.bin").open("rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        count, armed = struct.unpack_from("<QQ", data)
        if len(data) != STRIDE * (CAPACITY + 1) or count != gate["rows"] or not 0 < count < CAPACITY or armed:
            raise ValueError("The guest phase gate did not close with a complete ring")
        for i in range(count):
            sequence, tick, thread, pc, _, ebx, _, _, _, _, ebp, esp = RECORD.unpack_from(data, (i + 1) * STRIDE)
            if (sequence != i + 1 or thread == 0 or not gate["arm_before_ns"] <= tick <= gate["disarm_after_ns"]
                    or tick < last.get(thread, 0) or (pc not in SITES and pc not in RETURNS)):
                raise ValueError(f"Invalid timestamp or guest phase marker at row {i}")
            last[thread] = tick
            first_tick = tick if first_tick is None else min(first_tick, tick)
            last_tick = tick if last_tick is None else max(last_tick, tick)
            if pc in SITES:
                key = thread, pc, ebp, esp
                if key in pending:
                    raise ValueError(f"The phase marker at {pc:#x} repeats before its return")
                pending[key] = (tick, ebx)
            else:
                site = RETURNS[pc]
                start = pending.pop((thread, site, ebp, esp), None)
                if start is None:
                    unmatched[pc] += 1
                    continue
                if tick <= start[0]:
                    raise ValueError("A recorded call has a nonpositive duration")
                paired[thread].append(Call(site, start[0], tick, start[1]))
    groups = [calls for calls in paired.values() if set(call.site for call in calls) == set(SITES)]
    if len(groups) != 1:
        raise ValueError("The warmed raid should execute the measured phases on one guest CPU")
    return sorted(groups[0], key=lambda row: row.start), {
        "arm_ns": gate["arm_after_ns"], "disarm_ns": gate["disarm_before_ns"],
        "first_tick": first_tick, "last_tick": last_tick, "ring_rows": count,
        "guest_cpu_count": len(last), "unmatched_entries": len(pending),
        "unmatched_returns": {hex(key): value for key, value in unmatched.items()},
        "call_counts": Counter(SITES[c.site] for c in groups[0]),
    }


def measure(case, window):
    calls, witness = read_calls(case)
    frames_by_end, records_by_stream = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, frames_by_end, False)
    trace = records_by_stream[frames[0].final.stream]
    serials = [row.serial for row in trace]
    render_covered = interval_coverage((row.start, row.end) for row in trace)
    starts = [row.start for row in calls]
    metrics = defaultdict(list)
    counts = Counter()
    for previous, current in zip(frames, frames[1:]):
        start, end = previous.final.submit, current.final.submit
        if start < witness["first_tick"] or end > witness["last_tick"]:
            continue
        counts["complete_gpu_submission_windows_in_gate"] += 1
        joined = calls[bisect_left(starts, start):bisect_left(starts, end)]
        parents = [row for row in joined if row.site == 0x6227C5 and row.end <= end]
        if len(parents) != 1:
            continue
        parent = parents[0]
        inside = [row for row in joined if parent.start <= row.start < row.end <= parent.end and row.site != parent.site]
        scenes = [row for row in inside if SITES[row.site] == "scene"]
        dispatch = [row for row in inside if SITES[row.site].startswith("dispatch")]
        if len(scenes) != 1 or not dispatch:
            continue
        scene, = scenes
        region = [scene, *dispatch]
        if any(a.end > b.start for a, b in zip(region, region[1:])):
            raise ValueError("Scene and dispatch calls overlap on the original CPU")
        last_dispatch = dispatch[-1]
        counts["joined_output_intervals"] += 1
        if {SITES[row.site] for row in dispatch} == {"dispatch0", "dispatch1", "dispatch2"}:
            counts["outputs_with_all_three_dispatch_modes"] += 1
        if len(dispatch) >= 2 and len({row.context for row in dispatch}) == 1 and dispatch[0].context:
            counts["outputs_with_a_shared_nonzero_dispatch_context"] += 1

        first_buffer = bisect_right(serials, previous.final.serial)
        own = trace[first_buffer:bisect_right(serials, current.final.serial)]
        own = [row for row in own if row.draws]
        if not own or own[-1].serial != current.final.serial:
            raise ValueError("The output lacks its ordered Metal buffers")
        submitted_before_scene_end = [row for row in own if row.submit <= scene.end]
        submitted_before_dispatch_end = [row for row in own if row.submit <= last_dispatch.end]
        if submitted_before_scene_end:
            counts["outputs_with_render_submit_before_scene_return"] += 1
        if submitted_before_dispatch_end:
            counts["outputs_with_render_submit_before_last_dispatch_return"] += 1
        if min(row.start for row in own) < last_dispatch.end:
            counts["outputs_with_own_gpu_envelope_before_last_dispatch_return"] += 1
        metrics["parent_elapsed_ns"].append(parent.duration)
        metrics["scene_elapsed_ns"].append(scene.duration)
        metrics["dispatch_elapsed_ns"].append(sum(row.duration for row in dispatch))
        metrics["all_guest_selected_phases_elapsed_ns"].append(sum(row.duration for row in region))
        metrics["scene_overlapping_any_render_envelope_ns"].append(render_covered(scene.start, scene.end))
        metrics["dispatch_overlapping_any_render_envelope_ns"].append(sum(render_covered(r.start, r.end) for r in dispatch))
        metrics["after_scene_until_last_dispatch_return_ns"].append(last_dispatch.end - scene.end)
        metrics["after_scene_to_last_dispatch_without_render_envelope_ns"].append(
            last_dispatch.end - scene.end - render_covered(scene.end, last_dispatch.end))
        metrics["render_buffers_per_output"].append(len(own))
        metrics["frame_final_submit_interval_ns"].append(end - start)
    matched = counts["joined_output_intervals"]
    if matched < 500 or matched * 10 < 9 * counts["complete_gpu_submission_windows_in_gate"]:
        raise ValueError("Too few complete prepared frames matched the same Metal stream")
    for field in ("outputs_with_render_submit_before_scene_return", "outputs_with_render_submit_before_last_dispatch_return",
                  "outputs_with_own_gpu_envelope_before_last_dispatch_return"):
        counts.setdefault(field, 0)
    return {"phase_log": witness, "counts": counts,
            "distributions": {key: LIFE["distribution"](values) for key, values in metrics.items()}}


def summarize(root, binary):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    reference = load(HERE / "results/raid-native-5k-guest-profile.json")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != reference["guest_image_sha256"]:
        raise ValueError("The benchmark used a different guest image")
    output = root / "frame-preparation-5k"
    artifacts = load(output / "phase-artifacts.json")
    original = load(output / "phase-restored-runtime.json")
    expected = {key: baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")}
    if (artifacts["renderer_sha256"] != reference["artifact_sha256"]["renderer_sha256"] or original != expected
            or hashlib.sha256((output / "phase-source/ocerz").read_bytes()).hexdigest() != artifacts["runtime_unsigned_sha256"]
            or not (output / "phase-general.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")):
        raise ValueError("The probe used different binaries or failed the i386 suite")
    sites = PROFILE["MIXED"]["guest_instructions"](binary, set(SITES))
    if any(PROFILE["direct_call_target"](sites[site]) != hex(PROFILE["SITES"][site]) for site in SITES):
        raise ValueError("An instrumented call boundary differs from the verified image")

    captures = {}
    for index in (1, 2):
        case = root / f"native-5k-frame-phase-{index}"
        verified = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                          measurement_seconds=25, submission_logging=True)
        window = verified["verified_gpu_window"]
        if (case / "frame-phase-mode.txt").read_text().strip() != "phase-calls.bin":
            raise ValueError("The live phase probe was not verified")
        captures[case.name] = {"gpu_window": window, "verified_cast_rows": verified["verified_cast_rows"],
                               **measure(case, window)}
    return {"artifacts": artifacts, "viewport": baseline["viewport"], "samples_per_pixel": baseline["multisample_count"],
            "general_i386_tests_passed": 812, "captures": captures}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
