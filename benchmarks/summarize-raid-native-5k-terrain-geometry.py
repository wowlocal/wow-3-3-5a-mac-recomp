"""Estimate conservative zero-weight terrain coverage using captured native vertex results."""

import argparse
from collections import Counter
import hashlib
from itertools import groupby
import json
from math import floor, isfinite
from pathlib import Path
import struct
import subprocess

VERTEX = struct.Struct("<8f")
CAPTURED_VERTEX = struct.Struct("<6f")
MASK_HALO = 1
WIDTH, HEIGHT = 5120, 2880


def read_json(path):
    return json.loads(path.read_text())


def read_blob(root, entry):
    data = (root / entry["path"]).read_bytes()
    if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError(f"The captured buffer {entry['path']} changed")
    return data


def clip_distance(vertex, plane):
    x, y, z, w = vertex
    return (w + x, w - x, w + y, w - y, z, w - z)[plane]


def clip_polygon(polygon):
    for plane in range(6):
        if len(polygon) < 3:
            return []
        clipped = []
        previous = polygon[-1]
        before = clip_distance(previous, plane)
        for vertex in polygon:
            after = clip_distance(vertex, plane)
            if (before >= 0) != (after >= 0):
                t = before / (before - after)
                clipped.append(tuple(a + t * (b - a) for a, b in zip(previous, vertex)))
            if after >= 0:
                clipped.append(vertex)
            previous, before = vertex, after
        polygon = clipped
    return polygon


def projected_area(points):
    polygon = clip_polygon(points)
    if len(polygon) < 3 or any(q[3] <= 0 for q in polygon):
        return 0
    screen = [((x / w + 1) * (WIDTH / 2), (1 - y / w) * (HEIGHT / 2)) for x, y, _, w in polygon]
    return 0.5 * sum(x * ny - y * nx for (x, y), (nx, ny) in zip(screen, screen[1:] + screen[:1]))


class Mask:
    def __init__(self, path, width, height, earlier):
        self.width, self.height = width, height
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-threads", "1", "-i", str(path),
                                       "-f", "rawvideo", "-pix_fmt", "rgb24", "-threads", "1", "-"])
        if len(raw) != width * height * 3:
            raise ValueError("The input is not the verified one-level mask")
        self.indices = []
        for channel in range(3):
            cells = raw[channel::3]
            if sum(x == 0 for x in cells) != earlier[channel]["zero_texels"]:
                raise ValueError("The original mask channel no longer matches the archive")
            summed = [[0] * (width + 1) for _ in range(height + 1)]
            for y in range(height):
                partial = 0
                for x in range(width):
                    partial += cells[y * width + x] != 0
                    summed[y + 1][x + 1] = summed[y][x + 1] + partial
            self.indices.append(summed)

    def footprint(self, low, high, size):
        first = floor(min(1, max(0, low)) * size - 0.5) - MASK_HALO
        last = floor(min(1, max(0, high)) * size - 0.5) + 1 + MASK_HALO
        return max(0, first), min(size - 1, last)

    def all_zero(self, layer, x0, x1, y0, y1):
        values = self.indices[layer]
        return (values[y1 + 1][x1 + 1] - values[y0][x1 + 1] - values[y1 + 1][x0] + values[y0][x0]) == 0

    def omitted(self, uv, layers):
        u, v = zip(*uv)
        x0, x1 = self.footprint(min(u), max(u), self.width)
        y0, y1 = self.footprint(min(v), max(v), self.height)
        top = either = 0
        for i in range(layers):
            if self.all_zero(i, x0, x1, y0, y1):
                top |= 1 << i
                # Keep a stricter subset that also works when the archived PNG
                # rows are inverted relative to the texture binding.
                if self.all_zero(i, x0, x1, self.height - 1 - y1, self.height - 1 - y0):
                    either |= 1 << i
        return top, either


def bitcount(bits):
    return bin(bits).count("1")


