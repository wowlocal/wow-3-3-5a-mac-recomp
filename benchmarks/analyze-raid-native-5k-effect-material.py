"""Prepare and verify the original late-effect samplers and native 5K replays."""

import argparse
from collections import Counter
import hashlib
import json
from math import ceil, isfinite
from pathlib import Path
import re
from runpy import run_path
from statistics import median
import struct
import subprocess

from effect_material_support import summarize as alpha_support


HERE = Path(__file__).resolve().parent
GEOMETRY = run_path(str(HERE / "collect-raid-native-5k-terrain-geometry.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]


def read_json(path):
    return json.loads(path.read_text())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def verify_material_case(case):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    artifacts = read_json(case / "artifact-sha256.json")
    runtime = ("runtime_unsigned_sha256", "runtime_signed_sha256")
    if (any(artifacts[key] != baseline["artifact_sha256"][key] for key in runtime)
            or (case / "effect-material-mode.txt").read_text().split() != ["0", "1"]):
        raise ValueError("The compressed texture capture used an unexpected runtime or policy")
    return VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=45,
                  submission_logging=True)


def bound_materials(case, session, draws):
    debugger = GEOMETRY["Debugger"](case, session)
    sampler, = debugger.run("info @sam0")
    expected = {"minFilter": "Linear", "magFilter": "Linear", "mipFilter": "Linear", "maxAnisotropy": "16",
                "sAddressMode": "ClampToEdge", "tAddressMode": "ClampToEdge", "lodMaxClamp": "1000"}
    if any(sampler.get(key) != value for key, value in expected.items()):
        raise ValueError("Unexpected sampling quality for the original material")
    records = {}
    for start in range(0, len(draws), 12):
        batch = draws[start:start + 12]
        sites = [f"{GEOMETRY['ROOT']}/draw{draw['draw']}" for draw in batch]
        results = debugger.run(*(cmd for site in sites for cmd in (f"go {site}/fragment", f"info {site}/pipeline")))
        if len(results) != 2 * len(batch):
            raise ValueError("A captured blend or texture binding is missing")
        for draw, stage, pipeline in zip(batch, results[::2], results[1::2]):
            bindings = {node["name"]: node["values"][-1]["value"]
                        for node in stage["children"] if node.get("values") and node["values"][-1]}
            color = dict(re.findall(r"^\s+(\w+):[ \t]*(\w*)$", pipeline["colorAttachments"], re.M))
            if (bindings.get("tex[0]") != "@tex648" or bindings.get("sam[0]") != "@sam3"
                    or bindings.get("sam[1]") != "@sam0" or not re.fullmatch(r"@tex\d+", bindings.get("tex[1]", ""))
                    or color.get("blendEnabled") != "yes" or color.get("format") != "RGBA8Unorm"
                    or color.get("srcRGB") != "SourceAlpha" or color.get("srcAlpha") != "SourceAlpha"
                    or color.get("opRGB") != color.get("opAlpha") or color.get("opRGB") != "Add"
                    or color.get("dstRGB") != color.get("dstAlpha")
                    or color.get("dstRGB") not in ("One", "OneMinusSourceAlpha")):
                raise ValueError("The late effect no longer has the recorded texture routing and blend")
            records[draw["draw"]] = (bindings["tex[1]"][4:], color["dstRGB"] == "One")
    return debugger, records


def live_textures(case, native, output):
    materials = []
    for line in (case / "effect-material.tsv").read_text().splitlines():
        key, program, slot, name, generation, fmt, w, h, count, payload = line.split()
        if (key, program, slot) != ("M", "20", "1") or fmt not in ("BC1", "BC3"):
            raise ValueError("Unexpected source for the compressed texture capture")
        w, h, count = map(int, (w, h, count))
        stem = f"live-{int(name)}-{int(generation)}"
        source, rgba, support = (output / f"{stem}.{suffix}" for suffix in ("bc", "rgba", "support"))
        compressed = bytes.fromhex(payload)
        source.write_bytes(compressed)
        subprocess.run([str(native), "decode", fmt, str(w), str(h), str(count), str(source), str(rgba), str(support)],
                       check=True)
        pixels = rgba.read_bytes()
        exact_support = support.read_bytes()
        offset = 0
        levels = []
        for level in range(count):
            width, height = max(1, w >> level), max(1, h >> level)
            texels = width * height
            active = exact_support[offset:offset + texels]
            if len(active) != texels or set(active) - {0, 1}:
                raise ValueError("Incomplete native alpha support")
            levels.append({"dimensions": [width, height], "texels": texels, "alpha_zero": active.count(0)})
            offset += texels
        if offset != len(exact_support) or 4 * offset != len(pixels):
            raise ValueError("Unexpected native texture readback extent")
        base = bytes(value for i, value in enumerate(pixels[:4 * w * h]) if i % 4 != 3)
        materials.append({"fmt": fmt, "width": w, "height": h, "levels": levels, "source": source.name,
                          "support": support.name, "compressed_sha256": sha(compressed), "base_rgb": base})
    return materials


def alpha_plane(compressed, fmt):
    if fmt == "BC3":
        return b"".join(compressed[i:i + 8] for i in range(0, len(compressed), 16))
    blocks = bytearray()
    for i in range(0, len(compressed), 8):
        a = int.from_bytes(compressed[i:i + 2], "little")
        b = int.from_bytes(compressed[i + 2:i + 4], "little")
        selectors = int.from_bytes(compressed[i + 4:i + 8], "little")
        bits = sum((a <= b and (selectors >> (2 * n)) & 3 == 3) << (3 * n) for n in range(16))
        blocks.extend(b"\xff\x00" + bits.to_bytes(6, "little"))
    return bytes(blocks)


def prepare(args):
    verify_material_case(args.material_case)
    output = args.output.resolve()
    output.mkdir(exist_ok=True)
    geometry = read_json(args.geometry / "geometry.json")["draws"]
    if len(geometry) != 131 or any((draw["mask_texture"], draw["mask_sampler"]) != (648, 3) for draw in geometry):
        raise ValueError("Unexpected number of native late shader draws")
    debugger, records = bound_materials(args.archive.resolve(), args.session, geometry)
    materials = {}
    candidates = live_textures(args.material_case, args.native.resolve(), output)
    for tex in sorted({key for key, _ in records.values()}, key=int):
        metadata, = debugger.run(f"info @tex{tex}")
        png = output / f"archive-{tex}.png"
        GEOMETRY["resource"](debugger, f"@tex{tex}", png)
        rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-threads", "1", "-i", str(png),
                                       "-f", "rawvideo", "-pix_fmt", "rgb24", "-threads", "1", "-"])
        match, = [item for item in candidates if item["base_rgb"] == rgb and
                  item["fmt"] + "_RGBA" == metadata["pixelFormat"] and
                  f'{item["width"]}x{item["height"]}' == metadata["dimensions"] and
                  len(item["levels"]) == int(metadata["mipmapLevelCount"])]
        material = {key: value for key, value in match.items() if key != "base_rgb"}
        proxy = output / (Path(match["source"]).stem + ".bc4")
        proxy.write_bytes(alpha_plane((output / match["source"]).read_bytes(), match["fmt"]))
        materials[tex] = {**material, "proxy": proxy.name, "archive_base_rgb_sha256": sha(rgb)}
    if len(materials) != 5:
        raise ValueError("The original draw group did not bind the five verified materials")
    lookup, = [bytes.fromhex(row.split()[-1]) for row in (args.lookup_case / "late-blend-alpha.tsv").read_text().splitlines()
               if row.split()[:3] == ["T", "20", "0"]]
    previous = read_json(HERE / "results/raid-native-5k-effect-lookup.json")
    if len(lookup) != 2048 or sha(lookup) != previous["lookup"]["rgba_sha256"]:
        raise ValueError("The native common alpha lookup differs")
    lookup_file = output / "lookup.rgba"
    lookup_file.write_bytes(lookup)
    rows = []
    for draw in geometry:
        vertex = args.projected / f"draw-{draw['draw']:03d}-clip.bin"
        index = args.geometry / draw["triangles"]["path"]
        material, additive = records[draw["draw"]]
        rows.append({"draw": draw["draw"], "vertex": str(vertex.resolve()), "indices": str(index.resolve()),
                     "count": draw["index_count"], "winding": draw["winding"], "cull": draw["cull_mode"],
                     "material": material, "additive": additive})
    (output / "manifest.json").write_text(json.dumps({"draws": rows, "materials": materials, "lookup": str(lookup_file)},
                                                     indent=2) + "\n")


