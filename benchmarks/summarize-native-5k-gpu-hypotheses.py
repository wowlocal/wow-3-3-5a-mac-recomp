#!/usr/bin/env python3
"""Summarize the native 5K GPU hypothesis probes into one result without private paths.

usage: summarize-native-5k-gpu-hypotheses.py PROBE_ROOT > results/raid-native-5k-gpu-hypotheses.json

PROBE_ROOT holds metalfx/probe.json, terrain/*.json, effects/*.json, half/*.json and the witness files written
around each run. Each paired replay alternates reference-first and candidate-first command buffers; the paired
delta is the candidate mean minus the reference mean inside one packet, and the control spread is the difference
between the packet's two reference passes.
"""
import json
import statistics as st
import sys
from pathlib import Path


def quantile(values, q):
    values = sorted(values)
    return values[int(q * (len(values) - 1))]


def paired(path, reference, candidate, key):
    data = json.loads(path.read_text())
    deltas, spreads, ref, cand, unmap, serialized = [], [], [], [], [], []
    for packet in data[key]:
        r = [p[2] for p in packet if p[0] == reference]
        c = [p[2] + (p[3] if len(p) > 3 else 0) for p in packet if p[0] == candidate]
        ref += r
        cand += c
        unmap += [p[3] for p in packet if p[0] == candidate and len(p) > 3]
        deltas.append(st.mean(c) - st.mean(r))
        spreads.append(abs(r[0] - r[1]))
    out = {
        "packets": len(deltas),
        "reference_fragment_median_ms": round(st.median(ref), 4),
        "candidate_fragment_median_ms": round(st.median(cand), 4),
        "paired_delta_median_ms": round(st.median(deltas), 4),
        "control_spread_median_ms": round(st.median(spreads), 4),
        "candidate_faster_packets": sum(d < 0 for d in deltas),
        "reference_p90_ms": round(quantile(ref, 0.9), 4),
        "candidate_p90_ms": round(quantile(cand, 0.9), 4),
    }
    if unmap:
        raster = [p[2] for packet in data[key] for p in packet if p[0] == candidate]
        out["resample_median_ms"] = round(st.median(unmap), 4)
        # Rate-mapped passes write other textures and can overlap the preceding reference pass.
        cutoff = quantile(raster, 0.6)
        quiet = [x for x in raster if x <= cutoff]
        out["serialized_raster_median_ms"] = round(st.median(quiet), 4)
        out["serialized_raster_plus_resample_ms"] = round(st.median(quiet) + st.median(unmap), 4)
    frames = data.get("frames")
    if frames and "psnr_db" in frames[0]:
        out["resolved_psnr_db"] = round(st.median(f["psnr_db"] for f in frames), 3)
        out["center_psnr_db"] = round(st.median(f["center_psnr_db"] for f in frames), 3)
        out["periphery_psnr_db"] = round(st.median(f["periphery_psnr_db"] for f in frames), 3)
        out["changed_pixel_fraction"] = round(st.median(f["changed_pixels"] for f in frames) / (5120 * 2880), 5)
        out["max_channel_delta"] = max(f["max_delta"] for f in frames)
        out["archive_export_mismatch"] = sum(f["archive_export_mismatch"] for f in frames)
    for name in ("sampler_policy", "two_sample_tradeoff"):
        if name in data:
            out["resolved_psnr_db"] = round(data[name]["psnr_db"], 3)
            out["changed_resolved_pixels"] = data["different_resolved_pixels"]
    for name in ("physical_pixel_fraction", "physical_size", "peripheral_rate"):
        if name in data:
            out[name] = data[name]
    return out


def witness(path):
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    clients = [c.split(" ", 1)[1].rsplit("/", 1)[-1] for c in data.get("wow_clients", [])]
    return {"load": data["uptime"].split("load averages:")[-1].strip(), "date": data["date"],
            "concurrent_clients": clients, "busy_processes": len(data.get("busy", []))}


def main():
    root = Path(sys.argv[1])
    report = {"label": "isolated native Metal replays of captured raid inputs; GPU service only, not frame throughput"}
    metalfx = json.loads((root / "metalfx/probe.json").read_text())
    report["capabilities"] = {k: metalfx[k] for k in metalfx if k not in ("scales", "label")}
    report["metalfx_spatial_non_native"] = [{
        "input": scale["input"],
        "pixel_fraction": scale["pixel_fraction"],
        "metalfx_psnr_db": round(st.median(f["metalfx_spatial"]["psnr_db"] for f in scale["frames"]), 3),
        "bilinear_psnr_db": round(st.median(f["bilinear"]["psnr_db"] for f in scale["frames"]), 3),
        "metalfx_gradient_ratio": round(st.median(f["metalfx_spatial"]["horizontal_gradient_ratio"] for f in scale["frames"]), 3),
        "metalfx_pixels_over_16": round(st.median(f["metalfx_spatial"]["pixels_over_16"] for f in scale["frames"]), 5),
        "scaler_gpu_median_ms": round(st.median(t[0] for t in scale["gpu_ms"]), 4),
        "scaler_gpu_p90_ms": round(quantile([t[0] for t in scale["gpu_ms"]], 0.9), 4),
        "bilinear_gpu_median_ms": round(st.median(t[1] for t in scale["gpu_ms"]), 4),
        "frames": len(scale["frames"]),
    } for scale in metalfx["scales"]]
    report["metalfx_witness"] = witness(root / "metalfx/witness-before.json")
    quiet = root / "quiet/metalfx.json"
    if quiet.exists():
        report["metalfx_quiet_repeat"] = [{"input": scale["input"],
                                           "scaler_gpu_median_ms": round(st.median(t[0] for t in scale["gpu_ms"]), 4),
                                           "bilinear_gpu_median_ms": round(st.median(t[1] for t in scale["gpu_ms"]), 4)}
                                          for scale in json.loads(quiet.read_text())["scales"]]
        report["quiet_witness"] = [witness(root / "quiet" / name) for name in ("witness-before.json", "witness-after.json")]
    for group, folder, key, ref, cand in (("terrain", "terrain", "stage_batches_ms", 0, 2),
                                          ("late_effects", "effects", "stage_batches", 0, 1)):
        rows = {}
        for path in sorted((root / folder).glob("*.json")):
            if path.name.startswith(("witness", "identity", "hulls")):
                continue
            rows[path.stem] = paired(path, ref, cand, key)
        report[group] = rows
        report[group + "_witness"] = [witness(p) for p in sorted((root / folder).glob("witness*.json"))]
    for name in ("half", "quiet"):
        folder = root / name
        if folder.is_dir():
            rows = {p.stem: paired(p, 0, 2, "stage_batches_ms") for p in sorted(folder.glob("*.json"))
                    if "stage_batches_ms" in p.read_text()}
            if rows:
                report[name] = rows
    hulls = root / "effects/hulls.json"
    if hulls.exists():
        report["effect_hull_bound"] = json.loads(hulls.read_text())
    profile = root / "half/registers.json"
    if profile.exists():
        report["half_register_profile"] = json.loads(profile.read_text())
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
