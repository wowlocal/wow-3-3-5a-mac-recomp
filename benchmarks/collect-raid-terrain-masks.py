"""Read terrain weight textures from a verified native 5K Metal capture."""

import argparse
import json
from pathlib import Path
import re
from runpy import run_path
import subprocess


HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-replay-prefixes.py"))
AUDIT = run_path(str(HERE / "summarize-raid-native-5k-arb-textures.py"))
SOURCE_BINDING = re.compile(r"ff_tex(\d+)\s*\[\[texture\((\d+)\)\]\]")


def inspect(case, session, layer_shaders):
    def gpu(*commands):
        args = ["gpudebug", "--json", "-s", str(session)]
        for command in commands:
            args.extend(("-c", command))
        text = subprocess.check_output(args, text=True, cwd=case)
        return list(PROFILE["json_records"](text))

    status = subprocess.check_output(["gpudebug", "-s", str(session), "-c", "status"], text=True)
    if str((case / "raid-frame.gputrace").resolve()) not in status:
        raise ValueError("The GPU debugger opened a different capture")
    private = case / "mask-preview"
    private.mkdir(exist_ok=True)
    log = (case / "client.log").read_text()
    observations = [tuple(map(int, row)) for row in AUDIT["ALPHA"].findall(log)]
    draws = [(i, flags[0], layer_shaders[flags[0]]) for i, flags in enumerate(observations)
             if flags[0] in layer_shaders and flags[1:] == (0, 518, 1, 0)]

    mappings = {}
    for serial, layers in layer_shaders.items():
        index = next(index for index, program, _ in draws if program == serial)
        path = f"/commands/cb1/re0/draw{index}/fragment/sources"
        entries = next(record["children"] for record in gpu(f"go {path}") if "children" in record)
        if len(entries) != 1:
            raise ValueError("Expected one Metal source for each terrain fragment stage")
        local = f"mask-preview/terrain-{serial}.metal"
        gpu(f"go {path}", f"fetch {entries[0]['name']} --out {local}")
        slots = {int(unit): int(slot) for unit, slot in SOURCE_BINDING.findall((case / local).read_text())}
        if set(slots) != set(range(layers + 2)) or set(slots.values()) != set(slots):
            raise ValueError("The linked Metal sampler slots do not cover the expected terrain units")
        mappings[serial] = slots

    bindings = []
    for offset in range(0, len(draws), 24):
        batch = draws[offset:offset + 24]
        results = [record["children"] for record in gpu(*(f"go /commands/cb1/re0/draw{i}/fragment" for i, _, _ in batch))
                   if "children" in record]
        if len(results) != len(batch):
            raise ValueError("The draw binding count differs from the capture")
        for (index, serial, layers), nodes in zip(batch, results):
            def slots(label, reference):
                return {int(match[1]): re.search(rf"@{reference}(\d+)", node["values"][-1]["value"])[1]
                        for node in nodes if (match := re.fullmatch(rf"{label}\[(\d+)\]", node["name"]))}

            physical_textures, physical_samplers = slots("tex", "tex"), slots("sam", "sam")
            order = [mappings[serial][unit] for unit in range(layers + 2)]
            bindings.append({"draw": index, "program": serial, "layers": layers,
                             "color_textures": [physical_textures[slot] for slot in order[:-1]],
                             "color_samplers": [physical_samplers[slot] for slot in order[:-1]],
                             "mask_texture": physical_textures[order[-1]], "mask_sampler": physical_samplers[order[-1]]})

    formats = {}
    textures = sorted({texture for row in bindings for texture in row["color_textures"] + [row["mask_texture"]]}, key=int)
    for start in range(0, len(textures), 32):
        batch = textures[start:start + 32]
        rows = [row for row in gpu(*(f"info @tex{texture}" for texture in batch)) if "pixelFormat" in row]
        if len(rows) != len(batch):
            raise ValueError("The texture state count differs from the capture")
        formats.update(zip(batch, rows))

    zeros = {}
    for index in sorted({row["mask_texture"] for row in bindings}, key=int):
        name = f"mask-preview/mask-{index}.png"
        gpu(f"fetch @tex{index} --out {name}")
        rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", name, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], cwd=case)
        metadata = formats[index]
        width, height = map(int, metadata["dimensions"].split("x"))
        if (metadata["pixelFormat"] != "RGBA8Unorm" or metadata.get("mipmapLevelCount", "1") != "1"
                or width < 2 or height < 2 or len(rgb) != width * height * 3):
            raise ValueError("Unexpected weight texture layout or sample format")
        zeros[index] = [
            {"zero_texels": sum(value == 0 for value in rgb[channel::3]),
             "zero_bilinear_cells": sum(all(rgb[(width * (y + dy) + x + dx) * 3 + channel] == 0
                                           for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1)))
                                        for y in range(height - 1) for x in range(width - 1)),
             "texels": width * height, "bilinear_cells": (width - 1) * (height - 1)}
            for channel in range(3)
        ]

    for name, contents in (("terrain-bindings-corrected.json", {"draws": bindings, "textures": formats}),
                           ("terrain-sampler-mapping.json", mappings), ("terrain-mask-zeros.json", zeros)):
        (case / name).write_text(json.dumps(contents, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("session", type=int)
    parser.add_argument("layer_shaders", nargs="+", metavar="PROGRAM_SERIAL:EXTRA_LAYER_COUNT")
    args = parser.parse_args()
    inspect(args.capture_root, args.session, dict(tuple(map(int, item.split(":"))) for item in args.layer_shaders))
