"""Measure the visible triangle area outside a shared late-effect alpha lookup."""

import argparse
from collections import Counter
import hashlib
import json
from math import isfinite
from pathlib import Path
import re
from runpy import run_path
import struct


HERE = Path(__file__).resolve().parent
GEOMETRY = run_path(str(HERE / "collect-raid-native-5k-terrain-geometry.py"))
PROJECT = run_path(str(HERE / "summarize-raid-native-5k-terrain-geometry.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
AUDIT = run_path(str(HERE / "summarize-raid-native-5k-arb-textures.py"))
LAYOUT = re.compile(r"\s*buffer 20 \(stride=16, perVertex\):\s*attr4\s+UChar4Normalized\s+@12\s*attr16\s+Float3\s+@0\s*")


def read_json(path):
    return json.loads(path.read_text())


def extract(case, session, output):
    reference = read_json(HERE / "results/raid-native-5k-pass-visibility-ab.json")["archived_pass_coverage"]
    log = case / "client.log"
    stream, completed, _, _ = GEOMETRY["REPLAY"]["CAPTURE"]["read_capture_log"](log)
    if (stream, completed) != (reference["completed_stream"], reference["completed_sequence"]):
        raise ValueError("The archive differs from the verified late-effect frame")
    recorded = log.read_text().split("WMGL_CAPTURE begin", 1)[1].split("WMGL_CAPTURE end", 1)[0]
    first = max(span["last_possible_occluder"] for span in reference["candidate_spans_before_runtime_checks"]) + 1
    effects = [index for index, flags in enumerate(AUDIT["ALPHA"].findall(recorded))
               if first <= index < reference["main_draws"] and tuple(map(int, flags)) == (20, 1, 518, 0, 1)]
    if len(effects) != 131:
        raise ValueError("The verified late dual-texture group differs")
    decoder = GEOMETRY["Debugger"](case, session)
    base = GEOMETRY["ROOT"]
    output.mkdir(exist_ok=True)
    source_site = f"{base}/draw{effects[0]}/fragment/sources"
    source_tree, = decoder.run(f"go {source_site}")
    source, = source_tree["children"]
    source_text = GEOMETRY["resource"](decoder, source["name"], output / "dual-fragment.metal").decode()
    if not re.search(r"ff_tex1\s*\[\[texture\(0\)\]\]", source_text):
        raise ValueError("The original lookup no longer maps to fragment slot zero")
    sampler, texture = decoder.run("info @sam3", "info @tex648")
    if (texture.get("dimensions") != "64x8" or texture.get("pixelFormat") != "RGBA8Unorm"
            or texture.get("mipmapLevelCount", "1") != "1"
            or any(sampler.get(field) != value for field, value in {
                "minFilter": "Linear", "magFilter": "Linear", "mipFilter": "NotMipmapped",
                "maxAnisotropy": "1", "sAddressMode": "ClampToEdge", "tAddressMode": "ClampToEdge",
            }.items())):
        raise ValueError("The original lookup no longer uses the recorded bilinear sampler")
    for start in range(0, len(effects), 16):
        batch = effects[start:start + 16]
        stages = decoder.run(*(f"go {base}/draw{draw}/fragment" for draw in batch))
        if len(stages) != len(batch):
            raise ValueError("A late fragment binding was absent")
        for stage in stages:
            bindings = {entry["name"]: entry["values"][-1]["value"] for entry in stage["children"] if entry.get("values") and entry["values"][-1]}
            if bindings.get("tex[0]") != "@tex648" or bindings.get("sam[0]") != "@sam3":
                raise ValueError("A late draw used a different native lookup binding")
    rows = [{"draw": index, "layers": 1, "program": 20, "mask_texture": 648, "mask_sampler": 3} for index in effects]
    draws = GEOMETRY["read_draws"](decoder, rows, LAYOUT)
    GEOMETRY["locate_offsets"](decoder, draws)
    shaders = GEOMETRY["fetch_inputs"](decoder, draws, output, vertex_stride=16)
    (output / "geometry.json").write_text(json.dumps({"draws": draws, "programs": shaders}, indent=2) + "\n")


def area(points, winding, cull):
    projected = PROJECT["projected_area"](points)
    front = projected > 0 if winding == "Clockwise" else projected < 0
    if (cull == "Back" and not front) or (cull == "Front" and front):
        return 0
    return abs(projected)


def clip_u(vertices, bound, sign):
    polygon = []
    for before, after in zip(vertices[-1:] + vertices[:-1], vertices):
        old = sign * (before[4] - bound)
        new = sign * (after[4] - bound)
        if (old >= 0) != (new >= 0):
            t = old / (old - new)
            polygon.append(tuple(a + t * (b - a) for a, b in zip(before[:4], after[:4])))
        if new >= 0:
            polygon.append(after[:4])
    return polygon


def count_area(package, projected, draws):
    totals = Counter()
    half_texel = 0.5 / 64
    for draw in draws:
        vertices = tuple(struct.iter_unpack("<8f", (projected / f"draw-{draw['draw']:03d}-clip.bin").read_bytes()))
        indices = tuple(i for i, in struct.iter_unpack("<I", PROJECT["read_blob"](package, draw["triangles"])))
        facing, cull = draw["winding"], draw["cull_mode"]
        if (len(vertices) != draw["unique_vertices"] or len(indices) != 3 * draw["triangle_count"]
                or facing not in ("Clockwise", "CounterClockwise") or cull not in ("Back", "Front", "None")
                or not all(isfinite(value) for row in vertices for value in row)):
            raise ValueError("Unexpected native projection witness")
        totals["replayed_vertices"] += len(vertices)
        totals["triangles"] += draw["triangle_count"]
        for at in range(0, len(indices), 3):
            triangle = [vertices[i] for i in indices[at:at + 3]]
            size = area([v[:4] for v in triangle], facing, cull)
            if not size:
                continue
            totals["projected_triangles"] += 1
            totals["projected_area_px2"] += size
            if any(v[3] <= 0 for v in triangle):
                continue
            for margin, field in ((0, "outside_normalized_u_px2"), (half_texel, "lookup_zero_domain_px2")):
                removed = (area(clip_u(triangle, margin, -1), facing, cull) +
                           area(clip_u(triangle, 1 - margin, 1), facing, cull))
                if removed > size * 1.00001:
                    raise ValueError("Clipped coverage exceeds the original geometry")
                totals[field] += removed
            if all(v[4] <= 0 for v in triangle) or all(v[4] >= 1 for v in triangle):
                totals["whole_triangles_outside_normalized_u"] += 1
                totals["whole_triangle_area_outside_normalized_u_px2"] += size
    return totals


def summarize(case, package, projected, artifact_file):
    active_uploads = (case / "late-blend-alpha.tsv").read_text().splitlines()
    lookup, = [bytes.fromhex(raw)
               for tag, program, slot, name, version, raw in (line.split() for line in active_uploads)
               if (tag, program, slot) == ("T", "20", "0")]
    width, height = 64, 8
    if (len(lookup) != width * height * 4 or any(lookup[channel::4] != bytes([255]) * (width * height) for channel in range(3))
            or any(bool(lookup[4 * (width * y + x) + 3]) != (0 < x < width - 1)
                   for y in range(height) for x in range(width))):
        raise ValueError("The actual native RGBA lookup differs from the verified zero-edge layout")
    if (case / "late-blend-alpha-mode.txt").read_text().split() != ["0", "1"]:
        raise ValueError("The diagnostic needs the original renderer path and the native texture readback")
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    run = VERIFY(case, baseline, read_json(artifact_file), "color-only-msaa-mode.txt", 1, 0,
                 measurement_seconds=45, submission_logging=True)
    draws = read_json(package / "geometry.json")["draws"]
    if len(draws) != 131 or any((d["mask_texture"], d["mask_sampler"]) != (648, 3) for d in draws):
        raise ValueError("The archived draw group differs from the verified shared lookup")
    totals = count_area(package, projected, draws)
    denominator = totals["projected_area_px2"]
    return {
        "viewport": run["viewport"], "multisample_count": run["multisample_count"],
        "artifact_sha256": run["artifact_sha256"],
        "cast_rows": run["verified_cast_rows"], "diagnostic_completed_gpu_outputs": run["verified_gpu_window"]["verified_completed_renders"],
        "source_archive_gpu_output": 6247, "draws_sharing_lookup": len(draws),
        "lookup": {"dimensions": [width, height], "rgba_sha256": hashlib.sha256(lookup).hexdigest(),
                   "filter": "bilinear clamp to edge with no mipmapping or anisotropy",
                   "zero_alpha_texels": lookup[3::4].count(0), "all_rgb_channels_equal_one": True},
        "projected_before_depth": totals,
        "conservative_zero_area_fraction": totals["outside_normalized_u_px2"] / denominator,
        "ideal_zero_area_fraction": totals["lookup_zero_domain_px2"] / denominator,
        "whole_triangle_zero_area_fraction": totals["whole_triangle_area_outside_normalized_u_px2"] / denominator,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inputs = commands.add_parser("extract")
    for arg in ("capture", "session", "output"):
        inputs.add_argument(arg, type=str if arg == "session" else Path)
    report = commands.add_parser("summarize")
    for arg in ("capture", "package", "projected", "artifact_file"):
        report.add_argument(arg, type=Path)
    args = parser.parse_args()
    if args.command == "extract":
        extract(args.capture.resolve(), args.session, args.output.resolve())
    else:
        print(json.dumps(summarize(args.capture, args.package, args.projected, args.artifact_file), indent=2))
