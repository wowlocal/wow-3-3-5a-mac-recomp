"""Join actual Metal commits to consecutive native 5K raid GPU completions."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import json
from pathlib import Path
from runpy import run_path
from statistics import median
from typing import NamedTuple

from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent
CRITICAL = run_path(str(HERE / "summarize-raid-native-5k-critical-path.py"))
SYSTEM, LIFE = CRITICAL["SYSTEM"], CRITICAL["LIFE"]
ALIGN = CRITICAL["ALIGN"]
MERGE, INTERSECT = CRITICAL["merged"], CRITICAL["intersect"]


class Commit(NamedTuple):
    stamp: int
    thread: str


class Render(NamedTuple):
    commit: int
    start: int
    end: int
    hardware_buffer: int


def load(path):
    return json.loads(path.read_text())


def read_commits(path, pid):
    columns = {"start", "duration", "event-type", "process", "thread", "cmdbuffer-id"}
    result = {}
    for row in SYSTEM["exported_rows"](path, "metal-application-command-buffer-submissions", columns):
        if not row["process"].get("fmt", "").endswith(f" ({pid})"):
            continue
        if row["event-type"].text != "CommandBufferSubmission":
            continue
        key = int(row["cmdbuffer-id"].text)
        if key in result:
            raise ValueError("A command buffer has more than one Metal submission event")
        # Instruments measures this interval from command-buffer creation to commit.
        result[key] = Commit(int(row["start"].text) + int(row["duration"].text), row["thread"].get("fmt", ""))
    return result


def align_dense(buffers, submissions, first, last):
    # A recording can finish saving long after its captured GPU samples stop.
    # A stride over that full witness interval can miss the short sampled band.
    tolerance = 250
    traced = sorted({max(end for _, end, _, _ in rows) for rows in buffers.values()})
    live = [row.end for row in submissions if first <= row.end <= last]
    anchors = traced[::max(1, len(traced) // 32)]
    votes = Counter((end - trace_end) // tolerance for end in live for trace_end in anchors)
    best = []
    for bucket, _ in votes.most_common(8):
        center = bucket * tolerance + tolerance // 2
        errors = []
        for end in live:
            expected = end - center
            i = bisect_left(traced, expected)
            nearest = min(traced[max(0, i - 1):i + 1], key=lambda value: abs(value - expected))
            if abs(nearest - expected) <= tolerance:
                errors.append(end - nearest)
        if len(errors) > len(best):
            best = errors
    if len(best) < 30:
        raise ValueError("The complete renderer endpoint search did not establish a common clock")
    offset = round(median(best))
    return offset, tolerance, {"anchor": "dense renderer and trace completion endpoints",
                               "matched_endpoints": len(best), "maximum_error_ns": max(abs(v - offset) for v in best)}


def match_renders(submissions, buffers, commits, offset, tolerance):
    spans = sorted((max(end for _, end, _, _ in active), min(start for start, _, _, _ in active), buffer)
                   for buffer, active in buffers.items() if buffer in commits)
    ends = [end + offset for end, _, _ in spans]
    renders = {}
    used = set()
    for submission in submissions:
        first = bisect_left(ends, submission.end - tolerance)
        last = bisect_right(ends, submission.end + tolerance)
        possible = [(end, start, buffer) for end, start, buffer in spans[first:last]
                    if abs(start + offset - submission.start) <= tolerance]
        if not possible:
            continue
        if len(possible) != 1:
            raise ValueError("An actual Metal submission matches multiple hardware command buffers")
        end, start, buffer = possible[0]
        if buffer in used or commits[buffer].stamp > start:
            raise ValueError("The actual Metal commit or execution order disagrees")
        renders[submission.serial] = Render(commits[buffer].stamp + offset, start + offset, end + offset, buffer)
        used.add(buffer)
    return renders


def complete_gap_bands(frames, submissions, renders):
    serials = [row.serial for row in submissions]
    bands = []
    band = []
    for before, frame in zip(frames, frames[1:]):
        draws = submissions[bisect_right(serials, before.final.serial):bisect_right(serials, frame.final.serial)]
        if not draws or sum(row.draws for row in draws) != frame.draws:
            raise ValueError("The verified output does not follow its recorded render batches")
        work = [row for row in draws if row.draws or row == frame.final]
        if before.final.serial not in renders or any(row.serial not in renders for row in work):
            if band:
                bands.append(band)
                band = []
            continue
        band.append((before, frame, work))
    if band:
        bands.append(band)
    return bands


def coverage_metrics(activity, renders, offset):
    client = MERGE((a + offset, b + offset) for a, b in activity["client"])
    desktop = MERGE((a + offset, b + offset) for a, b in activity["windowserver"])
    pending = MERGE((row.commit, row.end) for row in renders.values())
    begun = MERGE((row.start, row.end) for row in renders.values())
    return {
        "client_gpu_active": interval_coverage(client),
        "client_vertex": interval_coverage((a + offset, b + offset) for a, b in activity["Vertex"]),
        "client_fragment": interval_coverage((a + offset, b + offset) for a, b in activity["Fragment"]),
        "windowserver_gpu_active": interval_coverage(desktop),
        "client_and_windowserver_active": interval_coverage(INTERSECT(client, desktop)),
        "pending_render": interval_coverage(pending),
        "pending_with_client_active": interval_coverage(INTERSECT(pending, client)),
        "started_render": interval_coverage(begun),
        "started_with_client_active": interval_coverage(INTERSECT(begun, client)),
        "pending_with_desktop_active": interval_coverage(INTERSECT(pending, desktop)),
        "pending_with_client_and_desktop_active": interval_coverage(INTERSECT(pending, INTERSECT(client, desktop))),
    }


def final_execution_metrics(buffer_spans, offset, measure):
    stages = {}
    spans = [(a + offset, b + offset) for a, b, _, _ in buffer_spans]
    start = min(a for a, _ in spans)
    end = max(b for _, b in spans)
    stages["final_hardware_active_ns"] = interval_coverage(spans)(start, end)
    stages["final_hardware_span_without_activity_ns"] = (end - start) - stages["final_hardware_active_ns"]
    for stage in ("Vertex", "Fragment", "Blit", "Compute"):
        active = [(a + offset, b + offset) for a, b, name, _ in buffer_spans if name == stage]
        stages[f"final_hardware_{stage.lower()}_ns"] = interval_coverage(active)(start, end)
    stages["final_hardware_span_with_windowserver_active_ns"] = measure["windowserver_gpu_active"](start, end)
    return stages


def describe_gap(before, frame, batches, renders, measure, has_cpu, buffers, offset):
    left, right = before.final.end, frame.final.end
    first, second = (renders[row.final.serial] for row in (before, frame))
    gap = right - left
    gpu = measure["client_gpu_active"](left, right)
    pending = measure["pending_render"](left, right) - measure["pending_with_client_active"](left, right)
    started = measure["started_render"](left, right) - measure["started_with_client_active"](left, right)
    desktop_pending = (measure["pending_with_desktop_active"](left, right) -
                       measure["pending_with_client_and_desktop_active"](left, right))
    idle_no_render = gap - gpu - pending
    if min(gpu, pending, started, desktop_pending, idle_no_render) < 0 or max(started, desktop_pending) > pending:
        raise ValueError("The committed render work did not partition the completion gap")
    commit_gap = second.commit - first.commit
    queue_change = (second.start - second.commit) - (first.start - first.commit)
    gpu_change = (right - second.start) - (left - first.start)
    if commit_gap + queue_change + gpu_change != gap:
        raise ValueError("The actual final render commit does not balance the frame gap")
    metrics = {
        "completion_gap_ns": gap,
        "client_gpu_active_ns": gpu,
        "client_vertex_active_ns": measure["client_vertex"](left, right),
        "client_fragment_active_ns": measure["client_fragment"](left, right),
        "windowserver_gpu_active_ns": measure["windowserver_gpu_active"](left, right),
        "client_windowserver_overlap_ns": measure["client_and_windowserver_active"](left, right),
        "client_gpu_idle_without_matched_render_commitment_ns": idle_no_render,
        "client_gpu_idle_with_matched_render_committed_ns": pending,
        "client_gpu_idle_with_matched_render_started_ns": started,
        "client_gpu_idle_with_render_committed_and_desktop_active_ns": desktop_pending,
        "actual_commit_to_final_gpu_start_ns": second.start - second.commit,
        "first_actual_commit_to_final_commit_ns": second.commit - min(renders[row.serial].commit for row in batches),
        "final_recorded_submit_to_actual_commit_ns": second.commit - frame.final.submit,
    }
    if has_cpu:
        metrics["calling_thread_cpu_between_swaps_ns"] = frame.cpu - before.cpu
        metrics["calling_thread_wall_between_swaps_ns"] = frame.entry - before.entry
    metrics.update(final_execution_metrics(buffers[second.hardware_buffer], offset, measure))
    changes = {"actual_final_commit_interval_ns": commit_gap, "final_gpu_queue_delay_change_ns": queue_change,
               "final_gpu_span_change_ns": gpu_change}
    return metrics, changes, tuple(row.draws for row in batches)


def summarize(case, trace_label, legacy_pid):
    fixture = load(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    pid = window["pid"]
    witness = load(case / "trace-witness.json")[trace_label]
    if (witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4
            or fixture["graphics"]["issues"] or fixture["verified_cast_rows"] != 26 or window["missing_sequences"]):
        raise ValueError("Expected the original verified native 5K raid and a completed trace")
    if load(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}:
        raise ValueError("The early client ran during the live raid")
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, has_cpu = LIFE["read_frames"](case, window, by_end, False)
    submissions = streams[frames[0].final.stream]
    buffers, activity, counts = SYSTEM["gpu_activity"](case / f"{trace_label}-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("The legacy process appeared in actual hardware activity")
    ends = [frame.final.end for frame in frames
            if witness["begin_uptime_ns"] <= frame.final.end <= witness["end_uptime_ns"]]
    try:
        offset, tolerance, alignment = ALIGN(buffers, ends)
    except ValueError:
        offset, tolerance, alignment = align_dense(buffers, submissions, witness["begin_uptime_ns"],
                                                   witness["end_uptime_ns"])
    commits = read_commits(case / f"{trace_label}-commits.xml", pid)
    renders = match_renders(submissions, buffers, commits, offset, tolerance)
    bands = complete_gap_bands(frames, submissions, renders)
    if not bands:
        raise ValueError("No verified complete adjacent frame gaps match actual Metal commits")
    continuous = max(bands, key=len)
    measure = coverage_metrics(activity, renders, offset)
    observations = [describe_gap(left, right, work, renders, measure, has_cpu, buffers, offset)
                    for band in bands for left, right, work in band]
    metrics = {key: LIFE["distribution"]([row[0][key] for row in observations]) for key in observations[0][0]}
    threshold = metrics["completion_gap_ns"]["p99"]
    tail = [observation for observation in observations if observation[0]["completion_gap_ns"] >= threshold]
    regular = [observation for observation in observations if observation[0]["completion_gap_ns"] < threshold]
    typical = {key: median(row[1][key] for row in regular) for key in observations[0][1]} if regular else {}
    attribution = Counter(max(typical, key=lambda key: item[1][key] - typical[key]) for item in tail) if typical else {}
    controls_by_work = {}
    for values, _, signature in regular:
        controls_by_work.setdefault(signature, []).append(values)
    matched_tail = [(values, controls_by_work[signature]) for values, _, signature in tail if signature in controls_by_work]
    traced_range = continuous[0][0].final.end - offset, continuous[-1][1].final.end - offset
    stacks_path = case / f"{trace_label}-stacks.xml"
    stacks = {}
    if stacks_path.is_file():
        stacks = CRITICAL["stack_attribution"](stacks_path, pid, *traced_range, MERGE(activity["client"]))
    return {
        "viewport": fixture["viewport"], "msaa": fixture["multisample_count"], "cast_rows": fixture["verified_cast_rows"],
        "artifact_sha256": fixture["artifact_sha256"], "trace_witness": witness,
        "verified_gpu_window": window, "alignment": alignment,
        "matched_metal_render_submissions": len(renders), "observed_actual_metal_commits": len(commits),
        "actual_commits_by_thread": dict(Counter("main" if value.thread.startswith("Main Thread ") else "other"
                                                 for value in commits.values())),
        "consecutive_gap_count": len(continuous), "first_sequence": continuous[0][0].sequence,
        "all_complete_matched_gaps": len(observations), "separate_contiguous_bands": len(bands),
        "last_sequence": continuous[-1][1].sequence, "all_matched_gap_metrics_ns": metrics,
        "p99_gap_count": len(tail), "p99_gap_medians_ns": {key: median(row[0][key] for row in tail) for key in metrics},
        "largest_relative_increase_at_p99": dict(attribution), "cpu_stacks_sampled_by_gpu_activity_ns": stacks,
        "p99_gaps_with_matching_control_draw_splits": len(matched_tail),
        "p99_median_increase_against_equal_draw_splits_ns": {
            name: median(values[name] - median(control[name] for control in controls) for values, controls in matched_tail)
            for name in metrics
        } if matched_tail else {},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--trace-label", default="gpu")
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.trace_label, args.legacy_pid), indent=2))
