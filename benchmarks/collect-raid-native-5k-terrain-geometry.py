"""Export the compact draw arguments from the verified native 5K terrain capture."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import struct
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
REPLAY = run_path(str(HERE / "summarize-raid-native-5k-replay-prefixes.py"))
ROOT = "/commands/cb1/re0"
REFERENCE = re.compile(r"^@buf(\d+)\b")
VERTEX_PROGRAM = re.compile(r"\((lib\d+)\b")
API = re.compile(r"(?:^|/)api_calls/api(\d+)$")
LAYOUT = re.compile(r"\s*buffer 20 \(stride=24, perVertex\):\s*attr3\s+Float3\s+@12\s*attr16\s+Float3\s+@0\s*")


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Debugger:
    def __init__(self, case, session, archive="raid-frame.gputrace"):
        self.case = case
        self.session = session
        status, = self.run("status")
        if (Path(status["trace"]).resolve() != (case / archive).resolve() or
                status["replayer"]["state"] != "ready"):
            raise ValueError("The GPU debugger did not open the verified native archive")

    def run(self, *commands):
        args = ["gpudebug", "--json", "-s", str(self.session)]
        for command in commands:
            args.extend(("-c", command))
        run = subprocess.run(args, cwd=self.case, check=True, capture_output=True, text=True)
        errors = [line for line in run.stdout.splitlines() if line.startswith("error:")]
        if run.stderr.strip() or errors:
            raise ValueError(run.stderr.strip() or errors[0])
        return list(REPLAY["json_records"](run.stdout))


def read_draws(debugger, terrain, layout_pattern=LAYOUT, surface_path=ROOT):
    draws = []
    for at in range(0, len(terrain), 12):
        batch = terrain[at:at + 12]
        result = debugger.run(*(cmd for row in batch for cmd in (
            f"go {surface_path}/draw{row['draw']}", "info", "info pipeline", "go vertex",
        )))
        if len(result) != len(batch) * 4:
            raise ValueError("The terrain archive skipped a draw or executable stage")
        for offset, binding in enumerate(batch):
            node, draw, pipeline, vertex = result[4 * offset:4 * offset + 4]
            slots = {row["name"]: row for row in vertex["children"] if row["name"].startswith("buf[")}
            layout = pipeline.get("vertexLayout", "")
            required = {"buf[0]", "buf[1]", "buf[20]"}
            if (
                draw["primitiveType"] != "Triangle" or draw["indexType"] not in ("UInt16", "UInt32")
                or draw["instanceCount"] != "1" or draw["baseInstance"] != "0" or int(draw["indexCount"]) % 3
                or pipeline["sampleCount"] != "4" or not layout_pattern.fullmatch(layout)
                or not required.issubset(slots)
                or any("inline" not in slots[name]["values"][-1]["value"] for name in ("buf[0]", "buf[1]"))
            ):
                raise ValueError(f"Unexpected terrain input at draw {binding['draw']}")
            stage = VERTEX_PROGRAM.search(pipeline["vertex"])[1]
            buf = REFERENCE.match(slots["buf[20]"]["values"][-1]["value"])[1]
            index = REFERENCE.match(draw["indexBuffer"])[1]
            api = int(API.search(node["links"]["a"])[1])
            draws.append({
                "draw": binding["draw"], "layers": binding["layers"], "fragment_program": binding["program"],
                "mask_texture": binding["mask_texture"], "mask_sampler": binding["mask_sampler"],
                "vertex_program": stage, "vertex_buffer": buf, "api_index": api,
                "indices": index, "index_type": draw["indexType"], "index_count": int(draw["indexCount"]),
                "index_offset": int(draw["indexBufferOffset"]), "base_vertex": int(draw["baseVertex"]),
                "cull_mode": draw.get("Cull mode"), "winding": draw.get("Front facing winding"),
            })
    return draws


def locate_offsets(debugger, draws):
    by_api = {row["api_index"]: row for row in draws}
    if len(by_api) != len(draws) or sorted(by_api) != list(by_api):
        raise ValueError("Original draw calls did not have distinct API positions")
    binding = None
    for start in range(0, max(by_api) + 1, 48):
        positions = range(start, min(start + 48, max(by_api) + 1))
        values = debugger.run(*(f"info /api_calls/api{i}" for i in positions))
        if len(values) != len(positions):
            raise ValueError("The original encoder's API journal has an unresolved command")
        for api, entry in zip(positions, values):
            method = entry.get("text", "")
            if "setVertexBuffer:offset:atIndex:" in method and entry.get("index") == "20":
                binding = REFERENCE.match(entry["buffer"])[1], int(entry["offset"])
            elif "setVertexBufferOffset:atIndex:" in method and entry.get("index") == "20":
                if binding is None:
                    raise ValueError("The encoder advanced an unbound attribute buffer")
                binding = binding[0], int(entry["offset"])
            row = by_api.get(api)
            if row is None:
                continue
            if (binding is None or binding[0] != row["vertex_buffer"]
                    or draw_args(entry) != original_args(row)):
                raise ValueError(f"Original bound bytes could not be confirmed at draw {row['draw']}")
            row["vertex_offset"] = binding[1]


def draw_args(entry):
    return (int(entry["indexCount"]), int(entry["indexBufferOffset"]), int(entry["baseVertex"]))


def original_args(row):
    return row["index_count"], row["index_offset"], row["base_vertex"]


def resource(debugger, command, path):
    result = debugger.run(f"fetch {command} --out {path}")
    fetched, = [item for item in result if item.get("files")]
    if len(fetched["files"]) != 1 or path.stat().st_size != fetched["size"]:
        raise ValueError("The fetched terrain resource extent differs from the archive")
    return path.read_bytes()


def fetch_inputs(debugger, draws, output, vertex_stride=24, surface_path=ROOT):
    output.mkdir(exist_ok=True)
    programs = {}
    with tempfile.TemporaryDirectory(prefix="terrain-native-input.") as temporary:
        staged = Path(temporary)
        for row in draws:
            stem = f"draw-{row['draw']:03d}"
            site = f"{surface_path}/draw{row['draw']}"
            program = row["vertex_program"]
            if program not in programs:
                source = output / f"{program}.metal"
                debugger.run(f"go {site}/vertex/sources")
                resource(debugger, f"{program}-source", source)
                programs[program] = sha(source)
            uniforms = resource(debugger, f"{site}/vertex/buf[0]", staged / f"{stem}-uniforms")
            mode = resource(debugger, f"{site}/vertex/buf[1]", staged / f"{stem}-driver")
            raw_indices = resource(debugger, f"{site}/indexBuffer", staged / f"{stem}-indices")
            raw_vertices = resource(debugger, f"{site}/vertex/buf[20]", staged / f"{stem}-vertices")
            index_format = "H" if row["index_type"] == "UInt16" else "I"
            elements = struct.unpack_from(f"<{row['index_count']}{index_format}", raw_indices, row["index_offset"])
            ids = sorted(set(elements))
            vertices = bytearray()
            for index in ids:
                final = row["base_vertex"] + index
                offset = row["vertex_offset"] + vertex_stride * final
                if final < 0 or not 0 <= offset <= len(raw_vertices) - vertex_stride:
                    raise ValueError("A vertex references outside its recorded attribute buffer")
                vertices.extend(raw_vertices[offset:offset + vertex_stride])
            encoded = {value: index for index, value in enumerate(ids)}
            payloads = {
                "uniforms": uniforms, "driver": mode, "vertices": vertices,
                "triangles": struct.pack(f"<{len(elements)}I", *(encoded[index] for index in elements)),
            }
            for role, contents in payloads.items():
                name = f"{stem}-{role}.bin"
                (output / name).write_bytes(contents)
                row[role] = {"path": name, "bytes": len(contents), "sha256": sha(output / name)}
            row["unique_vertices"] = len(ids)
            row["triangle_count"] = row["index_count"] // 3
    return programs


def collect(case, session, output):
    resource_state = load(case / "terrain-bindings-corrected.json")
    terrain = resource_state["draws"]
    if len(terrain) != 131 or any(row["layers"] not in (1, 2, 3) for row in terrain):
        raise ValueError("This capture does not have the verified terrain shader group")
    debugger = Debugger(case, session)
    draws = read_draws(debugger, terrain)
    locate_offsets(debugger, draws)
    programs = fetch_inputs(debugger, draws, output)
    (output / "geometry.json").write_text(json.dumps({"draws": draws, "programs": programs}, indent=2) + "\n")
    print(json.dumps({"draws": len(draws), "programs": len(programs),
                      "triangles": sum(d["triangle_count"] for d in draws),
                      "triangles_by_mask_texture": Counter(d["mask_texture"] for d in draws)}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("session")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    collect(args.capture.resolve(), args.session, args.output.resolve())
