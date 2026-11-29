"""Attribute actual Metal GPU-active intervals to labeled native terrain A/B encoders."""
from collections import defaultdict
import json
from math import ceil
from pathlib import Path
import re
from runpy import run_path
from statistics import median
import argparse


from metal_submission_log import interval_coverage


HERE = Path(__file__).resolve().parent

def trace_report(root):
    decoder = run_path(str(HERE / "summarize-raid-system-tail.py"))["exported_rows"]
    isolation=json.loads((root/"isolation.json").read_text())
    if not isolation["legacy_paused"] or isolation["legacy_completed_frames_during_launch"]:
        raise ValueError("The native terrain comparisons were not isolated")
    target = f" ({isolation['trace_pid']})"
    labels = {}
    cols = {"process","event-type","encoder-label","cmdbuffer-id","encoder-id"}
    for row in decoder(root/"encoders.xml","metal-application-encoders-list",cols):
        if row["event-type"].text!="Encoding" or not row["process"].get("fmt","").endswith(target):
            continue
        match=re.fullmatch(r"terrain-cache (\d+) (\d+) ([02])",row["encoder-label"].text or "")
        if match:
            key=tuple(int(row[col].text) for col in ("cmdbuffer-id","encoder-id"))
            label=tuple(map(int,match.groups()))
            if key in labels or label in labels.values():
                raise ValueError("Duplicate encoder identity or label")
            labels[key]=label
    if len(labels)!=192:
        raise ValueError(f"Expected 192 labeled comparison encoders, got {len(labels)}")

    active=defaultdict(lambda:defaultdict(list))
    windowserver=[]
    cols={"start","duration","channel-name","state","cmdbuffer-id","encoder-id","process"}
    for row in decoder(root/"gpu-intervals.xml","metal-gpu-intervals",cols):
        if row["state"].text!="Active":
            continue
        start=int(row["start"].text)
        stop=start+int(row["duration"].text)
        process=row["process"].get("fmt","")
        if stop<=start:
            continue
        if process.startswith("WindowServer ("):
            windowserver.append((start,stop))
        if process.endswith(target) and (buf:=row["cmdbuffer-id"].text) and (enc:=row["encoder-id"].text):
            label=labels.get((int(buf),int(enc)))
            if label:
                active[label][row["channel-name"].text].append((start,stop))
    def measure(spans):
        if not spans:
            raise ValueError("A profiled terrain pass lacks active GPU work")
        return interval_coverage(spans)(min(a for a,_ in spans),max(b for _,b in spans)) / 1e6

    interference=interval_coverage(windowserver)
    batches=defaultdict(list)
    for label,stages in sorted(active.items()):
        batch,i,mode=label
        spans=stages["Vertex"]+stages["Fragment"]
        batches[batch].append({"mode":mode,"vertex_ms":measure(stages["Vertex"]),"fragment_ms":measure(stages["Fragment"]),
                               "union_ms":measure(spans),
                               "windowserver_ms":interference(min(i[0] for i in spans),max(i[1] for i in spans))/1e6})
    if len(batches)!=48 or any([i["mode"] for i in batch]!=([0,2,2,0] if key%2==0 else [2,0,0,2]) for key,batch in batches.items()):
        raise ValueError("The native stage profiler could not join all expected A/B passes")

    def summarize(column, packets):
        samples = [[], []]
        delta, spread = [], []
        for batch in packets:
            reference, cache = ([row[column] for row in batch if row["mode"] == mode] for mode in (0, 2))
            samples[0].extend(reference)
            samples[1].extend(cache)
            delta.append(median(cache) - median(reference))
            spread.append(abs(reference[0] - reference[1]))
        return {"median": list(map(median, samples)), "p99": [sorted(s)[ceil(len(s) * .99) - 1] for s in samples],
                "paired_delta_median": median(delta), "control_repeat_median": median(spread),
                "faster_pairs": sum(v < 0 for v in delta)}
    eligible = [rows for rows in batches.values() if all(row["windowserver_ms"] == 0 for row in rows)]
    return {"batches": len(batches), "joined_active_encoders": sum(map(len, batches.values())),
            "packets_without_windowserver_overlap": len(eligible),
            "fragment_ms_without_windowserver_overlap": summarize("fragment_ms", eligible) if eligible else None,
            **{key: summarize(key, batches.values()) for key in ("vertex_ms", "fragment_ms", "union_ms", "windowserver_ms")}}


