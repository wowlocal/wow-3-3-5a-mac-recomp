"""Recover the effective fixed-function blocks of the captured terrain fragment shaders."""
import hashlib
import json
from pathlib import Path
from runpy import run_path
import tempfile
import argparse


p = argparse.ArgumentParser(description=__doc__)
p.add_argument("capture", type=Path)
p.add_argument("session")
p.add_argument("inputs", type=Path)
p.add_argument("layout", type=Path)
args = p.parse_args()
work = args.inputs.resolve()
decoder = run_path(str(Path(__file__).with_name("collect-raid-native-5k-terrain-geometry.py")))
native = decoder["Debugger"](args.capture.resolve(), args.session, "raid-burst.gputrace")
layout = json.loads(args.layout.read_text())
frames = json.loads((work / "burst.json").read_text())["frames"]
by_api = {}
for frame in frames:
    folder = work / f"output-{frame['sequence']}"
    geometry = json.loads((folder/"geometry.json").read_text())["draws"]
    for draw in geometry:
        by_api[draw["api_index"]] = (frame, draw, folder)
if len(by_api) != 524:
    raise ValueError("The opaque stream must have four distinct audited command lists")
bound = None
states = {}
for start in range(0, max(by_api) + 1, 48):
    indices = range(start, min(start + 48, max(by_api) + 1))
    calls = native.run(*(f"info /api_calls/api{i}" for i in indices))
    if len(calls) != len(indices):
        raise ValueError("The native API journal has a missing entry")
    for i, entry in zip(indices, calls):
        method = entry.get("text","")
        if "setFragmentBuffer:offset:atIndex:" in method and entry.get("index")=="2":
            bound = entry["buffer"].split()[0], int(entry["offset"])
        elif "setFragmentBufferOffset:atIndex:" in method and entry.get("index")=="2":
            if not bound:
                raise ValueError("A recorded fragment buffer offset had no matching resource")
            bound = bound[0], int(entry["offset"])
        if i in by_api:
            if not bound:
                raise ValueError("The original terrain lacked its default fixed-function block")
            frame, draw, folder = by_api[i]
            site = f"{frame['first_pass']}/draw{draw['draw']}/fragment"
            states.setdefault(bound,[]).append((frame["sequence"],draw["draw"],folder,site))
result = {}
with tempfile.TemporaryDirectory(prefix="prefix-fixed.") as temporary:
    for (name,offset), draws in states.items():
        previous = None
        # Verify the first and last reader of a repeated bound range.
        for _, _, _, site in (draws[:1]+draws[-1:] if len(draws)>1 else draws):
            nodes, = native.run(f"go {site}")
            binding = next(row["values"][-1]["value"].split()[0] for row in nodes["children"] if row["name"]=="buf[2]")
            if binding != name:
                raise ValueError("Fragment state did not match the actual per-draw binding")
            raw = decoder["resource"](native, site+"/buf[2]", Path(temporary) / "fixed-buffer")
            size = layout["block_bytes"]
            content = raw[offset:offset+size]
            if len(content)!=size or previous is not None and content!=previous:
                raise ValueError("A recorded fixed-function allocation changed within the opaque range")
            previous = content
        for sequence, ordinal, folder, _ in draws:
            out = folder/f"draw-{ordinal:03d}-fixed.bin"
            out.write_bytes(previous)
            result.setdefault(sequence,[]).append({
                "draw": ordinal, "sha256": hashlib.sha256(previous).hexdigest(),
                "fog_sha256": hashlib.sha256(previous[layout["fog_offset"]:layout["fog_offset"]+layout["fog_bytes"]]).hexdigest(),
                "alpha": previous[layout["alpha_offset"]:layout["alpha_offset"]+16].hex(),
            })
for rows in result.values():
    rows.sort(key=lambda row:row["draw"])
print(json.dumps({"layout": layout, "captured_distinct_bind_ranges": len(states), "draws": result}, indent=2))
