"""Collect bound Metal resources and measure an alpha crop in one verified frame.

Recovered game buffers and Metal sources stay in the private capture directory.
The geometry estimates precede depth testing and contain no GPU timing.
"""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
from runpy import run_path
import struct
import subprocess

HERE = Path(__file__).resolve().parent
REPLAY = run_path(str(HERE / "summarize-raid-native-5k-replay-prefixes.py"))
ARB = run_path(str(HERE / "summarize-raid-native-5k-arb-textures.py"))
W, H = 5120, 2880
ALPHA_BAND = (0.5 / 64 - 0.001, 63.5 / 64 + 0.001)
CLIP_PLANES = (
    lambda v: v[3] + v[0], lambda v: v[3] - v[0],
    lambda v: v[3] + v[1], lambda v: v[3] - v[1],
    lambda v: v[2], lambda v: v[3] - v[2],
)
ALPHA_PLANES = (lambda v: v[4] - ALPHA_BAND[0], lambda v: ALPHA_BAND[1] - v[4])
VERTEX_SHA256 = "262d6c09de24aa064fdb87bae709409a78f140edf67fde9b26f982987a984031"


def gpu(root, session, *commands):
    args = ["gpudebug", "--json", "-s", str(session)]
    for command in commands:
        args.extend(("-c", command))
    process = subprocess.run(args, cwd=root, check=True, capture_output=True, text=True)
    if process.stderr.strip():
        raise RuntimeError(process.stderr)
    return list(REPLAY["json_records"](process.stdout))


def slots(listing, kind, prefix):
    found = {}
    for binding in listing:
        index = re.fullmatch(rf"{kind}\[(\d+)\]", binding["name"])
        first = next(iter(binding.get("values", [])), None)
        if index and first is not None:
            resource = re.search(rf"@{prefix}(\d+)\b", binding["values"][-1]["value"])
            if resource:
                found[int(index[1])] = resource[1]
    return found


def descriptors(root, session, prefix, resources):
    result = {}
    resources = sorted(set(resources), key=int)
    for first in range(0, len(resources), 24):
        subset = resources[first:first + 24]
        values = gpu(root, session, *(f"info @{prefix}{i} --all" for i in subset))
        if len(values) != len(subset):
            raise ValueError(f"Missing {prefix} descriptions")
        result.update(zip(subset, values))
    return result


def read_draws(root, session):
    case = root / "native-5k-arb-alpha-audit"
    status, = gpu(root, session, "status")
    if (Path(status["trace"]).resolve() != (case / "raid-frame.gputrace").resolve()
            or status["replayer"]["state"] != "ready"):
        raise ValueError("Open the recorded native 5K frame and wait for replay")
    log = (case / "client.log").read_text()
    _, sequence, _, labels = REPLAY["CAPTURE"]["read_capture_log"](case / "client.log")
    capture = log.split("WMGL_CAPTURE begin", 1)[1].split("WMGL_CAPTURE end", 1)[0]
    observations = [tuple(map(int, row)) for row in ARB["ALPHA"].findall(capture)]
    if len(observations) != len(labels):
        raise ValueError("Missing alpha metadata in the frame")
    targets = [(i, shader) for i, (shader, *flags) in enumerate(observations[:905])
               if i > 569 and flags == [1, 518, 0, 1]]
    if Counter(shader for _, shader in targets) != {14: 104, 20: 131}:
        raise ValueError("The selected main-pass transparent group differs")
    draws = []
    for offset in range(0, len(targets), 16):
        batch = targets[offset:offset + 16]
        records = gpu(root, session, *(command for index, _ in batch for command in (
            f"go /commands/cb1/re0/draw{index}", "info", "info pipeline", "go vertex", "go ../fragment",
        )))
        if len(records) != 5 * len(batch):
            raise ValueError("Incomplete native pipeline or binding state")
        for j, (index, shader) in enumerate(batch):
            node, command, pipeline, vertex, fragment = records[5 * j:5 * j + 5]
            color = [row for row in node["children"] if row["name"] == "color0"]
            if (len(color) != 1 or "5120x2880 RGBA8Unorm" not in color[0]["values"][-1]["value"]
                    or pipeline["sampleCount"] != "4" or command["primitiveType"] != "Triangle"):
                raise ValueError(f"Unexpected target or topology on draw {index}")
            tex = slots(fragment["children"], "tex", "tex")
            sam = slots(fragment["children"], "sam", "sam")
            count = 1 if shader == 14 else 2
            draws.append({
                "draw": index, "shader": shader, "api": node["links"]["a"].split("/")[-1],
                "command": command, "layout": pipeline["vertexLayout"],
                "vertex_program": re.search(r"\((lib\d+)\b", pipeline["vertex"])[1],
                "fragment_program": re.search(r"\((lib\d+)\b", pipeline["fragment"])[1],
                "vertex_buffers": slots(vertex["children"], "buf", "buf"),
                "textures": [tex[k] for k in range(count)], "samplers": [sam[k] for k in range(count)],
            })
    textures = descriptors(root, session, "tex", (tex for row in draws for tex in row["textures"]))
    samplers = descriptors(root, session, "sam", (sam for row in draws for sam in row["samplers"]))
    return sequence, draws, textures, samplers


