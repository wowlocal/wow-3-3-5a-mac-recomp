#!/usr/bin/env python3
"""Bound tight sprite geometry for the late native 5K effect draws.

The material replay changed zero pixels with a +0.5 LOD bias, so these draws sample mip 0. For each material,
take the convex hull of the bilinear support of nonzero mip-0 alpha texels. Clip each captured triangle's material
UV triangle against that hull and weight the removed fraction by the triangle's projected 5120 x 2880 area.
Triangles spanning more than one texture period or with nonpositive clip W are kept whole. The UV-to-screen mapping is treated as affine
within each triangle, and the bound ignores the lookup texture, vertex alpha and depth rejection.
"""
import json
import struct
import sys
from pathlib import Path

WIDTH, HEIGHT = 5120, 2880


def hull(points):
    points = sorted(set(points))
    if len(points) < 3:
        return points
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def area(poly):
    return 0.5 * abs(sum(poly[i][0] * poly[i - 1][1] - poly[i - 1][0] * poly[i][1] for i in range(len(poly))))


def clip(subject, convex):
    # Sutherland-Hodgman against a counter-clockwise convex polygon.
    out = subject
    for i in range(len(convex)):
        a, b = convex[i - 1], convex[i]
        inside = lambda p: (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) >= 0
        def meet(p, q):
            dx, dy = q[0] - p[0], q[1] - p[1]
            ex, ey = b[0] - a[0], b[1] - a[1]
            den = ex * dy - ey * dx
            t = (ex * (a[1] - p[1]) - ey * (a[0] - p[0])) / den if den else 0.0
            return (p[0] + t * dx, p[1] + t * dy)
        source, out = out, []
        for j in range(len(source)):
            p, q = source[j - 1], source[j]
            if inside(q):
                if not inside(p):
                    out.append(meet(p, q))
                out.append(q)
            elif inside(p):
                out.append(meet(p, q))
        if not out:
            return []
    return out


def triangle_hull(raw, w, h, uv, limit=262144):
    """Hull of the repeat-addressed bilinear support of the texels under one UV triangle's bounds."""
    x0, x1 = int(min(p[0] for p in uv) * w - 1.5), int(max(p[0] for p in uv) * w + 1.5)
    y0, y1 = int(min(p[1] for p in uv) * h - 1.5), int(max(p[1] for p in uv) * h + 1.5)
    if (x1 - x0 + 1) * (y1 - y0 + 1) > limit:
        return None
    corners = []
    for y in range(y0, y1 + 1):
        row = (y % h) * w
        for x in range(x0, x1 + 1):
            if raw[row + x % w]:
                for cx in (x - 0.5, x + 1.5):
                    for cy in (y - 0.5, y + 1.5):
                        corners.append((cx / w, cy / h))
    return hull(corners)


def support_hull(package, info):
    w, h = info["width"], info["height"]
    raw = (package / info["support"]).read_bytes()[: w * h]
    zero = raw.count(0)
    if zero != info["levels"][0]["alpha_zero"]:
        raise SystemExit("support plane differs from the audited mip-0 alpha")
    corners = []
    for y in range(h):
        for x in range(w):
            if raw[y * w + x]:
                # Bilinear filtering can carry a texel's alpha up to one texel from its center.
                for cx in (x - 0.5, x + 1.5):
                    for cy in (y - 0.5, y + 1.5):
                        corners.append((min(max(cx / w, 0.0), 1.0), min(max(cy / h, 0.0), 1.0)))
    edges = any(raw[y * w] or raw[y * w + w - 1] for y in range(h)) or any(raw[x] or raw[(h - 1) * w + x] for x in range(w))
    return hull(corners), 1.0 - zero / (w * h), edges, raw


def main():
    package = Path(sys.argv[1])
    manifest = json.loads((package / "manifest.json").read_text())
    hulls = {key: support_hull(package, info) for key, info in manifest["materials"].items()}
    total = kept = kept_local = 0.0
    whole = triangles = 0
    by_material = {}
    for draw in manifest["draws"]:
        vertex = Path(draw["vertex"]).read_bytes()
        index = struct.unpack(f"<{draw['count']}I", Path(draw["indices"]).read_bytes())
        convex, _, _, raw = hulls[draw["material"]]
        info = manifest["materials"][draw["material"]]
        row = by_material.setdefault(draw["material"], [0.0, 0.0])
        for t in range(0, len(index), 3):
            verts = [struct.unpack_from("<16f", vertex, 64 * i) for i in index[t:t + 3]]
            triangles += 1
            if any(v[3] <= 0 for v in verts):
                whole += 1
                continue
            screen = [((v[0] / v[3] * 0.5 + 0.5) * WIDTH, (v[1] / v[3] * 0.5 + 0.5) * HEIGHT) for v in verts]
            projected = area(screen)
            uv = [(v[8], v[9]) for v in verts]
            total += projected
            row[0] += projected
            uv_area = area(uv)
            local = triangle_hull(raw, info["width"], info["height"], uv) if uv_area else None
            if local is None:
                kept_local += projected
            else:
                ordered = uv if (uv[1][0] - uv[0][0]) * (uv[2][1] - uv[0][1]) - (uv[1][1] - uv[0][1]) * (uv[2][0] - uv[0][0]) > 0 else uv[::-1]
                kept_local += projected * min(area(clip(ordered, local)) / uv_area if local else 0.0, 1.0)
            # Under repeat addressing a triangle inside one texture period maps back into [0, 1].
            # Clamp-to-edge with the all-zero edge texels would remove more, so this keeps the smaller bound.
            shift = [min(p[axis] for p in uv) // 1 for axis in (0, 1)]
            uv = [(p[0] - shift[0], p[1] - shift[1]) for p in uv]
            if uv_area == 0 or any(not (0 <= c <= 1) for p in uv for c in p):
                whole += 1
                kept += projected
                row[1] += projected
                continue
            fraction = area(clip(uv, convex)) / uv_area if convex else 0.0
            kept += projected * min(fraction, 1.0)
            row[1] += projected * min(fraction, 1.0)
    print(json.dumps({
        "triangles": triangles,
        "kept_whole_triangles": whole,
        "projected_area": total,
        "hull_removed_fraction": 1 - kept / total,
        "triangle_hull_removed_fraction": 1 - kept_local / total,
        "materials": {key: {"mip0_nonzero_alpha_fraction": hulls[key][1], "hull_uv_area": area(hulls[key][0]),
                            "edge_texels_nonzero": hulls[key][2],
                            "removed_fraction": 1 - by_material[key][1] / by_material[key][0] if by_material.get(key, [0])[0] else None}
                      for key in hulls},
    }, indent=1))


if __name__ == "__main__":
    main()