def read_json(path):
    return json.loads(path.read_text())


def paired(raw, column, original=0, trial=2):
    samples = [[], []]
    deltas, spreads = [], []
    rows = raw["stage_batches_ms"]
    if len(rows) != 48:
        raise ValueError("Expected all 48 native timestamp packets")
    for index, packet in enumerate(rows):
        modes = [original, trial, trial, original] if index % 2 == 0 else [trial, original, original, trial]
        if [row[0] for row in packet] != modes:
            raise ValueError("The native timestamp packet was not paired")
        reference, cache = ([row[column] for row in packet if row[0] == mode] for mode in (original, trial))
        samples[0].extend(reference)
        samples[1].extend(cache)
        deltas.append(median(cache) - median(reference))
        spreads.append(abs(reference[1] - reference[0]))
    return {"median_ms": list(map(median, samples)),
            "p99_ms": [sorted(s)[ceil(len(s) * .99) - 1] for s in samples],
            "median_paired_delta_ms": median(deltas), "median_control_repeat_ms": median(spreads),
            "faster_pairs": sum(value < 0 for value in deltas)}


def checks(raw):
    images = raw["frames"]
    if (raw["viewport"] != [5120, 2880] or raw["msaa"] != 4 or len(images) != 4
            or any(frame["archive_export_mismatch"] for frame in images)):
        raise ValueError("The original shader could not reproduce the original native samples")
    return {key: value for key, value in raw.items() if key != "stage_batches_ms"}


def summarize(args):
    measurement = read_json(args.trace / "replay.json")
    isolated = read_json(args.unprofiled)
    if read_json(args.unprofiled.with_suffix(".isolation.json")) != {
        "legacy_paused": True, "legacy_completed_frames_during_launch": 0,
    }:
        raise ValueError("The unprofiled timing was not isolated")
    profile = trace_report(args.trace)
    traced = checks(measurement)
    unprofiled = checks(isolated)
    if traced["frames"] != unprofiled["frames"] or traced["hit_pixels"] != unprofiled["hit_pixels"]:
        raise ValueError("A different native scene or render variant was traced")
    result = {"native_scope": {"viewport": [5120, 2880], "msaa": 4, "draws": 131, "frames": 4,
                               "debugger_source_region": [1280, 2880], "verified_samples_per_debugger_pixel": 4},
              "native_pixel_and_sample_comparison": traced,
              "unprofiled_paired_stage_envelopes": {"vertex": paired(isolated, 1), "fragment": paired(isolated, 2)},
              "profiled_active_stages": profile}
    for name in ("wrapper", "gradient", "stencil"):
        if value := getattr(args, name):
            result[name + "_diagnostic"] = checks(read_json(value))
    if args.full_color:
        result["native_original_resolved_frame_differences"] = read_json(args.full_color)
    if args.materials:
        sources = read_json(args.materials)
        if len(sources) != 140 or any(row["matches"] != row["assigned"] or len(row["matches"]) != 1 for row in sources.values()):
            raise ValueError("A native material binding did not uniquely match the archived RGB")
        result["verified_archive_material_textures"] = len(sources)
        result["verified_archive_base_rgb_bytes"] = sum(row["length"] for row in sources.values())
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("unprofiled", type=Path)
    for name in ("wrapper", "gradient", "stencil", "full-color", "materials"):
        parser.add_argument("--" + name, type=Path)
    print(json.dumps(summarize(parser.parse_args()), indent=2))