def paired_stages(batches, column):
    timings = [[], []]
    deltas = []
    controls = []
    if len(batches) != 48:
        raise ValueError("The native stage comparison did not finish all 48 packets")
    for i, batch in enumerate(batches):
        order = [0, 1, 1, 0] if i % 2 == 0 else [1, 0, 0, 1]
        if [row[0] for row in batch] != order or any(not isfinite(v) or v <= 0 for row in batch for v in row[1:]):
            raise ValueError("Invalid paired native stage record")
        reference, candidate = ([row[column] for row in batch if row[0] == mode] for mode in (0, 1))
        timings[0].extend(reference)
        timings[1].extend(candidate)
        deltas.append(median(candidate) - median(reference))
        controls.append(abs(reference[1] - reference[0]))
    p99 = lambda values: sorted(values)[ceil(len(values) * .99) - 1]
    return {"packets": len(batches), "samples_per_mode": len(timings[0]), "median_ms": list(map(median, timings)),
            "p99_ms": list(map(p99, timings)), "median_paired_delta_ms": median(deltas),
            "median_within_packet_control_spread_ms": median(controls), "slower_packets": sum(d > 0 for d in deltas)}


def report(args):
    run = verify_material_case(args.material_case)
    manifest = read_json(args.package / "manifest.json")
    replay = read_json(args.replay)
    batches = replay.pop("stage_batches")
    if (replay["viewport"] != [5120, 2880] or replay["msaa"] != 4 or replay["draws"] != 131 or replay["repeat_checks"] != 3
            or not replay["qualified_quad_samples"] or replay["different_resolved_pixels"] or replay["proxy_false_zero"]
            or not replay["negative_control_changed_pixels"]
            or read_json(args.isolation) != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("The native sample and pixel comparison did not pass")
    return {"diagnostic": {"viewport": run["viewport"], "msaa": run["multisample_count"], "artifact_sha256": run["artifact_sha256"],
                           "cast_rows": run["verified_cast_rows"],
                           "unique_gpu_completed": run["verified_gpu_window"]["verified_completed_renders"]},
            "archive_materials": {key: {k: v for k, v in value.items() if k not in ("source", "support", "proxy")}
                                  for key, value in manifest["materials"].items()},
            "replay_before_depth": replay, "geometry_before_depth": alpha_support(manifest, args.package),
            "paired_stage_timing": {"vertex": paired_stages(batches, 1), "fragment": paired_stages(batches, 2)}}


def scissor_draw_inputs(manifest):
    original = hashlib.sha256()
    filter_keys = Counter()
    for row in manifest["draws"]:
        vertices = Path(row["vertex"]).read_bytes()
        indices = Path(row["indices"]).read_bytes()
        locations = [index for index, in struct.iter_unpack("<I", indices)]
        if len(locations) != row["count"] or not locations or (max(locations) + 1) * 64 > len(vertices):
            raise ValueError("The archived index data do not select the recorded projection")
        # The native replay vertex shader passes clip, lookup.xy and material.xy to rasterization.
        positions = b"".join(vertices[64 * index:64 * index + 24] + vertices[64 * index + 32:64 * index + 40]
                             for index in locations)
        filter_keys[sha(positions), row["material"], row["cull"], row["winding"]] += 1
        original.update(json.dumps({key: row[key] for key in ("draw", "material", "cull", "winding", "additive")},
                                   sort_keys=True).encode() + bytes.fromhex(sha(vertices)) + bytes.fromhex(sha(indices)))
    return {"geometry_and_states_sha256": original.hexdigest(),
            "draws": len(manifest["draws"]), "distinct_projected_filter_inputs": len(filter_keys),
            "draws_with_duplicate_projected_filter_inputs": sum(count - 1 for count in filter_keys.values())}


def scissor_report(args):
    run = verify_material_case(args.material_case)
    manifest = read_json(args.package / "manifest.json")
    reference = read_json(HERE / "results/raid-native-5k-effect-material.json")
    lookup = read_json(HERE / "results/raid-native-5k-effect-lookup.json")
    original = reference["replay_before_depth"]
    material_digests = {key: sha((args.package / row["source"]).read_bytes())
                        for key, row in manifest["materials"].items()}
    if (material_digests != {key: row["compressed_sha256"] for key, row in reference["archive_materials"].items()}
            or sha(Path(manifest["lookup"]).read_bytes()) != lookup["lookup"]["rgba_sha256"]
            or run["artifact_sha256"] != reference["diagnostic"]["artifact_sha256"]
            or run["verified_gpu_window"]["verified_completed_renders"] != reference["diagnostic"]["unique_gpu_completed"]):
        raise ValueError("The scissor replay did not use the original native inputs")
    inputs = scissor_draw_inputs(manifest)
    before = original["coverage_samples"]
    survivors = before - original["composite_below_alpha_test_samples"]

    replays = []
    exact_support = None
    for case, use_scissor in ((args.first_replay, True), (args.second_replay, True), (args.proxy_regression, False)):
        raw = (case / "probe.json").read_bytes()
        replay = json.loads(raw)
        if (read_json(case / "isolation.json") != {"legacy_frames_during_replay": 0, "legacy_resumed": True}
                or any(replay.get(key) != value for key, value in original.items())
                or inputs["draws"] != replay["draws"]):
            raise ValueError(f"The native fixture or original coverage changed in {case.name}")
        record = {"raw_replay_sha256": sha(raw), "vertex": paired_stages(replay["stage_batches"], 1),
                  "fragment": paired_stages(replay["stage_batches"], 2)}
        if not use_scissor:
            if "scissor_oracle" in replay:
                raise ValueError("The existing proxy comparator used the scissor")
            proxy_regression = record
            continue
        support = replay["scissor_oracle"]
        cost = support.pop("support_gpu_span_ms")
        after = support["remaining_coverage_samples"]
        if (not 0 < survivors <= after <= before or survivors != after - support["remaining_rejected_samples"]
                or support["different_msaa_samples"] or not support["negative_control_changed_samples"]
                or support["compared_clear_colors"] != 2 or not cost > 0
                or not 0 <= support["draws_without_coverage"] <= support["empty_draws"] <= replay["draws"]
                or not 0 < support["row_bbox_area_across_draws"] <= support["bbox_area_across_draws"]
                or (exact_support is not None and support != exact_support)):
            raise ValueError(f"The coverage or exact 4× sample comparison failed in {case.name}")
        exact_support = support
        replays.append({**record, "separate_support_pass_gpu_span_ms": cost})
    if replays[0]["raw_replay_sha256"] == replays[1]["raw_replay_sha256"]:
        raise ValueError("Expected two independent scissor replays")
    return {
        "source_archive_gpu_output": lookup["source_archive_gpu_output"],
        "verified_material_fixture": reference["diagnostic"], "replayed_inputs": inputs,
        "composed_samples_compared_per_repeat": 5120 * 2880 * 4 * exact_support["compared_clear_colors"],
        "reference_coverage_samples": before, "candidate_coverage": exact_support,
        "samples_passing_alpha_comparison_in_each_arm": survivors,
        "fraction_of_predepth_coverage_removed": 1 - exact_support["remaining_coverage_samples"] / before,
        "independent_paired_stage_timing": replays, "existing_proxy_regression": proxy_regression,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("session")
    for arg in ("archive", "geometry", "projected", "material_case", "lookup_case", "native", "output"):
        setup.add_argument(arg, type=Path)
    finish = commands.add_parser("report")
    for arg in ("material_case", "package", "replay", "isolation"):
        finish.add_argument(arg, type=Path)
    scissor = commands.add_parser("scissor")
    for arg in ("material_case", "package", "first_replay", "second_replay", "proxy_regression"):
        scissor.add_argument(arg, type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args)
    elif args.command == "report":
        print(json.dumps(report(args), indent=2))
    else:
        print(json.dumps(scissor_report(args), indent=2))