def vertex_offsets(root, session, targets):
    head, = gpu(root, session, "go /api_calls")
    state = None
    offsets = {}
    for start in range(1, head["totalCount"] + 1, 192):
        end = min(start + 191, head["totalCount"])
        _, entries = gpu(root, session, "go /api_calls", f"list {start}-{end}")
        for entry in entries["children"]:
            if not entry.get("values"):
                continue
            command = entry["values"][-1]["value"]
            if "MTLRenderCommandEncoder endEncoding" in command:
                state = None
            match = re.search(r"setVertexBuffer:@buf(\d+) offset:(\d+) atIndex:20\]", command)
            if match:
                state = (match[1], int(match[2]))
            match = re.search(r"setVertexBufferOffset:(\d+) atIndex:20\]", command)
            if match and state:
                state = (state[0], int(match[1]))
            if entry["name"] in targets:
                if not state or "drawIndexedPrimitives" not in command:
                    raise ValueError("Unknown effective vertex binding")
                offsets[entry["name"]] = state
    if set(offsets) != targets:
        raise ValueError("Missing Metal vertex bind state")
    return offsets


def clip(polygon, planes):
    for plane in planes:
        if not polygon:
            break
        kept = []
        previous = polygon[-1]
        p = plane(previous)
        for current in polygon:
            c = plane(current)
            if (p >= 0) != (c >= 0):
                t = p / (p - c)
                kept.append(tuple(a + (b - a) * t for a, b in zip(previous, current)))
            if c >= 0:
                kept.append(current)
            previous, p = current, c
        polygon = kept
    return polygon


def screen(polygon):
    return [(W * (x / w + 1) / 2, H * (1 - y / w) / 2) for x, y, _, w, _ in polygon if w > 0]


def area(polygon):
    if len(polygon) < 3:
        return 0.0
    return sum(x * v - y * u for (x, y), (u, v) in zip(polygon, polygon[1:] + polygon[:1])) / 2


def screen_scissor(kept, source):
    if not kept:
        return 0.0
    xy = [point for polygon in kept for point in polygon]
    x0 = max(0, math.floor(min(x for x, _ in xy)) - 1)
    x1 = min(W, math.ceil(max(x for x, _ in xy)) + 1)
    y0 = max(0, math.floor(min(y for _, y in xy)) - 1)
    y1 = min(H, math.ceil(max(y for _, y in xy)) + 1)
    bounds = (lambda v: v[0] - x0, lambda v: x1 - v[0], lambda v: v[1] - y0, lambda v: y1 - v[1])
    return sum(abs(area(clip(polygon, bounds))) for polygon in source)