def f32(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def verify_mask_transform(draw, package, projected_vertices):
    position = read_blob(package, draw["vertices"])
    data = read_blob(package, draw["uniforms"])
    env = tuple(struct.iter_unpack("<4f", data))
    origin, scale, translation = env[23], env[19 + draw["layers"]], env[14 + draw["layers"]]
    if len(position) != len(projected_vertices) * CAPTURED_VERTEX.size:
        raise ValueError("The original vertex extent differs from its replay")
    matched = 0
    for vertex, gpu in zip(CAPTURED_VERTEX.iter_unpack(position), projected_vertices):
        for axis, channel in ((1, 4), (0, 5)):
            expected = f32(f32(f32(vertex[axis] - origin[axis]) * scale[axis]) + translation[axis])
            matched += struct.pack("<f", expected) == struct.pack("<f", gpu[channel])
    return matched


def account_draw(draw, package, projected, mask):
    raw = (projected / f"draw-{draw['draw']:03d}-clip.bin").read_bytes()
    indices = tuple(i for i, in struct.iter_unpack("<I", read_blob(package, draw["triangles"])))
    if len(raw) != VERTEX.size * draw["unique_vertices"] or len(indices) != 3 * draw["triangle_count"]:
        raise ValueError("The native replay did not return every projected vertex")
    vertices = tuple(VERTEX.iter_unpack(raw))
    totals = Counter()
    totals["native_mask_components"] = len(vertices) * 2
    totals["bitwise_matched_by_mask_transform_formula"] = verify_mask_transform(draw, package, vertices)
    masks = []
    all_draw_mask = (1 << draw["layers"]) - 1
    for begin in range(0, len(indices), 3):
        tri = [vertices[i] for i in indices[begin:begin + 3]]
        if not all(isfinite(q) for v in tri for q in v):
            raise ValueError("The original native vertex produced a nonfinite position or texcoord")
        clip = [v[:4] for v in tri]
        area = projected_area(clip)
        top, both = mask.omitted([v[4:6] for v in tri], draw["layers"]) if all(v[3] > 0 for v in tri) else (0, 0)
        masks.append(both)
        all_draw_mask &= both
        totals["source_triangles"] += 1
        totals["triangles_with_any_layer_proven_zero_in_both_row_orders"] += bool(both)
        if area <= 0:
            continue
        totals["projected_front_triangles"] += 1
        totals["front_projected_area_px2"] += area
        totals["projected_original_extra_layer_sampling_area"] += area * draw["layers"]
        totals["projected_all_original_sampling_area"] += area * (draw["layers"] + 2)
        totals["projected_area_with_any_omission"] += area if both else 0
        totals["projected_omitted_layer_sampling_area"] += area * bitcount(both)
        totals["projected_omitted_layer_sampling_area_assuming_top_row"] += area * bitcount(top)
    runs = [(value, sum(1 for _ in entries)) for value, entries in groupby(masks)]
    totals["native_in_order_mask_runs"] = len(runs)
    totals["native_in_order_mask_runs_with_omissions"] = sum(bool(value) for value, _ in runs)
    totals["largest_single_mask_run_with_omissions"] = max((n for value, n in runs if value), default=0)
    totals["draws_omitting_layers_without_splitting"] = bool(all_draw_mask)
    totals["omitted_layer_area_in_single_draw_specialization"] = totals["front_projected_area_px2"] * bitcount(all_draw_mask)
    return totals


def summarize(case, package, projected):
    summary = read_json(case / "capture-summary.json")
    fixture = summary["verified_fixture"]
    if (summary["viewport"] != [WIDTH, HEIGHT] or fixture["multisample_count"] != 4 or
            fixture["verified_cast_rows"] != 26 or fixture["graphics"]["issues"] or summary["archive_frame_count"] != 1):
        raise ValueError("The measured terrain is outside the verified full native raid capture")
    resources = read_json(case / "terrain-bindings-corrected.json")
    earlier = read_json(case / "terrain-mask-zeros.json")
    original = {row["draw"]: row for row in resources["draws"]}
    package_data = read_json(package / "geometry.json")
    if len(original) != 131 or len(package_data["draws"]) != len(original):
        raise ValueError("Expected the full terrain group")
    log = read_json(projected.parent / "vertex-run.json")
    if (log["draws"] != len(original) or log["programs"] != len(package_data["programs"]) or
            log["replayed_vertices"] != sum(d["unique_vertices"] for d in package_data["draws"])):
        raise ValueError("The native program execution witness differs from its geometry")
    for program, digest in package_data["programs"].items():
        if hashlib.sha256((package / f"{program}.metal").read_bytes()).hexdigest() != digest:
            raise ValueError("A captured terrain shader changed")
    prior, masks, totals = set(), {}, Counter()
    per_layers = {i: Counter() for i in (1, 2, 3)}
    longest = 0
    for d in package_data["draws"]:
        index = d["draw"]
        captured = original[index]
        if (index in prior or any(d[k] != captured[k] for k in ("layers", "mask_texture", "mask_sampler"))
                or d["fragment_program"] != captured["program"] or d["cull_mode"] != "Back"
                or d["winding"] != "Clockwise"):
            raise ValueError("The per-draw geometry, mask or raster state differs from the audited inputs")
        prior.add(index)
        name = d["mask_texture"]
        if name not in masks:
            meta = resources["textures"][name]
            if meta["pixelFormat"] != "RGBA8Unorm" or meta.get("mipmapLevelCount", "1") != "1":
                raise ValueError("Expected a normalized one-level terrain weight texture")
            width, height = map(int, meta["dimensions"].split("x"))
            masks[name] = Mask(case / "mask-preview" / f"mask-{name}.png", width, height, earlier[name])
        read_blob(package, d["driver"])
        stats = account_draw(d, package, projected, masks[name])
        longest = max(longest, stats.pop("largest_single_mask_run_with_omissions"))
        totals.update(stats)
        per_layers[d["layers"]].update(stats)
    if not totals["front_projected_area_px2"] or len(prior) != 131:
        raise ValueError("The native replay had no front-facing visible area")
    comparison = read_json(projected.parent / "primitive-probe.json")
    if (comparison["viewport"] != [WIDTH, HEIGHT] or comparison["msaa"] != 4
            or comparison["triangles"] != 192 or comparison["classified_zero"] != 80
            or comparison["complete_image_comparisons"] != 2 or comparison["bytes_per_image"] != WIDTH * HEIGHT * 4
            or not comparison["invalid_classification_changed_image"]):
        raise ValueError("The exact primitive-ID shader comparison has a different scope")
    return {
        "archive_viewport": summary["viewport"], "multisample_count": fixture["multisample_count"],
        "verified_cast_rows": fixture["verified_cast_rows"], "captured_gpu_output": summary["captured_sequence"],
        "native_vertex_replay": log, "weight_textures": len(masks), "bilinear_filter_additional_halo_texels": MASK_HALO,
        "native_primitive_flag_comparison": comparison,
        "geometry_and_area": totals, "geometry_by_layer_count": per_layers,
        "longest_contiguous_triangle_run_with_guaranteed_zero_layer": longest,
        "potential_fraction_of_extra_layer_samples": totals["projected_omitted_layer_sampling_area"] /
                                                          totals["projected_original_extra_layer_sampling_area"],
        "potential_fraction_of_all_terrain_samples": totals["projected_omitted_layer_sampling_area"] /
                                                       totals["projected_all_original_sampling_area"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("projected", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.inputs, args.projected), indent=2))
