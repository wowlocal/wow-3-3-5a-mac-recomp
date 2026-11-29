"""Locate observed renderer consumers of promoted particle vertex mappings."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from runpy import run_path
import struct
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
STORAGE = run_path(str(HERE / "summarize-raid-native-5k-particle-batches.py"))
REPLAY = run_path(str(HERE / "export-raid-rotated-quads.py"))
LIFE = STORAGE["LIFE"]
GPU_EVENTS = {"gpu_vertex_binding", "index_buffer_reference", "gpu_copy_source", "gpu_copy_destination"}
CPU_EVENTS = {
    "cpu_buffer_view", "cpu_vertex_conversion", "cpu_client_vertex_read",
    "cpu_client_vertex_conversion", "cpu_client_index_read", "cpu_index_read", "cpu_fixed_vertex_read",
    "cpu_rename_read", "cpu_buffer_data_source", "cpu_buffer_data_write", "cpu_buffer_storage_source",
    "cpu_subdata_source", "cpu_subdata_write", "cpu_buffer_readback", "cpu_promotion_source", "map_exposure",
}


class Access(NamedTuple):
    tick: int
    thread: int
    kind: str
    pointer: int
    serial: int


class ParticleRange(NamedTuple):
    mapped: object
    closed: object
    host_start: int
    host_end: int
    quads: int


def load(path):
    return json.loads(path.read_text())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_accesses(case):
    path = case / "vertex-audit-gate.bin"
    initial, = struct.unpack_from("<Q", path.read_bytes())
    if initial:
        raise ValueError("The vertex-consumer gate was left armed")
    events = []
    last = {}
    valid = CPU_EVENTS | GPU_EVENTS
    for row in LIFE["rows"](case / "vertex-access.tsv", 5):
        tick, thread = map(int, row[:2])
        address, serial = map(int, row[3:])
        event = Access(tick, thread, row[2], address, serial)
        if (not thread or not address or tick < last.get(thread, 0) or event.kind not in valid
                or (event.kind in GPU_EVENTS and not event.serial)):
            raise ValueError("Invalid or unordered vertex consumer record")
        last[thread] = tick
        events.append(event)
    if not events:
        raise ValueError("No renderer consumer events were captured")
    return sorted(events, key=lambda row: (row.pointer, row.tick))


def distributions(metrics):
    return {name: LIFE["distribution"](values) for name, values in metrics.items() if values}


def measure_frame(frame_submit, ranges, events, addresses, by_serial, counts, cpu_events, delays, observe):
    ranges = sorted(ranges, key=lambda row: row.mapped.tick)
    queue_ready = []
    for index, row in enumerate(ranges):
        counts["matched_promoted_groups"] += 1
        start, end = row.mapped.host, row.mapped.host + row.mapped.length
        floor = bisect_left(addresses, start)
        limit = bisect_left(addresses, end)
        reuse = next((other.mapped.tick for other in ranges[index + 1:]
                      if other.host_start < row.host_end and row.host_start < other.host_end), None)
        if reuse is not None:
            counts["observed_overlapping_map_before_final_submit"] += 1
        until = min(frame_submit, reuse) if reuse is not None else frame_submit
        in_lifetime = sorted((event for event in events[floor:limit] if row.mapped.tick < event.tick < until),
                             key=lambda event: event.tick)
        gpu = [event for event in in_lifetime if event.kind in GPU_EVENTS]
        vertex = [event for event in gpu if event.kind == "gpu_vertex_binding"]
        cpu = [event for event in in_lifetime if event.kind in CPU_EVENTS]
        if cpu:
            counts["groups_with_observed_cpu_events_in_lifetime"] += 1
            cpu_events.update(event.kind for event in cpu)
        if not vertex:
            counts["groups_without_observed_vertex_binding"] += 1
            continue
        counts["groups_with_observed_vertex_binding"] += 1
        if any(event.serial not in by_serial or by_serial[event.serial].submit < event.tick for event in gpu):
            counts["groups_without_verified_render_submission"] += 1
            continue
        first_vertex = vertex[0]
        first_use = min((by_serial[event.serial] for event in gpu), key=lambda submit: submit.submit)
        if first_use.submit > frame_submit:
            raise ValueError("A mapped vertex group refers to a later output's Metal submission")
        if observe is not None:
            observe(row, first_use)
        counts["groups_with_verified_render_submission"] += 1
        delays["unmap_to_first_vertex_binding_ns"].append(first_vertex.tick - row.closed.tick)
        delays["unmap_to_first_observed_gpu_submit_ns"].append(first_use.submit - row.closed.tick)
        delays["gpu_submit_to_gpu_buffer_start_ns"].append(first_use.start - first_use.submit)
        if not cpu and reuse is None and row.closed.tick <= first_use.submit:
            counts["groups_without_observed_cpu_access_or_remap_before_submit"] += 1
            queue_ready.append((row, first_use.submit))
        elif cpu:
            earlier_cpu = min(event.tick for event in cpu)
            if earlier_cpu < first_use.submit:
                counts["groups_with_cpu_event_before_first_gpu_submit"] += 1
                delays["map_to_first_observed_cpu_event_ns"].append(earlier_cpu - row.mapped.tick)

    if not queue_ready:
        return None
    # Hypothetical common barrier for these selected outputs. It preserves
    # the earliest observed command-buffer submission across the group.
    barrier = min(submit for _, submit in queue_ready)
    within = [row for row, _ in queue_ready if row.closed.tick <= barrier]
    if not within:
        return None
    return {
        "groups_ready_by_earliest_observed_gpu_submit": len(within),
        "quads_in_those_groups": sum(row.quads for row in within),
        "earliest_map_to_common_submit_ns": barrier - min(row.mapped.tick for row in within),
        "latest_unmap_to_common_submit_ns": barrier - max(row.closed.tick for row in within),
    }


def read_case(case, baseline, artifacts, observe=None, gate_indices=None):
    if (case / "small-vertex-mode.txt").read_text().split() != ["1", "1"]:
        raise ValueError("The audit did not enable the previously validated pooled vertex storage")
    frames = defaultdict(list)

    def record(frame, mapped, unmapped, start, end, quads):
        if mapped.storage == 1:
            frames[frame.final].append(ParticleRange(mapped, unmapped, start, end, quads))

    verified = STORAGE["read_case"](case, baseline, artifacts, observe=record, gate_indices=gate_indices)
    window = verified["gpu_window"]
    _, submissions = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    by_serial = {row.serial: row for row in submissions[window["stream"]]}
    events = read_accesses(case)
    addresses = [event.pointer for event in events]
    counts, cpu_events, delays = Counter(), Counter(), defaultdict(list)
    ready_outputs = []
    for frame, ranges in sorted(frames.items(), key=lambda item: item[0].serial):
        summary = measure_frame(frame.submit, ranges, events, addresses, by_serial, counts, cpu_events, delays, observe)
        if summary:
            ready_outputs.append(summary)
    if not counts["groups_with_verified_render_submission"]:
        raise ValueError("No promoted vertex buffers matched a verified native 5K submission")
    for name in ("groups_with_observed_cpu_events_in_lifetime", "groups_with_cpu_event_before_first_gpu_submit",
                 "observed_overlapping_map_before_final_submit", "groups_without_observed_vertex_binding",
                 "groups_without_verified_render_submission"):
        counts.setdefault(name, 0)
    return {
        "verified_gpu_window": window, "cast_rows": verified["cast_rows"],
        "observed_outputs_with_promoted_groups": len(frames),
        "raw_events_per_kind": Counter(event.kind for event in events),
        "mode1_vertex_consumer_counts": counts, "mode1_cpu_events_by_kind": cpu_events,
        "observed_delays": distributions(delays),
        "outputs_with_at_least_one_group_ready_at_common_barrier": len(ready_outputs),
        "common_barrier_model": {
            key: LIFE["distribution"]([row[key] for row in ready_outputs])
            for key in ready_outputs[0]
        } if ready_outputs else {},
        "minimum_latest_unmap_to_common_submit_ns": min(
            (row["latest_unmap_to_common_submit_ns"] for row in ready_outputs), default=None
        ),
    }


def replay_batches(root, captures):
    old = root / "quad-5k"
    scratch = root / "vertex-consumers-5k"
    export = old / "export.json"
    witness = load(scratch / "replay-isolation.json")
    sizes = sorted({round(case["common_barrier_model"]["quads_in_those_groups"]["median"]) for case in captures})
    expected_sha = load(export)["case_file_sha256"]
    if (witness["input_sha256"] != expected_sha or digest(old / "cases.bin") != expected_sha
            or witness["batch_sizes"] != sizes or not witness["legacy_paused"] or witness["legacy_gpu_completions"]):
        raise ValueError("The batch replay used different vertices, sizes or machine isolation")
    batches = []
    for count in sizes:
        verified = REPLAY["report"](export, scratch / f"replay-{count}.log", old / "sanitizer.log", live_size=count)
        batches.append(next(row for row in verified["native_packet_timings"] if row["quads"] == count))
    return {"input_sha256": expected_sha, "original_vertex_cases_verified": load(export)["exported_replay_cases"],
            "original_legacy_isolation": verified["native_replay_isolation"],
            "verified_replay_modes": verified["verified_replay_modes"], "batches": batches}


def summarize(root, binary, include_replay):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    previous = load(HERE / "results/raid-native-5k-small-vertex-storage-ab.json")
    original = load(HERE / "results/raid-native-5k-particle-batches.json")
    guest = digest(binary)
    if guest != original["guest_image_sha256"]:
        raise ValueError("The selected original i386 client differs from the mapped-particle study")
    phase_sites = STORAGE["PHASE"]["PROFILE"]["MIXED"]["guest_instructions"](binary, {0x97CA00, 0x97CA30})
    if phase_sites != {0x97CA00: ("movl", "0x1c(%edi), %edx"), 0x97CA30: ("movl", "-0xe0(%ebp), %eax")}:
        raise ValueError("The immediate caller's geometry result sites differ")
    scratch = root / "vertex-consumers-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    keys = ("runtime_unsigned_sha256", "runtime_signed_sha256")
    if (restored != {key: baseline["artifact_sha256"][key] for key in keys}
            or any(artifacts[key] != previous["artifact_sha256"][key] for key in keys)
            or artifacts["renderer_sha256"] != digest(scratch / "renderer-build/libwinemetalgl.dylib")):
        raise ValueError("The tested runtime, diagnostic renderer or restored artifact differs")
    if not (scratch / "gpu-tests.log").read_text().endswith("345 tests, 0 failed checks\n"):
        raise ValueError("The diagnostic renderer did not pass its test suite")
    captures = [read_case(root / f"native-5k-vertex-consumers-{i}", baseline, artifacts) for i in (1, 2)]
    result = {"artifact_sha256": artifacts, "restored_original": restored, "i386_image_sha256": guest,
            "verified_caller_count_read_site": "0x97ca00",
            "viewport": baseline["viewport"], "msaa_samples": baseline["multisample_count"],
            "validated_gpu_tests": 345, "captures": captures}
    if include_replay:
        result["native_batch_replay"] = replay_batches(root, captures)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--include-replay", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.include_replay), indent=2))
