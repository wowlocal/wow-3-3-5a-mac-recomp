"""Verify the native 5K ARB texture audit and report alpha dependencies."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import mean, median
import subprocess

from metal_submission_log import read_submissions


HERE = Path(__file__).resolve().parent
CAPTURE = run_path(str(HERE / "summarize-metal-frame-capture.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify"]
ALPHA = re.compile(r"^WMGL_CAPTURE_ALPHA (\d+) ([01]) (\d+) ([01]) ([01])$", re.M)
SOURCE = re.compile(r"^WMGL_CAPTURE_ALPHA_SOURCE (\d+) ([0-9a-f]+)$", re.M)
FIELDS = (
    "instructions", "parsed_texture_reads", "texture_reads_for_output", "texture_reads_for_alpha",
    "only_rgb_texture_reads", "only_rgb_reads_after_alpha_write", "last_alpha_write_index",
    "writes_alpha", "kill", "writes_depth", "color_mask", "address_registers",
)


def analyze_programs(log, executable):
    shaders = {}
    subprocess.run([str(executable), "--self-check"], check=True)
    for serial, raw in SOURCE.findall(log):
        text = bytes.fromhex(raw)
        result = subprocess.check_output([str(executable), "-"], input=text)
        values = list(map(int, result.split()))
        if len(values) != len(FIELDS) or int(serial) in shaders:
            raise ValueError("Unexpected result from the native ARB parser")
        shaders[int(serial)] = {**dict(zip(FIELDS, values)), "source_sha256": hashlib.sha256(text).hexdigest()}
    return shaders


def verify_terrain(case, main, shaders):
    mapping = json.loads((case / "terrain-sampler-mapping.json").read_text())
    resource = json.loads((case / "terrain-bindings-corrected.json").read_text())
    zeros = json.loads((case / "terrain-mask-zeros.json").read_text())
    seen, channels = set(), []
    layer_counts, colors, dimensions, mask_samplers, color_samplers = Counter(), Counter(), Counter(), Counter(), Counter()
    for draw in resource["draws"]:
        index, program, layers = (draw[key] for key in ("draw", "program", "layers"))
        if index in seen or index not in main or main[index] != (program, 0, 518, 1, 0):
            raise ValueError("Terrain draw flags differ from the metadata")
        seen.add(index)
        shader = shaders[program]
        if shader["texture_reads_for_output"] != layers + 2 or shader["texture_reads_for_alpha"]:
            raise ValueError("The terrain program does not match its layer assignment")
        slots = mapping[str(program)]
        if sorted(slots.values()) != list(range(layers + 2)):
            raise ValueError("The linked Metal sampler mapping is incomplete")
        mask = resource["textures"][draw["mask_texture"]]
        if mask["pixelFormat"] != "RGBA8Unorm" or mask.get("mipmapLevelCount", "1") != "1":
            raise ValueError("The weight mask is not a single-level normalized texture")
        width, height = map(int, mask["dimensions"].split("x"))
        for channel in zeros[draw["mask_texture"]][:layers]:
            if (channel["texels"] != width * height or channel["bilinear_cells"] != (width - 1) * (height - 1)
                    or not 0 <= channel["zero_texels"] <= channel["texels"]
                    or not 0 <= channel["zero_bilinear_cells"] <= channel["bilinear_cells"]):
                raise ValueError("A mask channel count contradicts its dimensions")
            channels.append(channel)
        dimensions[mask["dimensions"]] += 1
        layer_counts[layers] += 1
        colors.update(resource["textures"][unit]["pixelFormat"] for unit in draw["color_textures"])
        mask_samplers[draw["mask_sampler"]] += 1
        color_samplers.update(draw["color_samplers"])
    if seen != {index for index, flags in main.items() if str(flags[0]) in mapping} or not channels:
        raise ValueError("The terrain binding audit missed captured draws")
    zero_cells = [row["zero_bilinear_cells"] / row["bilinear_cells"] for row in channels]
    return {
        "draws": len(seen), "draws_by_extra_layer_count": layer_counts,
        "unique_masks": len(zeros), "mask_dimensions": dimensions, "color_texture_formats": colors,
        "mask_sampler_ids": mask_samplers, "color_sampler_ids": color_samplers, "slot_mappings": mapping,
        "mask_channel_uses": len(channels),
        "completely_zero_channels": sum(row["zero_texels"] == row["texels"] for row in channels),
        "mean_zero_bilinear_cell_fraction": mean(zero_cells),
        "median_zero_bilinear_cell_fraction": median(zero_cells),
    }


def summarize(case, executable):
    fixture = VERIFY(case, case / "graphics-settings.lua", measurement_seconds=25)
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    if not fixture["graphics"]["captured"] or fixture["graphics"]["issues"] or fixture["graphics"]["actual"] != baseline["graphics"]["actual"]:
        raise ValueError("The captured full raid differs from the native 5K baseline")
    recorded = CAPTURE["capture_report"](case, None)
    stream, seq, _, labels = CAPTURE["read_capture_log"](case / "client.log")
    client = (case / "client.log").read_text()
    presence = client.split("WMGL_CAPTURE begin", 1)[1].split("WMGL_CAPTURE end", 1)[0]
    observations = [tuple(map(int, fields)) for fields in ALPHA.findall(presence)]
    if len(observations) != len(labels) or seq <= fixture["verified_gpu_window"]["last_sequence"]:
        raise ValueError("Shader diagnostics must cover the captured frame after verification")
    shaders = analyze_programs(presence, executable)
    for text, (serial, *_rest) in zip(labels, observations):
        label = re.search(r"fragment=\d+@(\d+)$", text)
        if serial != (int(label[1]) if label else 0) or serial and serial not in shaders:
            raise ValueError("An audited shader differs from its capture signpost")
    pid = fixture["verified_gpu_window"]["pid"]
    completions = CAPTURE["read_completions"](case / "gpu.ns", pid, stream, (5120 << 32) | 2880)
    i, j = (completions[k][0] for k in (seq - 1, seq))
    all_renders = [row for kind, row in read_submissions(case / "submissions.ns", pid)
                   if kind == "render" and row.stream == stream]
    a, b = (next(row.serial for row in all_renders if row.end == time) for time in (i, j))
    counts = [row.draws for row in all_renders if a < row.serial <= b and row.draws]
    if not counts or sum(counts) != len(observations):
        raise ValueError("The captured render buffers do not cover the audited draws")
    start = sum(counts[:counts.index(max(counts))])
    main = {index: observations[index] for index in range(start, start + max(counts))}
    candidates = Counter()
    alpha_tested = 0
    modes = Counter()
    for serial, alpha, compare, depth, blend in main.values():
        if not serial:
            continue
        modes[(serial, alpha, compare, depth, blend)] += 1
        if not alpha or compare in (512, 519):
            continue
        alpha_tested += 1
        s = shaders[serial]
        if s["writes_alpha"] and not (s["kill"] or s["writes_depth"] or s["address_registers"]) and s["color_mask"] == 1 and s["only_rgb_texture_reads"]:
            candidates[serial] += 1
    tests = re.search(r"^(\d+) tests, 0 failed checks$", (case.parent / "arb-alpha-audit-5k/gpu-tests.log").read_text(), re.M)
    if not tests:
        raise ValueError("The audit renderer did not pass its test suite")
    return {
        "capture": recorded, "verified_fixture": fixture, "gpu_tests_passed": int(tests[1]),
        "render_draw_counts": counts,
        "main_encoder": {"first_draw": start, "draws": len(main), "alpha_tested_arb_draws": alpha_tested,
                         "alpha_draws_with_rgb_only_samples": sum(candidates.values()),
                         "alpha_candidates_by_program": candidates},
        "programs": shaders,
        "main_encoder_program_states": [{"program": serial, "alpha_test": alpha, "alpha_compare": compare,
                                         "depth_write": depth, "blend": blend, "draws": count}
                                        for (serial, alpha, compare, depth, blend), count in sorted(modes.items())],
        "terrain_resources": verify_terrain(case, main, shaders),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("native_arb_analyzer", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.native_arb_analyzer), indent=2))
