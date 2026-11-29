"""Join live isolated emitter results to their original particle buffers and Metal submissions."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import mmap
from pathlib import Path
from runpy import run_path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
AUDIT = run_path(str(HERE / "summarize-raid-native-5k-vertex-consumers.py"))
LIFE = AUDIT["LIFE"]
PLAN = AUDIT["STORAGE"]["PLAN"]
SHADOW_FLAGS = {(0x1010484, 24), (0x1010484, 36), (0x1010487, 24), (0x1010487, 36), (0x1050087, 36)}


class Job(NamedTuple):
    sequence: int
    cpu: int
    call: int
    capture_start: int
    captured: int
    enqueued: int
    started: int
    copied: int
    computed: int
    published: int
    emitter: int
    destination: int
    selected: int
    flags: int
    stride: int
    vertex_bytes: int
    original_status: int
    worker_status: int
    output_difference: int
    cpu_difference: int


@dataclass
class Batch:
    earliest_submit: int
    last_publish: int
    vertices: int = 0
    jobs: int = 0

    def include(self, job, first_submit):
        self.earliest_submit = min(self.earliest_submit, first_submit)
        self.last_publish = max(self.last_publish, job.published)
        self.vertices += job.vertex_bytes // job.stride
        self.jobs += 1


def read_queue(case, warm_reference):
    rows = (case / "worker.log").read_text().splitlines()
    if len(rows) < 4 or json.loads(rows[0]) != warm_reference:
        raise ValueError("The loaded worker did not pass its complete warmup")
    if (case / "worker.stderr").read_text().strip():
        raise ValueError("The shadow worker reported an execution error")
    summary = json.loads(rows[-1])
    if (not summary["pid"] or not 0 < summary["produced"] < 4096 or summary["produced"] != summary["completed"]
            or summary["attempts"] != summary["produced"] + summary["declined"] or summary["full"]
            or summary["notification_errors"] or len(rows) != summary["completed"] * 2 + 2):
        raise ValueError("The shadow worker did not drain the producer's queue")
    jobs = []
    prior_queue = prior_start = 0
    owner = None
    for seq, pos in enumerate(range(1, len(rows) - 1, 2), 1):
        label, *values = rows[pos].split()
        stamp, order, checked = rows[pos + 1].split()
        job = Job(*map(int, values))
        observed = int(checked)
        if owner is None:
            owner = job.cpu
        if (label != "ROW" or stamp != "VERIFY" or job.sequence != seq or int(order) != seq
                or not job.cpu or job.cpu != owner or not job.emitter or not job.destination
                or job.enqueued <= prior_queue or job.started < prior_start
                or not job.call <= job.capture_start <= job.captured <= job.enqueued <= job.started
                or not job.started <= job.copied <= job.computed <= job.published
                or not job.enqueued <= observed or not 32 <= job.selected <= 256
                or (job.flags, job.stride) not in SHADOW_FLAGS or job.vertex_bytes % (4 * job.stride)
                or job.vertex_bytes > job.selected * 4 * job.stride or job.original_status not in (0, 1)
                or job.worker_status != 1 or not 0 <= job.output_difference <= 31
                or not 0 <= job.cpu_difference <= 63):
            raise ValueError("Invalid shadow queue sequence, input or output witness")
        prior_queue = job.enqueued
        prior_start = job.published
        jobs.append((job, observed))
    return summary, jobs


def distribution(data):
    return LIFE["distribution"](data) if data else {}


def fill_times(case, gates):
    starts = defaultdict(list)
    with (case / "particle-plan.bin").open("rb") as file:
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as ring:
            for gate in gates:
                for index in range(*gate["layout"]):
                    seq, tick, cpu, pc, _, _, valid, emitter, *_ = PLAN["ROW"].unpack_from(
                        ring, (index + 1) * PLAN["ROW"].size,
                    )
                    if seq != index + 1:
                        raise ValueError("The original fill journal lost a row")
                    if valid and pc == PLAN["FILL"]:
                        key = cpu, emitter
                        if starts[key] and starts[key][-1] >= tick:
                            raise ValueError("The original emitter's fill order changed")
                        starts[key].append(tick)
    return starts


def read_case(case, baseline, artifacts, warm):
    if (case / "shadow-mode.txt").read_text().split() != ["1"]:
        raise ValueError("The client did not enable the asynchronous comparison")
    if AUDIT["load"](case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}:
        raise ValueError("The earlier client was active during the queue measurement")
    summary, jobs = read_queue(case, warm)
    commits = []

    def record_commit(mapping, first_submit):
        commits.append((mapping, first_submit))

    verified = AUDIT["read_case"](case, baseline, artifacts, observe=record_commit)
    window = verified["verified_gpu_window"]
    if summary["pid"] == window["pid"]:
        raise ValueError("The worker is sharing the game process")
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    submissions = [frame.final.submit for frame in frames]
    if submissions != sorted(set(submissions)):
        raise ValueError("The verified outputs do not have distinct ordered final submissions")
    commits.sort(key=lambda pair: pair[0].mapped.tick)
    maps = [mapping.mapped.tick for mapping, _ in commits]
    if maps != sorted(set(maps)):
        raise ValueError("Multiple first uses were assigned to a single mapped group")
    gates = AUDIT["load"](case / "storage-gates.json")
    emitter_fills = fill_times(case, gates)
    current = 0
    counts = Counter(dict.fromkeys((
        "verified_original_outputs", "output_mismatches", "cpu_state_mismatches", "missing_original_outputs",
        "exact_jobs_with_first_metal_submission", "exact_jobs_ready_before_first_metal_submit",
        "exact_jobs_missing_first_metal_submit", "exact_jobs_without_qualified_first_submit",
        "exact_jobs_ready_before_original_unmap",
        "matched_emitters_filled_again_before_first_metal_submit", "matched_emitters_filled_again_before_worker_publish",
    ), 0))
    differences = Counter()
    latency = defaultdict(list)
    batches = {}
    for gate in gates:
        begin, end = gate["jobs"]
        if (begin != current or not begin < end <= len(jobs) or gate["end_ns"] <= gate["begin_ns"]):
            raise ValueError("The producer job gates do not cover the full queue once")
        current = end
        for job, original_done in jobs[begin:end]:
            if not gate["begin_ns"] <= job.call <= gate["end_ns"]:
                raise ValueError("A queued input did not begin inside its measured producer gate")
            if not job.original_status:
                counts["missing_original_outputs"] += 1
                continue
            counts["verified_original_outputs"] += 1
            counts["output_mismatches"] += bool(job.output_difference)
            counts["cpu_state_mismatches"] += bool(job.cpu_difference)
            if job.output_difference or job.cpu_difference:
                differences[job.flags, job.stride, job.output_difference, job.cpu_difference] += 1
                continue
            index = bisect_right(maps, job.enqueued) - 1
            frame_index = bisect_right(submissions, job.enqueued)
            if index < 0 or frame_index <= 0 or frame_index >= len(frames) or not job.vertex_bytes:
                counts["exact_jobs_without_qualified_first_submit"] += 1
                continue
            vertices, first = commits[index]
            host = vertices.mapped.host + job.destination - vertices.mapped.guest
            if (vertices.mapped.cpu != job.cpu or original_done > vertices.closed.tick
                    or host < vertices.host_start or host + job.vertex_bytes > vertices.host_end
                    or not submissions[frame_index - 1] < first.submit <= submissions[frame_index]):
                counts["exact_jobs_without_qualified_first_submit"] += 1
                continue
            counts["exact_jobs_with_first_metal_submission"] += 1
            counts["exact_jobs_ready_before_first_metal_submit"] += job.published < first.submit
            counts["exact_jobs_missing_first_metal_submit"] += job.published >= first.submit
            counts["exact_jobs_ready_before_original_unmap"] += job.published < vertices.closed.tick
            starts = emitter_fills.get((job.cpu, job.emitter), ())
            next_fill = bisect_right(starts, original_done)
            if next_fill < len(starts) and starts[next_fill] < first.submit:
                counts["matched_emitters_filled_again_before_first_metal_submit"] += 1
                counts["matched_emitters_filled_again_before_worker_publish"] += starts[next_fill] < job.published
            latency["producer_capture_ns"].append(job.captured - job.capture_start)
            latency["capture_to_queue_publication_ns"].append(job.enqueued - job.captured)
            latency["notification_and_queue_ns"].append(job.started - job.enqueued)
            latency["private_address_space_staging_ns"].append(job.copied - job.started)
            latency["whole_linked_i386_call_ns"].append(job.computed - job.copied)
            latency["publish_complete_result_ns"].append(job.published - job.computed)
            latency["enqueue_to_published_ns"].append(job.published - job.enqueued)
            latency["enqueue_to_first_metal_submit_ns"].append(first.submit - job.enqueued)
            latency["published_to_first_metal_submit_ns"].append(first.submit - job.published)
            latency["published_to_original_unmap_ns"].append(vertices.closed.tick - job.published)
            latency["original_call_and_validation_ns"].append(original_done - job.enqueued)
            batch = batches.setdefault(frame_index, Batch(first.submit, job.published))
            batch.include(job, first.submit)
    if current != len(jobs) or not batches:
        raise ValueError("No complete exact job batch was associated with a real Metal submit")
    slacks = [b.earliest_submit - b.last_publish for b in batches.values()]
    return {
        "case": case.name, "gpu_window": window, "cast_rows": verified["cast_rows"],
        "queue": summary, "correctness_and_first_submit": counts,
        "differences": [{"flags": hex(flags), "stride": stride, "output_mask": output, "cpu_mask": cpu, "calls": n}
                        for (flags, stride, output, cpu), n in sorted(differences.items())],
        "observed_latency": {name: distribution(values) for name, values in latency.items()},
        "matched_output_batches": {
            "with_matched_jobs": len(batches),
            "all_matched_results_before_the_earliest_matched_submission": sum(s > 0 for s in slacks),
            "last_result_to_earliest_matching_submission_ns": distribution(slacks),
            "minimum_last_result_to_earliest_matching_submission_ns": min(slacks),
            "jobs_per_batch": distribution([b.jobs for b in batches.values()]),
            "vertices_per_batch": distribution([b.vertices for b in batches.values()]),
        },
        "renderer_vertex_consumers": verified["mode1_vertex_consumer_counts"],
    }


def summarize(root, guest):
    repo = HERE / "results"
    baseline = AUDIT["load"](repo / "raid-native-5k-max-baseline.json")
    reference = AUDIT["load"](repo / "raid-native-5k-guest-profile.json")
    storage_reference = AUDIT["load"](repo / "raid-native-5k-vertex-consumers.json")
    warm = AUDIT["load"](repo / "raid-native-5k-early-inputs.json")
    scratch = root / "emitter-shadow-5k"
    artifacts = AUDIT["load"](scratch / "artifact-sha256.json")
    restored = AUDIT["load"](scratch / "restored-runtime.json")
    image = AUDIT["digest"](guest)
    helper = scratch / "runtime-source/tests/unit/bin/test_emitter_replay"
    if (image != reference["guest_image_sha256"] or restored != reference["restored_runtime_sha256"]
            or artifacts["runtime_unsigned_sha256"] != AUDIT["digest"](scratch / "runtime-source/ocerz")
            or artifacts["renderer_sha256"] != storage_reference["artifact_sha256"]["renderer_sha256"]
            or AUDIT["digest"](root / "emitter-early-5k/cases.bin") != warm["early_replay_file_sha256"]
            or not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n")):
        raise ValueError("The client, tested artifacts or restored runtime differs")
    captures = [read_case(root / f"native-5k-emitter-shadow-{index}", baseline, artifacts, warm["isolated_worker"])
                for index in (1, 2)]
    return {
        "guest_image_sha256": image, "artifact_sha256": artifacts, "worker_sha256": AUDIT["digest"](helper),
        "restored_reference_runtime": restored, "i386_checks_passed": 812,
        "warm_input_sha256": warm["early_replay_file_sha256"], "captures": captures,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable), indent=2))
