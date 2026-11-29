"""Join the verified native scene copy and its first texture reader to Metal hardware."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent
GAPS = run_path(str(HERE / "analyze-native-5k-commit-gaps.py"))
SYSTEM, LIFE = GAPS["SYSTEM"], GAPS["LIFE"]
LOAD, MERGE, INTERSECT = GAPS["load"], GAPS["MERGE"], GAPS["INTERSECT"]
LABEL = re.compile(r"WMGL native scene (copy|reader) (\d+)")


def draw_witness(path):
    result = defaultdict(dict)
    for kind, identifier, serial, x, y, detail in LIFE["rows"](path, 6):
        if kind not in ("copy", "reader", "closed") or kind in result[int(identifier)]:
            raise ValueError("Unexpected or duplicate source copy record")
        result[int(identifier)][kind] = tuple(map(int, (serial, x, y, detail)))
    selected = {}
    for identifier, entries in result.items():
        if set(entries) != {"copy", "reader", "closed"}:
            continue
        blit, width, height, size = entries["copy"]
        closed, requests, _, _ = entries["closed"]
        reader, rx, ry, tagged = entries["reader"]
        if (width, height, size) != (5120, 2880, 58_982_400) or blit != closed:
            raise ValueError("The measured texture copy changed")
        if requests == 1 and (rx, ry, tagged) == (1280, 720, 1):
            selected[identifier] = (blit, reader)
    return selected


def traced_encoders(case, pid):
    suffix = f" ({pid})"
    columns = {"cmdbuffer-id", "encoder-id", "encoder-label", "event-type", "process"}
    labels = {}
    for row in SYSTEM["exported_rows"](case / "gpu-encoders.xml", "metal-application-encoders-list", columns):
        if row["event-type"].text != "Encoding" or not row["process"].get("fmt", "").endswith(suffix):
            continue
        match = LABEL.fullmatch(row["encoder-label"].text or "")
        if not match:
            continue
        label = (match[1], int(match[2]))
        identity = tuple(int(row[key].text) for key in ("cmdbuffer-id", "encoder-id"))
        if label in labels or identity in labels.values():
            raise ValueError("A traced scene encoder has more than one identity")
        labels[label] = identity
    return labels


def hardware(case, pid, labels):
    by_label = {identity: label for label, identity in labels.items()}
    spans = defaultdict(list)
    columns = {"state", "start", "duration", "process", "cmdbuffer-id", "encoder-id", "channel-name", "event-label"}
    other = []
    for row in SYSTEM["exported_rows"](case / "gpu-intervals.xml", "metal-gpu-intervals", columns):
        if row["state"].get("fmt") != "Active" or not row["process"].get("fmt", "").endswith(f" ({pid})"):
            continue
        start = int(row["start"].text)
        end = start + int(row["duration"].text)
        if end <= start:
            continue
        identity = tuple(int(row[key].text or 0) for key in ("cmdbuffer-id", "encoder-id"))
        label = by_label.get(identity)
        if label is None:
            marker = LABEL.search(row["event-label"].get("fmt", ""))
            if marker and (key := (marker[1], int(marker[2]))) in labels and labels[key][0] == identity[0]:
                label = key
        if label:
            spans[label].append((start, end, row["channel-name"].text))
        else:
            other.append((start, end))
    return spans, other


def summarize(case, legacy_pid):
    fixture = LOAD(case / "verified-fixture.json")
    witness = LOAD(case / "trace-witness.json")
    window = fixture["verified_gpu_window"]
    pid = window["pid"]
    if (window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4
            or fixture["verified_cast_rows"] != 26 or fixture["graphics"]["issues"] or window["missing_sequences"]
            or witness["attach_pid"] != pid or witness["returncode"] or not witness["trace_exists"]
            or LOAD(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("Expected a completed hardware trace of the isolated native 5K raid")
    pairs = draw_witness(case / "scene-copy.tsv")
    by_end, by_stream = LIFE["render_submissions"](case / "submissions.ns", pid)
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    stream = by_stream[frames[0].final.stream]
    buffers, activity, counts = SYSTEM["gpu_activity"](case / "gpu-intervals.xml", pid, legacy_pid, True)
    if counts.get("legacy"):
        raise ValueError("Earlier client GPU activity overlapped the measurement")
    offset, tolerance, alignment = GAPS["align_dense"](buffers, stream, witness["begin_uptime_ns"], witness["end_uptime_ns"])
    commits = GAPS["read_commits"](case / "gpu-commits.xml", pid)
    renders = GAPS["match_renders"](stream, buffers, commits, offset, tolerance)
    bands = GAPS["complete_gap_bands"](frames, stream, renders)
    labels = traced_encoders(case, pid)
    active, other = hardware(case, pid, labels)
    other += [(begin, end) for (kind, _), rows in active.items() if kind == "reader" for begin, end, _ in rows]
    desktop = MERGE(activity["windowserver"])
    other = MERGE(other)
    call_series = sorted((blit, identifier, reader) for identifier, (blit, reader) in pairs.items())
    serials = [row[0] for row in call_series]
    excluded = Counter()
    results = []
    channels = Counter()
    for band in bands:
        for before, after, _ in band:
            start = bisect_right(serials, before.final.serial)
            stop = bisect_right(serials, after.final.serial)
            selected = call_series[start:stop]
            if len(selected) != 1:
                excluded["expected_one_standalone_copy"] += 1
                continue
            blit, identifier, reader = selected[0]
            key, use = ("copy", identifier), ("reader", identifier)
            if (not blit <= reader <= after.final.serial or blit not in renders or reader not in renders
                    or labels.get(key, (None,))[0] != renders[blit].hardware_buffer
                    or labels.get(use, (None,))[0] != renders[reader].hardware_buffer
                    or not active.get(key) or not active.get(use)):
                excluded["incomplete_encoder_hardware_join"] += 1
                continue
            read_fragment = [begin for begin, _, stage in active[use] if stage == "Fragment"]
            if not read_fragment:
                excluded["missing_texture_reader_fragment_stage"] += 1
                continue
            copy = MERGE((begin, end) for begin, end, _ in active[key])
            channels.update({stage for _, _, stage in active[key]})
            begin, end = copy[0][0], copy[-1][1]
            first_read = min(read_fragment)
            reader_commit = commits[renders[reader].hardware_buffer].stamp
            if first_read + tolerance < end or reader_commit > first_read or begin + offset < renders[blit].commit:
                raise ValueError("The copy and the observed reader violate their GPU dependency order")
            busy = interval_coverage(copy)
            own_active = busy(begin, end)
            gpu_overlap = interval_coverage(INTERSECT(copy, other))(begin, end)
            results.append({
                "output_gap_ns": after.final.end - before.final.end,
                "copy_active_ns": own_active,
                "copy_hardware_span_ns": end - begin,
                "copy_active_without_other_client_gpu_ns": own_active - gpu_overlap,
                "copy_active_after_reader_commit_ns": busy(max(begin, reader_commit), end) if reader_commit < end else 0,
                "copy_overlap_windowserver_ns": interval_coverage(INTERSECT(copy, desktop))(begin, end),
                "copy_end_to_reader_fragment_ns": max(0, first_read - end),
                "reader_commit_after_copy_end_ns": max(0, reader_commit - end),
            })
    if not results:
        raise ValueError("No complete native 5K outputs join the actual copy and the first reader")
    metrics = {key: LIFE["distribution"]([row[key] for row in results]) for key in results[0]}
    tail = [row for row in results if row["output_gap_ns"] >= metrics["output_gap_ns"]["p99"]]
    return {"verified_fixture": fixture, "matched_outputs": len(results), "output_gaps_excluded": dict(excluded),
            "clock_alignment": alignment, "copy_bytes": 58_982_400, "copy_gpu_channels": dict(channels),
            "output_gaps_at_p99": len(tail), "readers_committed_after_copy": sum(
                row["reader_commit_after_copy_end_ns"] > 0 for row in results),
            "output_gap_metrics_ns": metrics, "p99_gap_medians_ns": {
                key: median(row[key] for row in tail) for key in metrics
            }}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="+", type=Path)
    parser.add_argument("--legacy-pid", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps({"captures": [summarize(case, args.legacy_pid) for case in args.cases]}, indent=2))
