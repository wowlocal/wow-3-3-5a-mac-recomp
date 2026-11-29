"""Verify two original terrain material snapshots and prepare private replay inputs."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from runpy import run_path


HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]


def json_data(path):
    return json.loads(path.read_text())


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def read_audit(path):
    draws = defaultdict(list)
    assets = defaultdict(lambda: defaultdict(list))
    finished = []
    for line in path.read_text().splitlines():
        record, group, *fields = line.split()
        group = int(group)
        if record == "D":
            ordinal, program = map(int, fields[:2])
            bindings = sorted(tuple(map(int, binding.split(":"))) for binding in fields[2:])
            if (not 38 <= program <= 40 or ordinal != len(draws[group]) + 1
                    or [slot for slot, _ in bindings] != list(range(program - 35))):
                raise ValueError("The native terrain binding history differs")
            draws[group].append({"program": program, "materials": [index for _, index in bindings]})
        elif record == "M":
            asset, level, fmt, w, h, raw = fields
            asset, level, w, h = map(int, (asset, level, w, h))
            payload = bytes.fromhex(raw)
            if (fmt not in ("RGBA8", "BC2") or not 0 < w <= 256 or not 0 < h <= 256
                    or level != len(assets[group][asset])):
                raise ValueError("Unexpected native mip metadata")
            size = w * h * 4 if fmt == "RGBA8" else ((w + 3) // 4) * ((h + 3) // 4) * 16
            if len(payload) != size:
                raise ValueError("Incomplete native material payload")
            assets[group][asset].append(((fmt, w, h), payload))
        elif record == "G":
            finished.append([group, *map(int, fields)])
        else:
            raise ValueError("Unknown original input record")
    if (finished != [[0, 131, 140, 212], [1, 131, 140, 212]]
            or set(draws) != {0, 1} or set(assets) != {0, 1} or draws[0] != draws[1] or assets[0] != assets[1]
            or len(draws[0]) != 131 or set(assets[0]) != set(range(140)) or sum(map(len, assets[0].values())) != 212):
        raise ValueError("The original material bindings or underlying bytes changed between terrain groups")
    return draws[0], assets[0]


def summarize(case, burst_inputs, package, fixed_proof):
    baseline = json_data(HERE / "results/raid-native-5k-max-baseline.json")
    artifacts = json_data(case / "artifact-sha256.json")
    if (case / "terrain-cache-input-mode.txt").read_text().split() != ["0", "1"] or any(
            artifacts[k] != baseline["artifact_sha256"][k] for k in ("runtime_unsigned_sha256", "runtime_signed_sha256")):
        raise ValueError("The original renderer path or signed runtime differs")
    fixture = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=25,
                     submission_logging=True)
    archived = json_data(burst_inputs / "burst.json")["frames"]
    draws, materials = read_audit(case / "terrain-cache-input.tsv")
    programs = [draw["program"] for draw in draws]
    if len(archived) != 4 or any(frame["programs"] != programs for frame in archived):
        raise ValueError("The native material capture did not follow the archived draw sequence")
    used = Counter()
    for draw in draws:
        formats = [materials[index][0][0][0] for index in draw["materials"]]
        if formats.count("RGBA8") != 1 or formats.count("BC2") + 1 != len(formats):
            raise ValueError("Each original draw needs its weight texture and original compressed layers")
        used.update(draw["materials"])
    if set(used) != set(materials):
        raise ValueError("A readback asset is missing its original sampler binding")
    report = {"viewport": fixture["viewport"], "multisample_count": fixture["multisample_count"],
              "artifact_sha256": artifacts, "cast_rows": fixture["verified_cast_rows"],
              "verified_game_gpu_completions": fixture["verified_gpu_window"]["verified_completed_renders"],
              "native_terrain_groups": 2, "draws_per_group": len(draws), "materials_by_format": {},
              "matched_mip_levels": sum(map(len, materials.values())), "matched_material_bytes": 0}
    if package:
        package.mkdir(exist_ok=True)
    saved = {}
    for index, levels in sorted(materials.items()):
        (fmt, width, height), _ = levels[0]
        if len(levels) != (1 if fmt == "RGBA8" else 9) or any(
                meta != (fmt, max(1, width >> mip), max(1, height >> mip)) for mip, (meta, _) in enumerate(levels)):
            raise ValueError("A material mip chain differs from the native terrain sampler")
        combined = b"".join(payload for _, payload in levels)
        name = f"material-{index:03d}.bin"
        if package:
            (package / name).write_bytes(combined)
        saved[index] = {"format": fmt, "width": width, "height": height, "levels": len(levels),
                        "sha256": sha(combined), "file": name}
        counts = report["materials_by_format"]
        counts[fmt] = counts.get(fmt, 0) + 1
        report["matched_material_bytes"] += len(combined)
    if report["materials_by_format"] != {"BC2": 9, "RGBA8": 131}:
        raise ValueError("The original set of terrain base materials or weights differs")
    report["material_payloads_sha256"] = sha("".join(item["sha256"] for item in saved.values()).encode("ascii"))
    if fixed_proof:
        fixed = json_data(fixed_proof)
        frames = [fixed["draws"][str(frame["sequence"])] for frame in archived]
        if any([row["draw"] for row in frame] != list(range(131)) for frame in frames):
            raise ValueError("The fixed-function block comparison is missing a captured draw")
        changes = {
            field: [sum(a[field] != b[field] for a, b in zip(first, second))
                    for first, second in zip(frames, frames[1:])]
            for field in ("sha256", "fog_sha256", "alpha")
        }
        report["archived_fixed_function"] = {
            "layout": fixed["layout"], "captured_bind_ranges": fixed["captured_distinct_bind_ranges"],
            "opaque_draws_compared_per_pair": 131, "changes": changes,
        }
    if package:
        (package / "materials.json").write_text(json.dumps({"materials": saved, "draws": draws}, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("burst_inputs", type=Path)
    parser.add_argument("--private-package", type=Path)
    parser.add_argument("--fixed-proof", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture, args.burst_inputs, args.private_package, args.fixed_proof), indent=2))