def decode_draw(row, offset, raw):
    index = row["draw"]
    read = lambda name: (raw / f"{name}-{index}.bin").read_bytes()
    indices, vertices = read("index"), read("vertex")
    env = list(struct.iter_unpack("<ffff", read("uniform")))
    flags, = struct.unpack_from("<I", read("driver"), 8)
    command = row["command"]
    first, count, base = map(int, (command["indexBufferOffset"], command["indexCount"], command["baseVertex"]))
    if count < 3 or count % 3 or first + 2 * count > len(indices) or len(env) != 34 or flags & ~3:
        raise ValueError(f"Invalid draw replay inputs at {index}")
    triangles = list(struct.iter_unpack("<HHH", indices[first:first + 2 * count]))
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))
    transformed, opacity = {}, {}
    original_polys, kept_polys = [], []
    transparent = 0
    for tri in triangles:
        geometry = []
        for i in tri:
            address = offset + 16 * (base + i)
            if not 0 <= address <= len(vertices) - 16:
                raise ValueError(f"Invalid vertex read at draw {index}")
            if i not in transformed:
                pos = struct.unpack_from("<fff", vertices, address) + (1.0,)
                obj = tuple(dot(pos, env[k]) for k in (31, 32, 33)) + (1.0,)
                x, y, z, w = (dot(obj, env[k]) for k in (2, 3, 4, 5))
                transformed[i] = (x, y if flags & 2 else -y, z if flags & 1 else (z + w) / 2, w, dot(obj, env[8]))
                opacity[i] = vertices[address + 15]
            geometry.append(transformed[i])
        transparent += all(opacity[i] == 0 for i in tri)
        if not all(math.isfinite(value) for v in geometry for value in v):
            raise ValueError(f"Nonfinite geometry at draw {index}")
        original = clip(geometry, CLIP_PLANES)
        original_screen = screen(original)
        signed = area(original_screen)
        front = (signed > 0) == (command["Front facing winding"] == "Clockwise")
        cull = command.get("Cull mode", "None")
        if not signed or (cull == "Back" and not front) or (cull == "Front" and front):
            continue
        original_polys.append(original_screen)
        kept = screen(clip(original, ALPHA_PLANES))
        if kept:
            kept_polys.append(kept)
    return {
        "draw": index, "triangles": len(triangles), "vertices_per_draw": len(opacity),
        "zero_alpha_vertices": sum(v == 0 for v in opacity.values()), "all_zero_alpha_triangles": transparent,
        "geometric_area_before_depth": sum(abs(area(p)) for p in original_polys),
        "area_kept_by_uv_clip": sum(abs(area(p)) for p in kept_polys),
        "area_kept_by_per_draw_scissor": screen_scissor(kept_polys, original_polys),
        "min_s": min(v[4] for v in transformed.values()), "max_s": max(v[4] for v in transformed.values()),
    }


def projection(root, session, scratch, draws):
    raw = scratch / "vertex-data"
    raw.mkdir(exist_ok=True)
    draws = [row for row in draws if row["shader"] == 20]
    offsets = vertex_offsets(root, session, {row["api"] for row in draws})
    checks = {
        ("draw658", "fragment", "lib3"): "fragment-14.metal",
        ("draw708", "fragment", "lib6"): "fragment-20.metal",
        ("draw708", "vertex", "lib49"): "vertex-lib49.metal",
    }
    for (draw, stage, lib), filename in checks.items():
        gpu(root, session, f"go /commands/cb1/re0/{draw}/{stage}/sources",
            f"fetch {lib}-source --out {(scratch / filename).relative_to(root)}")
    vertex_sha = hashlib.sha256((scratch / "vertex-lib49.metal").read_bytes()).hexdigest()
    fragment = [(scratch / f"fragment-{program}.metal").read_text() for program in (14, 20)]
    if (vertex_sha != VERTEX_SHA256
            or "ff_tex0 [[texture(0)]]" not in fragment[0]
            or "ff_tex1 [[texture(0)]]" not in fragment[1] or "ff_tex0 [[texture(1)]]" not in fragment[1]):
        raise ValueError("The archived vertex formulas or fragment inputs differ")

    results = []
    for start in range(0, len(draws), 12):
        batch = draws[start:start + 12]
        commands = []
        for row in batch:
            index = row["draw"]
            command = row["command"]
            buffer, _ = offsets[row["api"]]
            if (row["vertex_program"] != "lib49" or "stride=16, perVertex" not in row["layout"]
                    or "attr4   UChar4Normalized  @12" not in row["layout"]
                    or "attr16  Float3            @0" not in row["layout"] or row["vertex_buffers"][20] != buffer
                    or command["instanceCount"] != "1" or command["indexType"] != "UInt16"):
                raise ValueError(f"Unexpected vertex format or input at draw {index}")
            commands.extend((
                f"go /commands/cb1/re0/draw{index}",
                f"fetch indexBuffer --out {(raw / f'index-{index}.bin').relative_to(root)}", "go vertex",
                f"fetch buf[20] --out {(raw / f'vertex-{index}.bin').relative_to(root)}",
                f"fetch buf[0] --out {(raw / f'uniform-{index}.bin').relative_to(root)}",
                f"fetch buf[1] --out {(raw / f'driver-{index}.bin').relative_to(root)}",
            ))
        gpu(root, session, *commands)
        for row in batch:
            results.append(decode_draw(row, offsets[row["api"]][1], raw))
    return results


