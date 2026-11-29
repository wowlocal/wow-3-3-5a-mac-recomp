"""Bound the upload work that can move earlier without closing a native 5K render pass."""

import argparse
from bisect import bisect_right
import json
from pathlib import Path
from runpy import run_path
from statistics import median
from typing import NamedTuple

from metal_submission_log import interval_coverage


GAPS = run_path(str(Path(__file__).with_name("analyze-native-5k-commit-gaps.py")))
SYSTEM, LIFE = GAPS["SYSTEM"], GAPS["LIFE"]
MERGE, INTERSECT = GAPS["MERGE"], GAPS["INTERSECT"]


class Upload(NamedTuple):
    buffer: int
    creation: int
    commit: int


def read_uploads(case, pid):
    columns = {"start", "duration", "event-type", "process", "event-label", "cmdbuffer-id"}
    uploads = []
    for row in SYSTEM["exported_rows"](
            case / "gpu-commits.xml", "metal-application-command-buffer-submissions", columns):
        if (row["process"].get("fmt", "").endswith(f" ({pid})") and row["event-type"].text == "CommandBufferSubmission"
                and row["event-label"].get("fmt", "").startswith('Committed "WineMetalGL prelude (uploads)"')):
            created = int(row["start"].text)
            uploads.append(Upload(int(row["cmdbuffer-id"].text), created, created + int(row["duration"].text)))
    uploads.sort(key=lambda row: row.commit)
    if not uploads or len({row.buffer for row in uploads}) != len(uploads):
        raise ValueError("Missing or duplicate Metal upload-prelude commitments")
    return uploads


def summarize(case, legacy_pid):
    fixture = GAPS["load"](case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    witness = GAPS["load"](case / "trace-witness.json")["gpu"]
    pid = window["pid"]
    if (witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4
            or fixture["verified_cast_rows"] != 26 or fixture["graphics"]["issues"]):
        raise ValueError("The actual Metal trace did not capture the original native 5K fixture")
    by_end, streams = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    stream = streams[frames[0].final.stream]
    buffers, _, counts = SYSTEM["gpu_activity"](case / "gpu-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("An earlier game process rendered during the trace")
    ends = [frame.final.end for frame in frames if witness["begin_uptime_ns"] <= frame.final.end <= witness["end_uptime_ns"]]
    offset, tolerance, alignment = GAPS["ALIGN"](buffers, ends)
    commits = GAPS["read_commits"](case / "gpu-commits.xml", pid)
    renders = GAPS["match_renders"](stream, buffers, commits, offset, tolerance)
    bands = GAPS["complete_gap_bands"](frames, stream, renders)
    uploads = [row for row in read_uploads(case, pid) if row.buffer in buffers]
    commit_ticks = [row.commit + offset for row in uploads]
    active = {row.buffer: MERGE((a + offset, b + offset) for a, b, _, _ in buffers[row.buffer]) for row in uploads}
    for row in uploads:
        if active[row.buffer][0][0] < row.commit + offset:
            raise ValueError("The upload executed before its recorded Metal commit")
    other = MERGE((a + offset, b + offset) for buffer, stages in buffers.items() if buffer not in active
                  for a, b, _, _ in stages)
    observations = []
    for band in bands:
        for before, after, work in band:
            lower = renders[before.final.serial].commit
            upper = renders[after.final.serial].commit
            pending = uploads[bisect_right(commit_ticks, lower):bisect_right(commit_ticks, upper)]
            first_draw = min(renders[row.serial].commit for row in work if row.draws)
            if any(item.commit + offset > first_draw for item in pending):
                raise ValueError("This native output interleaves upload preludes with its submitted draws")
            spans = MERGE(span for item in pending for span in active[item.buffer])
            begin, end = before.final.end, after.final.end
            upload_ns = interval_coverage(spans)(begin, end)
            overlap_ns = interval_coverage(INTERSECT(spans, other))(begin, end)
            observations.append({"completion_gap_ns": end - begin, "upload_buffers": len(pending),
                                 "upload_active_in_gap_ns": upload_ns, "upload_overlap_with_other_client_gpu_ns": overlap_ns,
                                 "isolated_upload_gpu_activity_ns": upload_ns - overlap_ns})
    if not observations or not uploads:
        raise ValueError("No complete frames match captured uploads and render commits")
    metrics = {key: LIFE["distribution"]([row[key] for row in observations]) for key in observations[0]}
    tail = [row for row in observations if row["completion_gap_ns"] >= metrics["completion_gap_ns"]["p99"]]
    return {"viewport": window["window_size"], "msaa": fixture["multisample_count"],
            "cast_rows": fixture["verified_cast_rows"], "clock_alignment": alignment,
            "matched_upload_buffers": len(uploads), "complete_verified_output_gaps": len(observations),
            "upload_creation_to_commit_ns": LIFE["distribution"]([row.commit - row.creation for row in uploads]),
            "active_gpu_ns_per_upload": LIFE["distribution"]([sum(b - a for a, b in spans) for spans in active.values()]),
            "p99_output_gaps": len(tail), "frame_gap_metrics": metrics,
            "p99_gap_medians": {key: median(row[key] for row in tail) for key in metrics}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.legacy_pid), indent=2))
