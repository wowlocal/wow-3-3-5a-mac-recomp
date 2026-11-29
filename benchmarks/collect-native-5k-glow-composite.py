"""Export the actual first draw of the final native 5K render pass."""

import argparse
import hashlib
import json
from pathlib import Path
from runpy import run_path
import struct
import subprocess


HERE = Path(__file__).resolve().parent
CAPTURE = run_path(str(HERE / "analyze-raid-native-5k-terrain-lighting.py"))
GEOMETRY = CAPTURE["GEOMETRY"]
RESOURCE = GEOMETRY["resource"]
SIZE = (5120, 2880)


def image(debugger, command, path, size):
    png = path.with_suffix(".png")
    result = debugger.run(f"fetch {command} --out {png}")
    fetch, = (row for row in result if row.get("files"))
    if (fetch["width"], fetch["height"]) != size or not png.exists():
        raise ValueError(f"The archived texture has the wrong dimensions at {command}")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-threads", "1", "-i", str(png),
                    "-f", "rawvideo", "-pix_fmt", "rgba", "-threads", "1", str(path)], check=True)
    if path.stat().st_size != size[0] * size[1] * 4:
        raise ValueError("The decoded texture does not cover the full target")


def extract(debugger, frame, folder):
    folder.mkdir()
    location = frame["final"] + "/draw0"
    node, draw, pipeline, fragment, vertex, attachment = debugger.run(
        f"go {location}", f"info {location}", f"info {location}/pipeline",
        f"go {location}/fragment", f"go {location}/vertex", f"info {location}/color0")
    if (draw["primitiveType"] != "TriangleStrip" or draw["indexCount"] != "4" or draw["indexType"] != "UInt16"
            or draw["instanceCount"] != "1" or draw["baseVertex"] != "0" or draw["baseInstance"] != "0"
            or draw["Cull mode"] != "None" or pipeline["sampleCount"] != "4" or "depth" in pipeline
            or "blendEnabled: no" not in pipeline["colorAttachments"]
            or "writeMask:    RGBA" not in pipeline["colorAttachments"]
            or "buffer 20 (stride=32, perVertex)" not in pipeline["vertexLayout"]
            or attachment["loadAction"] != "Load" or attachment["pixelFormat"] != "RGBA8Unorm"):
        raise ValueError("The original first post-scene draw or load policy changed")
    groups = tuple({row["name"]: row for row in stage["children"]} for stage in (vertex, fragment))
    if not {"buf[1]", "buf[2]", "buf[20]"} <= groups[0].keys() or "buf[2]" not in groups[1]:
        raise ValueError("The original fixed-function and vertex buffers are unavailable")
    expected_samplers = ("sam[0]", "sam[1]")
    sampler_refs = [groups[1][slot]["values"][-1]["value"] for slot in expected_samplers]
    if sampler_refs[0] != sampler_refs[1]:
        raise ValueError("The two glow samplers differ")
    sampler, = debugger.run(f"info {sampler_refs[0]} --all")
    if any(sampler[key] != expected for key, expected in {
        "minFilter": "Linear", "magFilter": "Linear", "mipFilter": "NotMipmapped",
        "sAddressMode": "ClampToEdge", "tAddressMode": "ClampToEdge",
        "normalizedCoordinates": "no", "maxAnisotropy": "1",
    }.items()):
        raise ValueError("The glow sampler state changed")
    api = int(GEOMETRY["API"].search(node["links"]["a"])[1])
    entries = debugger.run(*(f"info /api_calls/api{i}" for i in range(api - 24, api)))
    seek = {
        "vertices": ("setVertexBuffer:offset:atIndex:", "20"),
        "fixed": ("setFragmentBuffer:offset:atIndex:", "2"),
    }
    offsets = {name: int(next(row["offset"] for row in reversed(entries)
                             if method in row["text"] and row.get("index") == index))
               for name, (method, index) in seek.items()}
    if offsets["fixed"] != int(next(row["offset"] for row in reversed(entries)
                                   if "setVertexBuffer:offset:atIndex:" in row["text"] and row.get("index") == "2")):
        raise ValueError("The two stages disagree on fixed-function state")

    debugger.run(f"go {location}/vertex")
    vertices = RESOURCE(debugger, location + "/vertex/buf[20]", folder / "vertices-original.bin")
    transient = RESOURCE(debugger, location + "/vertex/buf[2]", folder / "transient.bin")
    driver = RESOURCE(debugger, location + "/vertex/buf[1]", folder / "driver.bin")
    index_offset = int(draw["indexBufferOffset"])
    indices = transient[index_offset:index_offset + 8]
    if set(struct.unpack("<4H", indices)) != {0, 1, 2, 3}:
        raise ValueError("The original composite no longer uses a four-vertex quad")
    fixed_offset = offsets["fixed"]
    bound = {
        "vertices": vertices[offsets["vertices"]:offsets["vertices"] + 4 * 32],
        "indices": indices,
        "fixed": transient[fixed_offset:fixed_offset + 6384],
        "driver": driver,
    }
    result = {"sequence": frame["sequence"], "archived_load_action": attachment["loadAction"]}
    for name, content in bound.items():
        target = folder / f"{name}.bin"
        target.write_bytes(content)
        result[name] = str(target)
    for stage in ("vertex", "fragment"):
        path = f"{location}/{stage}/sources"
        rows = debugger.run(f"go {path}", "list --all")
        source, = [row["name"] for row in rows[-1]["children"]]
        name = folder / f"{stage}.msl"
        RESOURCE(debugger, f"{path}/{source}", name)
        result[stage + "_source"] = str(name)
    for name, command, size in (
        ("scene", location + "/fragment/tex[0]", SIZE),
        ("blur", location + "/fragment/tex[1]", (1280, 720)),
        ("archive_samples", location + "/color0", SIZE),
    ):
        target = folder / f"{name}.rgba"
        debugger.run(f"go {location}")
        image(debugger, command, target, size)
        result[name] = str(target)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("session", type=int)
    parser.add_argument("private_inputs", type=Path)
    args = parser.parse_args()
    fixture, frames = CAPTURE["fixture_and_frames"](args.capture)
    debugger = GEOMETRY["Debugger"](args.capture, args.session, "raid-burst.gputrace")
    CAPTURE["command_groups"](debugger, frames)
    output = args.private_inputs.resolve()
    output.mkdir()
    inputs = [extract(debugger, frame, output / str(frame["sequence"])) for frame in frames]
    manifest = {"verified_fixture": fixture, "frames": inputs,
                "archive_sha256": hashlib.sha256((args.capture / "raid-burst.gputrace/capture").read_bytes()).hexdigest()}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