def summarize(root, session, scratch):
    sequence, draws, textures, samplers = read_draws(root, session)
    projected = projection(root, session, scratch, draws)
    keys = ["triangles", "vertices_per_draw", "zero_alpha_vertices", "all_zero_alpha_triangles",
            "geometric_area_before_depth", "area_kept_by_uv_clip", "area_kept_by_per_draw_scissor"]
    totals = {key: sum(row[key] for row in projected) for key in keys}
    totals.update({"min_s": min(row["min_s"] for row in projected), "max_s": max(row["max_s"] for row in projected)})
    alpha = {}
    for program in (14, 20):
        rows = [row for row in draws if row["shader"] == program]
        for slot in range(len(rows[0]["textures"])):
            conditions = Counter()
            for row in rows:
                texture = textures[row["textures"][slot]]
                sampler = samplers[row["samplers"][slot]]
                fields = (texture["pixelFormat"], texture.get("mipmapLevelCount", "1"), sampler["mipFilter"],
                          sampler.get("maxAnisotropy", "1"), sampler["sAddressMode"], sampler["tAddressMode"])
                conditions[fields] += 1
            alpha[f"{program}.{slot}"] = {
                "draws": len(rows), "distinct_texture_views": len({row["textures"][slot] for row in rows}),
                "filtering": [{"format": key[0], "mip_levels": int(key[1]), "mip_filter": key[2], "anisotropy": int(key[3]),
                               "wrap_s": key[4], "wrap_t": key[5], "draws": count}
                              for key, count in sorted(conditions.items())],
            }
    gpu_tex, = {row["textures"][0] for row in draws if row["shader"] == 20}
    small = textures[gpu_tex]
    gradient_samplers = [samplers[row["samplers"][0]] for row in draws if row["shader"] == 20]
    expected = {"minFilter": "Linear", "magFilter": "Linear", "mipFilter": "NotMipmapped",
                "normalizedCoordinates": "yes", "sAddressMode": "ClampToEdge", "tAddressMode": "ClampToEdge"}
    if (small["dimensions"] != "64x8" or small["pixelFormat"] != "RGBA8Unorm"
            or small.get("mipmapLevelCount", "1") != "1"
            or any(any(sampler[key] != value for key, value in expected.items())
                   or sampler.get("maxAnisotropy", "1") != "1" for sampler in gradient_samplers)):
        raise ValueError("The dual-texture group's shared input changed")
    return {
        "capture_completed_output": sequence, "target": [W, H], "samples": 4,
        "observed_resources": len(textures), "observed_samplers": len(samplers), "bindings": alpha,
        "shared_single_level_texture": {"dimensions": small["dimensions"], "format": small["pixelFormat"]},
        "shader_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in scratch.glob("*.metal") if path.name in (
                              "fragment-14.metal", "fragment-20.metal", "vertex-lib49.metal")},
        "expanded_bilinear_s_interval": ALPHA_BAND, "geometry_projection": totals,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("session", type=int)
    args = parser.parse_args()
    root = args.capture_root.resolve()
    scratch = root / "tail-coverage-5k"
    scratch.mkdir(exist_ok=True)
    print(json.dumps(summarize(root, args.session, scratch), indent=2))
