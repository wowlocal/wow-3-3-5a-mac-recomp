"""Measure the GPU cost of replaying four consecutive native 5K raid outputs."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path

from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent
GPU = run_path(str(HERE / "analyze-native-5k-commit-gaps.py"))
CAPTURE = run_path(str(HERE / "analyze-raid-native-5k-terrain-lighting.py"))
ROWS = GPU["SYSTEM"]["exported_rows"]
DISTRIBUTION = GPU["LIFE"]["distribution"]
MARKER = re.compile(r"^Raid contention marker (\d+):")
SIZE = [5120, 2880]


def load(path):
    return json.loads(path.read_text())


def archived_frames(capture, session, resolved):
    fixture, frames = CAPTURE["fixture_and_frames"](capture)
    if (fixture["graphics"]["issues"] or fixture["viewport"] != [0, 0, *SIZE] or fixture["multisample_count"] != 4
            or fixture["verified_cast_rows"] != 26 or not resolved["identical_repeat"]):
        raise ValueError("The archive does not match the verified native 5K raid capture")
    if (len(resolved["outputs"]) != len(frames)
            or len({row["rgba_sha256"] for row in resolved["outputs"]}) != 4):
        raise ValueError("Expected four distinct, full-resolution resolved outputs")
    debugger = CAPTURE["GEOMETRY"]["Debugger"](capture, session, "raid-burst.gputrace")
    CAPTURE["command_groups"](debugger, frames)
    for frame, image in zip(frames, resolved["outputs"]):
        if (image["sequence"] != frame["sequence"] or image["path"] != frame["final"] or image["dimensions"] != SIZE
                or image["msaa"] != 4 or image["resolved_sample_count"] != 1):
            raise ValueError("The archive or resolved output disagrees with the live frame")
    fields = ("sequence", "draws", "draw_counts_by_buffer_and_encoder")
    return fixture, [{key: frame[key] for key in fields} for frame in frames]


def capture_intervals(path, witness):
    columns = {"state", "start", "duration", "process", "cmdbuffer-id", "channel-name", "event-label"}
    buffers, markers = defaultdict(list), defaultdict(list)
    desktop, legacy = [], []
    for row in ROWS(path, "metal-gpu-intervals", columns):
        if row["state"].get("fmt") != "Active":
            continue
        start = int(row["start"].text)
        end = start + int(row["duration"].text)
        if end <= start:
            continue
        process = row["process"].get("fmt", "")
        if process.endswith(f" ({witness['replayer_pid']})") and row["cmdbuffer-id"].text:
            stage = row["channel-name"].text
            buffers[int(row["cmdbuffer-id"].text)].append((start, end, stage))
        elif process.endswith(f" ({witness['marker_pid']})"):
            if match := MARKER.match(row["event-label"].get("fmt", "")):
                markers[int(match[1])].append((start, end))
        elif process.startswith("WindowServer ("):
            desktop.append((start, end))
        elif process.endswith(f" ({witness['legacy_pid']})"):
            legacy.append((start, end))
    return buffers, markers, desktop, legacy


def render_encoders(path, pid):
    columns = {"event-type", "process", "cmdbuffer-id", "encoder-label"}
    encoders = defaultdict(int)
    for row in ROWS(path, "metal-application-encoders-list", columns):
        if (row["process"].get("fmt", "").endswith(f" ({pid})") and row["event-type"].text == "Encoding"
                and (row["encoder-label"].text or "").startswith("Render Command")
                and row["cmdbuffer-id"].text):
            encoders[int(row["cmdbuffer-id"].text)] += 1
    return encoders


def span(intervals):
    return min(row[0] for row in intervals), max(row[1] for row in intervals)


def describe_output(frame, buffers, desktop):
    raster = [(a, b, stage) for _, events in buffers for a, b, stage in events if stage in ("Vertex", "Fragment")]
    start, end = span(raster)
    stages = [(a, b) for a, b, _ in raster]
    overlap = GPU["INTERSECT"](GPU["MERGE"](stages), GPU["MERGE"](desktop))
    main = [(a, b) for a, b, stage in buffers[0][1] if stage == "Fragment"]
    return {"sequence": frame["sequence"], "hardware_raster_begin_ns": start, "hardware_raster_end_ns": end,
            "draw_buffer_gpu_span_ns": end - start,
            "raster_gpu_active_ns": interval_coverage(stages)(start, end),
            "vertex_active_ns": interval_coverage((a, b) for a, b, stage in raster if stage == "Vertex")(start, end),
            "fragment_active_ns": interval_coverage((a, b) for a, b, stage in raster if stage == "Fragment")(start, end),
            "first_draw_buffer_fragment_active_ns": interval_coverage(main)(start, end),
            "raster_overlap_windowserver_ns": interval_coverage(overlap)(start, end)}


def measure(case, frames, final_digest):
    witness = load(case / "witness.json")
    if witness["earlier_client_frames"]:
        raise ValueError("The earlier client completed frames during a replay")
    buffers, markers, desktop, legacy = capture_intervals(case / "gpu.xml", witness)
    encoder_counts = render_encoders(case / "encoders.xml", witness["replayer_pid"])
    commits = GPU["read_commits"](case / "commits.xml", witness["replayer_pid"])
    draw_counts = [len(group) for frame in frames for group in frame["draw_counts_by_buffer_and_encoder"]]
    legacy_coverage = interval_coverage(legacy)
    runs, offsets = [], []
    omitted = {"missing_hardware_marker": [], "incomplete_draw_buffer_trace": []}
    for index, sample in enumerate(witness["samples"]):
        before, after = 2 * index, 2 * index + 1
        if (sample["begin"]["index"], sample["end"]["index"]) != (before, after):
            raise ValueError("Unexpected replay marker IDs")
        image = case / f"burst-{index}.png"
        if sample["result"]["sha256"] != final_digest or hashlib.sha256(image.read_bytes()).hexdigest() != final_digest:
            raise ValueError("Repeating the archived 4× sample export changed the final image")
        for key, marker in ((before, sample["begin"]), (after, sample["end"])):
            if key in markers:
                offsets.append(marker["gpu_end_ns"] - span(markers[key])[1])
        if before not in markers or after not in markers:
            omitted["missing_hardware_marker"].append(index)
            continue
        start, stop = span(markers[before])[1], span(markers[after])[0]
        if stop <= start or legacy_coverage(start, stop):
            raise ValueError("Invalid replay interval or overlapping earlier-client work")
        draw_buffers = []
        for key, events in buffers.items():
            left, right = span(events)
            if right <= start or left >= stop or not {"Vertex", "Fragment"} <= {kind for _, _, kind in events}:
                continue
            if not start <= left <= right <= stop or (key in commits and commits[key].stamp > left):
                raise ValueError("Draw work crosses a marker or has an out-of-order Metal commit")
            draw_buffers.append((key, events))
        draw_buffers.sort(key=lambda row: min(a for a, _, stage in row[1] if stage in ("Vertex", "Fragment")))
        checked_commits = [commits[key].stamp for key, _ in draw_buffers if key in commits]
        checked_encoders = sum(key in encoder_counts for key, _ in draw_buffers)
        if len(draw_buffers) < len(draw_counts):
            omitted["incomplete_draw_buffer_trace"].append(index)
            continue
        if (len(draw_buffers) > len(draw_counts)
                or len(set(checked_commits)) != len(checked_commits) or checked_commits != sorted(checked_commits)
                or any(key in encoder_counts and encoder_counts[key] != count
                       for (key, _), count in zip(draw_buffers, draw_counts))):
            raise ValueError("Replayed render encoder pattern differs from the complete archive")
        outputs = []
        cursor = 0
        for frame in frames:
            count = len(frame["draw_counts_by_buffer_and_encoder"])
            if any(key not in commits or key not in encoder_counts
                   for key, _ in (draw_buffers[cursor], draw_buffers[cursor + count - 1])):
                raise ValueError("The first and final render buffers require matching application events")
            outputs.append(describe_output(frame, draw_buffers[cursor:cursor + count], desktop))
            cursor += count
        raster = [(a, b) for _, events in draw_buffers for a, b, stage in events if stage in ("Vertex", "Fragment")]
        first, last = span(raster)
        runs.append({
            "sample": index,
            "draw_buffers_with_observed_commit": len(checked_commits),
            "draw_buffers_with_observed_encoder": checked_encoders,
            "debugger_fetch_wall_ns": sample["result"]["wall_ns"],
            "draw_raster_active_union_ns": interval_coverage(raster)(first, last),
            "draw_raster_first_to_last_ns": last - first,
            "outputs": outputs,
        })
    if not offsets or max(offsets) - min(offsets) > 250 or not runs:
        raise ValueError("Replay marker and Metal hardware clocks do not agree")
    return {"attempts": len(witness["samples"]), "excluded_samples": omitted,
            "matched_markers": len(offsets), "marker_clock_offset_range_ns": max(offsets) - min(offsets), "runs": runs}


def summarize(args):
    resolved = load(args.resolved)
    fixture, frames = archived_frames(args.capture, args.session, resolved)
    reference = hashlib.sha256(args.sample_witness.read_bytes()).hexdigest()
    cases = [measure(case, frames, reference) for case in args.traces]
    runs = [run for case in cases for run in case["runs"]]
    outputs = [output for run in runs for output in run["outputs"]]
    archive = args.capture / "raid-burst.gputrace" / "capture"
    return {
        "verified_fixture": fixture, "archive_command_stream_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "replayed_frames": frames, "reference_multisample_export_sha256": reference,
        "resolved_native_images": resolved, "trace_repeats": cases,
        "summary": {
            "complete_four_frame_replays": len(runs), "measured_archive_frame_executions": len(outputs),
            "minimum_raster_active_ns": min(row["raster_gpu_active_ns"] for row in outputs),
            "outputs_without_windowserver_overlap": sum(not row["raster_overlap_windowserver_ns"] for row in outputs),
            "draw_raster_active_per_output_with_overlap_ns": DISTRIBUTION(
                [row["draw_raster_active_union_ns"] / len(frames) for row in runs]),
            "draw_raster_first_to_last_per_burst_ns": DISTRIBUTION([row["draw_raster_first_to_last_ns"] for row in runs]),
            "debugger_fetch_wall_ns": DISTRIBUTION([row["debugger_fetch_wall_ns"] for row in runs]),
            "first_draw_buffer_fragment_fraction": (
                sum(row["first_draw_buffer_fragment_active_ns"] for row in outputs)
                / sum(row["fragment_active_ns"] for row in outputs)),
            "output_durations_ns": {
                key: DISTRIBUTION([row[key] for row in outputs])
                for key in ("draw_buffer_gpu_span_ns", "raster_gpu_active_ns", "vertex_active_ns", "fragment_active_ns",
                            "first_draw_buffer_fragment_active_ns", "raster_overlap_windowserver_ns")
            },
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("session", type=int)
    parser.add_argument("sample_witness", type=Path)
    parser.add_argument("resolved", type=Path)
    parser.add_argument("traces", nargs="+", type=Path)
    print(json.dumps(summarize(parser.parse_args()), indent=2))
