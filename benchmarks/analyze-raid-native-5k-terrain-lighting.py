"""Verify native 5K opaque terrain color, geometry and lighting across one live burst."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import subprocess


HERE = Path(__file__).resolve().parent
GEOMETRY = run_path(str(HERE / "collect-raid-native-5k-terrain-geometry.py"))
CAPTURE = run_path(str(HERE / "summarize-metal-frame-capture.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
FRAME = re.compile(r"^WMGL_CAPTURE frame sequence=(\d+) draws=(\d+)$")
BEGIN = re.compile(r"^WMGL_CAPTURE begin stream=(\d+) after_sequence=(\d+) draws=(\d+)$", re.M)
END = re.compile(r"^WMGL_CAPTURE end sequence=(\d+) draws=(\d+)$", re.M)
WIDTH, HEIGHT = 5120, 2880
PREFIX_DRAWS = 131


def read_json(path):
    return json.loads(path.read_text())


def fixture_and_frames(case):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    artifacts = read_json(case / "artifact-sha256.json")
    if any(artifacts[key] != baseline["artifact_sha256"][key] for key in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("The capture used a different original runtime")
    fixture = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=25,
                     submission_logging=True)
    window = fixture["verified_gpu_window"]
    text = (case / "client.log").read_text()
    begin, = list(BEGIN.finditer(text))
    end, = list(END.finditer(text))
    stream, first, previous = map(int, begin.groups())
    if stream != window["stream"] or first < window["last_sequence"] or begin.end() >= end.start():
        raise ValueError("The native capture was taken in the wrong GPU stream or interval")
    completions = CAPTURE["read_completions"](case / "gpu.ns", int(window["pid"]), stream, WIDTH << 32 | HEIGHT)
    grouped = []
    labels, state = [], []
    for line in text[begin.end():end.start()].splitlines():
        if line.startswith("WMGL_CAPTURE_DRAW "):
            labels.append(line.removeprefix("WMGL_CAPTURE_DRAW "))
        elif line.startswith("WMGL_CAPTURE_ALPHA "):
            state.append(tuple(map(int, line.split()[1:])))
        elif match := FRAME.fullmatch(line):
            sequence, draws = map(int, match.groups())
            if (sequence != first + len(grouped) + 1 or len(labels) != draws or len(state) != draws
                    or completions[sequence][1] != draws):
                raise ValueError("The four native outputs did not close at the recorded draws")
            prefix = []
            for serial, test, compare, write, blend in state:
                if serial not in (38, 39, 40) or (test, compare, write, blend) != (0, 518, 1, 0):
                    break
                prefix.append(serial)
            if len(prefix) != PREFIX_DRAWS:
                raise ValueError("The original native opaque terrain group differs")
            grouped.append({"sequence": sequence, "draws": draws, "programs": prefix,
                            "terrain_labels": labels[:PREFIX_DRAWS]})
            labels, state = [], []
    if (len(grouped) != 4 or labels or state or completions[first][1] != previous
            or tuple(map(int, end.groups())) != (grouped[-1]["sequence"], grouped[-1]["draws"])):
        raise ValueError("The source is missing part of the four-output burst")
    return fixture, grouped


def command_groups(debugger, frames):
    def children(path):
        return debugger.run(f"go {path}", "list --all")[-1]["children"]

    stream = []
    for command in children("/commands"):
        root = f"/commands/{command['name']}"
        encoders = []
        for child in children(root):
            name = child["name"]
            if re.fullmatch(r"(re|ce|be)\d+", name):
                path = f"{root}/{name}"
                contents = children(path)
                count = sum(bool(re.fullmatch(r"draw\d+", row["name"])) for row in contents)
                encoders.append((path, count))
        stream.append(encoders)
    at = 0
    for frame in frames:
        count = 0
        renders = []
        counts_by_buffer = []
        while at < len(stream) and count < frame["draws"]:
            counts = []
            for path, num in stream[at]:
                count += num
                if num:
                    renders.append((path, num))
                    counts.append(num)
            if counts:
                counts_by_buffer.append(counts)
            at += 1
        if count != frame["draws"] or not renders or renders[0][1] < PREFIX_DRAWS:
            raise ValueError("The original command buffers did not end at the captured output")
        frame["first_pass"] = renders[0][0]
        frame["prefix"] = f"{frame['first_pass']}/draw{PREFIX_DRAWS - 1}"
        frame["final"] = renders[-1][0]
        frame["draw_counts_by_buffer_and_encoder"] = counts_by_buffer
    if any(num for commands in stream[at:] for _, num in commands):
        raise ValueError("The archive contained unaccounted render commands")


def read_prefix_inputs(debugger, frames, output):
    grouped = []
    for frame in frames:
        path = frame["first_pass"]
        rows = [{"draw": i, "layers": program - 37, "program": program, "mask_texture": 0, "mask_sampler": 0}
                for i, program in enumerate(frame["programs"])]
        draws = GEOMETRY["read_draws"](debugger, rows, surface_path=path)
        grouped.append(draws)
    GEOMETRY["locate_offsets"](debugger, [draw for group in grouped for draw in group])
    for frame, draws in zip(frames, grouped):
        surface = frame["first_pass"]
        folder = output / f"output-{frame['sequence']}"
        programs = GEOMETRY["fetch_inputs"](debugger, draws, folder, surface_path=surface)
        for start in range(0, len(draws), 20):
            batch = draws[start:start + 20]
            bindings = debugger.run(*(f"go {surface}/draw{draw['draw']}/fragment" for draw in batch))
            if len(bindings) != len(batch):
                raise ValueError("The captured fragment bindings are incomplete")
            for draw, bound in zip(batch, bindings):
                slots = {item["name"]: item["values"][-1]["value"] for item in bound["children"]
                         if item.get("values") and item["values"][-1]}
                for binding in ("tex", "sam"):
                    draw[binding] = [slots[f"{binding}[{i}]"] for i in range(draw["layers"] + 2)]
                if "inline" not in str(slots.get("buf[0]", "")):
                    raise ValueError("The ARB constant data was not captured inline")
                file = folder / f"draw-{draw['draw']:03d}-fragment.bin"
                raw = GEOMETRY["resource"](debugger, f"{surface}/draw{draw['draw']}/fragment/buf[0]", file)
                draw["fragment_uniforms"] = {"path": file.name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        (folder / "geometry.json").write_text(json.dumps({"draws": draws, "programs": programs}, indent=2) + "\n")


def capture_images(debugger, frames, output, compare):
    def decode(site, name):
        png = output / f"{name}.png"
        raw = output / f"{name}.rgba"
        result = debugger.run(f"go {site.rsplit('/', 1)[0]}", f"fetch {site} --out {png}")
        data, = [row for row in result if row.get("files")]
        if (data["width"], data["height"]) != (WIDTH, HEIGHT):
            raise ValueError("The original prefix attachment is not 5120 × 2880")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-threads", "1", "-i", str(png), "-f", "rawvideo",
                        "-pix_fmt", "rgba", "-threads", "1", str(raw)], check=True)
        content = raw.read_bytes()
        if len(content) != WIDTH * HEIGHT * 4:
            raise ValueError("The decoded full-size attachment is truncated")
        return raw, hashlib.sha256(content).hexdigest()

    result = {}
    for role, path, attachment in (("opaque_color", "prefix", "color0"), ("opaque_depth", "prefix", "depth"),
                                   ("final_color", "final", "color0")):
        images = [decode(frame[path] + "/" + attachment, f"{role}-{i}") for i, frame in enumerate(frames)]
        if role != "final_color" and decode(frames[0][path] + "/" + attachment, f"{role}-repeat")[1] != images[0][1]:
            raise ValueError("Replaying the original attachment after a rewind changed its bytes")
        comparison = json.loads(subprocess.check_output([str(compare.resolve()), *(str(file) for file, _ in images)],
                                                        text=True))
        result[role] = {**comparison, "decoded_rgba_sha256": [digest for _, digest in images]}
    if len(set(result["final_color"]["decoded_rgba_sha256"])) != 4:
        raise ValueError("The four completed raid images are not distinct")
    return result


def paired_inputs(output, frames):
    phases = []
    for frame in frames:
        prepared = read_json(output / f"output-{frame['sequence']}" / "geometry.json")
        if len(prepared["draws"]) != PREFIX_DRAWS:
            raise ValueError("Incomplete opaque input set")
        phases.append(prepared)
    pairs = []
    for first, second, before, after in zip(frames, frames[1:], phases, phases[1:]):
        a, b = first["sequence"], second["sequence"]
        drawing = Counter()
        values = Counter()
        parts = Counter()
        for x, y in zip(before["draws"], after["draws"]):
            if (x["draw"], x["index_count"], x["unique_vertices"]) != (y["draw"], y["index_count"], y["unique_vertices"]):
                raise ValueError("The original indexed geometry did not have matching vertex records")
            for name in ("vertices", "triangles", "driver", "uniforms", "fragment_uniforms"):
                drawing[name] += x[name]["sha256"] != y[name]["sha256"]
            for name in ("tex", "sam", "cull_mode", "winding", "vertex_program"):
                drawing[name] += x[name] != y[name]
            first_uniform = (output / f"output-{a}" / x["uniforms"]["path"]).read_bytes()
            second_uniform = (output / f"output-{b}" / y["uniforms"]["path"]).read_bytes()
            if len(first_uniform) != len(second_uniform):
                raise ValueError("The ARB constant block size changed")
            for i in range(0, len(first_uniform), 4):
                if first_uniform[i:i + 4] != second_uniform[i:i + 4]:
                    values[f"{i // 16}.{i % 16 // 4}"] += 1
            v0 = (output / f"lighting-{a}" / f"draw-{x['draw']:03d}-clip.bin").read_bytes()
            v1 = (output / f"lighting-{b}" / f"draw-{y['draw']:03d}-clip.bin").read_bytes()
            if len(v0) != len(v1) or len(v0) != x["unique_vertices"] * 112:
                raise ValueError("The original vertex replay extent changed")
            for start in range(0, len(v0), 112):
                for name, low, high in (("clip_position", 0, 16), ("texture_coordinates_and_fog", 32, 80),
                                        ("primary_color", 80, 96), ("secondary_color", 96, 112)):
                    parts[name] += v0[start + low:start + high] != v1[start + low:start + high]
        pairs.append({"sequences": [a, b], "changed_draw_inputs": dict(drawing), "changed_uniform_words": dict(values),
                      "changed_vertex_outputs": dict(parts), "vertex_programs_match": before["programs"] == after["programs"]})
    return pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    extract = modes.add_parser("extract")
    extract.add_argument("case", type=Path)
    extract.add_argument("session")
    extract.add_argument("output", type=Path)
    extract.add_argument("compare", type=Path)
    report = modes.add_parser("report")
    report.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "extract":
        args.output.mkdir(exist_ok=True)
        fixture, frames = fixture_and_frames(args.case)
        debugger = GEOMETRY["Debugger"](args.case.resolve(), args.session, "raid-burst.gputrace")
        command_groups(debugger, frames)
        read_prefix_inputs(debugger, frames, args.output.resolve())
        attachments = capture_images(debugger, frames, args.output.resolve(), args.compare)
        (args.output / "burst.json").write_text(json.dumps({"fixture": fixture, "frames": frames,
                                                             "attachment_comparisons": attachments}, indent=2) + "\n")
    else:
        result = read_json(args.output / "burst.json")
        result["input_comparisons"] = paired_inputs(args.output, result["frames"])
        for frame in result["frames"]:
            frame.pop("programs")
            frame.pop("terrain_labels")
        print(json.dumps(result, indent=2))
