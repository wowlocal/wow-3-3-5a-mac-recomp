"""Measure continuous zero-alpha regions across the original bilinear mip levels."""

from collections import defaultdict
from math import floor, isfinite
from pathlib import Path
from runpy import run_path
import struct


projected_area = run_path(str(Path(__file__).with_name("summarize-raid-native-5k-terrain-geometry.py")))["projected_area"]


def mip_support(material, directory):
    raw = (directory / material["support"]).read_bytes()
    levels = []
    offset = 0
    for level in material["levels"]:
        width, height = level["dimensions"]
        texels = width * height
        support = raw[offset:offset + texels]
        if len(support) != texels or set(support) - {0, 1}:
            raise ValueError("Incomplete exact native alpha support")
        if 1 in support:
            levels.append((width, height, support))
        offset += texels
    if offset != len(raw):
        raise ValueError("Unexpected alpha-support extent")
    return levels


def bands(sizes, low, high):
    # The four bilinear texels stay fixed between adjacent texel centers.
    centers = {(i + 0.5) / size for size in sizes for i in range(size)}
    boundaries = sorted({low, high} | {center for center in centers if low < center < high})
    return [(left, right, (left + right) * 0.5) for left, right in zip(boundaries, boundaries[1:])]


def footprint(center, extent):
    base = floor(center * extent - 0.5)
    return max(0, min(extent - 1, base)), max(0, min(extent - 1, base + 1))


def zero_regions(material, directory, domain):
    levels = mip_support(material, directory)
    columns = bands({width for width, _, _ in levels}, domain[0], domain[1])
    rows = bands({height for _, height, _ in levels}, domain[2], domain[3])
    x_taps = [[footprint(center, width) for width, _, _ in levels] for _, _, center in columns]
    y_taps = [[footprint(center, height) for _, height, _ in levels] for _, _, center in rows]
    rectangles = []
    open_runs = {}
    nonzero_bounds = [float("inf"), float("-inf"), float("inf"), float("-inf")]
    for (bottom, top, _), row_taps in zip(rows, y_taps):
        runs = []
        first = None
        for column, column_taps in enumerate(x_taps):
            possible = any(
                alpha[y0 * width + x0] or alpha[y0 * width + x1] or
                alpha[y1 * width + x0] or alpha[y1 * width + x1]
                for (width, _, alpha), (x0, x1), (y0, y1) in zip(levels, column_taps, row_taps)
            )
            if possible:
                nonzero_bounds[0] = min(nonzero_bounds[0], columns[column][0])
                nonzero_bounds[1] = max(nonzero_bounds[1], columns[column][1])
                nonzero_bounds[2] = min(nonzero_bounds[2], bottom)
                nonzero_bounds[3] = max(nonzero_bounds[3], top)
                if first is not None:
                    runs.append((first, column))
                    first = None
            elif first is None:
                first = column
        if first is not None:
            runs.append((first, len(columns)))
        next_runs = {run: open_runs.pop(run, bottom) for run in runs}
        rectangles.extend((columns[a][0], columns[b - 1][1], start, bottom)
                          for (a, b), start in open_runs.items())
        open_runs = next_runs
    rectangles.extend((columns[a][0], columns[b - 1][1], start, rows[-1][1])
                      for (a, b), start in open_runs.items())
    return rectangles, nonzero_bounds


def clip(vertices, component, boundary, sign):
    if not vertices:
        return []
    result = []
    for previous, vertex in zip(vertices[-1:] + vertices[:-1], vertices):
        before = sign * (previous[component] - boundary)
        after = sign * (vertex[component] - boundary)
        if (before >= 0) != (after >= 0):
            amount = before / (before - after)
            result.append(tuple(x + amount * (y - x) for x, y in zip(previous, vertex)))
        if after >= 0:
            result.append(vertex)
    return result


def clip_rectangle(vertices, rectangle):
    for component, boundary, sign in zip((4, 4, 5, 5), rectangle, (1, -1, 1, -1)):
        vertices = clip(vertices, component, boundary, sign)
    return vertices


def area(vertices, winding, cull):
    signed = projected_area([vertex[:4] for vertex in vertices])
    front = signed > 0 if winding == "Clockwise" else signed < 0
    if (cull == "Back" and not front) or (cull == "Front" and front):
        return 0
    return abs(signed)


def summarize(manifest, directory):
    meshes = []
    domain = [float("inf"), float("-inf"), float("inf"), float("-inf")]
    for draw in manifest["draws"]:
        raw = Path(draw["vertex"]).read_bytes()
        vertices = [row[:4] + row[8:10] for row in struct.iter_unpack("<16f", raw)]
        if any(not isfinite(field) for vertex in vertices for field in vertex):
            raise ValueError("The original vertex shader did not return finite texture coordinates")
        indices = tuple(i for i, in struct.iter_unpack("<I", Path(draw["indices"]).read_bytes()))
        if len(indices) != draw["count"] or not indices or len(indices) % 3 or max(indices) >= len(vertices):
            raise ValueError("The compact indices do not match the captured geometry")
        meshes.append((draw, vertices, indices))
        for bound, component in ((0, 4), (2, 5)):
            domain[bound] = min(domain[bound], min(vertex[component] for vertex in vertices) - 1)
            domain[bound + 1] = max(domain[bound + 1], max(vertex[component] for vertex in vertices) + 1)
    regions = {key: zero_regions(value, directory, domain) for key, value in manifest["materials"].items()}
    stats = defaultdict(lambda: {"native_projected_area": 0, "all_mip_zero_area": 0, "outside_support_rectangle_area": 0,
                                 "whole_triangles_in_one_zero_region": 0, "whole_triangle_area": 0})
    for draw, vertices, indices in meshes:
        key, winding, cull = draw["material"], draw["winding"], draw["cull"]
        rectangles, support_bounds = regions[key]
        result = stats[key]
        for at in range(0, len(indices), 3):
            triangle = [vertices[i] for i in indices[at:at + 3]]
            size = area(triangle, winding, cull)
            result["native_projected_area"] += size
            if not size or any(vertex[3] <= 0 for vertex in triangle):
                continue
            inside = area(clip_rectangle(triangle, support_bounds), winding, cull)
            result["outside_support_rectangle_area"] += max(0, size - inside)
            u0, u1 = min(v[4] for v in triangle), max(v[4] for v in triangle)
            v0, v1 = min(v[5] for v in triangle), max(v[5] for v in triangle)
            removed = 0
            for rectangle in rectangles:
                x0, x1, y0, y1 = rectangle
                if u0 >= x1 or u1 <= x0 or v0 >= y1 or v1 <= y0:
                    continue
                if x0 <= u0 and u1 <= x1 and y0 <= v0 and v1 <= y1:
                    result["whole_triangles_in_one_zero_region"] += 1
                    result["whole_triangle_area"] += size
                    removed = size
                    break
                removed += area(clip_rectangle(triangle, rectangle), winding, cull)
            if removed > size * 1.00001:
                raise ValueError("Overlapping zero rectangles double-counted projected area")
            result["all_mip_zero_area"] += removed
    totals = {field: sum(values[field] for values in stats.values()) for field in next(iter(stats.values()))}
    for key, (rectangles, _) in regions.items():
        stats[key]["rectangles"] = len(rectangles)
    total_area = totals["native_projected_area"]
    return {"totals": totals, "by_material": stats,
            "all_mip_zero_area_fraction": totals["all_mip_zero_area"] / total_area,
            "support_rectangle_outside_fraction": totals["outside_support_rectangle_area"] / total_area,
            "whole_triangle_fraction": totals["whole_triangle_area"] / total_area}
