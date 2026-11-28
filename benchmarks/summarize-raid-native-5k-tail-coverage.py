"""Validate the native 5K texture readbacks and summarize their conservative alpha support."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path

HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
FORMATS = {70: "RGBA8Unorm", 130: "BC1_RGBA", 134: "BC3_RGBA"}


def read_json(path):
    return json.loads(path.read_text())


def texture_reads(log):
    rows = defaultdict(list)
    if "WMGL_ALPHA_SUPPORT_ERROR" in log:
        raise ValueError("A texture blit failed")
    for text in re.findall(r"^WMGL_ALPHA_SUPPORT (.+)$", log, re.M):
        fields = text.split()
        index, name, program, slot, fmt, level, w, h, support, x0, y0, x1, y1 = map(int, fields[:-1])
        if (fmt not in FORMATS or program not in (14, 20) or slot not in range(1 if program == 14 else 2)
                or not re.fullmatch(r"[0-9a-f]{16}", fields[-1]) or not 0 <= support <= w * h):
            raise ValueError("Unexpected alpha-read metadata")
        if support and not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h and (x1 - x0) * (y1 - y0) >= support):
            raise ValueError("Invalid alpha-support bounds")
        if not support and (x0, y0, x1, y1) != (w, h, 0, 0):
            raise ValueError("Unexpected bounds for an empty level")
        rows[index].append({
            "name": name, "program": program, "slot": slot, "format": FORMATS[fmt], "level": level,
            "width": w, "height": h, "may_contribute": support, "box": (x0, y0, x1, y1), "fnv64": fields[-1],
        })
    if not rows or set(rows) != set(range(len(rows))):
        raise ValueError("Incomplete records of read-back textures")
    groups = [sorted(group, key=lambda row: row["level"]) for group in rows.values()]
    for group in groups:
        base = group[0]
        for i, row in enumerate(group):
            expected_level = (i, max(1, base["width"] >> i), max(1, base["height"] >> i))
            if (row["level"], row["width"], row["height"]) != expected_level or any(
                    row[key] != base[key] for key in ("name", "program", "slot", "format")):
                raise ValueError("A readback has an incomplete mip chain or changes identity")
    return groups


def support_box(group):
    """Union of center-to-center bilinear support over the available LODs."""
    nonzero = [r for r in group if r["may_contribute"]]
    if not nonzero:
        return None
    size = ("width", "height")
    minimum = [min((r["box"][a] - 0.5) / r[size[a]] for r in nonzero) for a in (0, 1)]
    maximum = [max((r["box"][a + 2] + 0.5) / r[size[a]] for r in nonzero) for a in (0, 1)]
    return (*minimum, *maximum)


def compare(root):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    scratch = root / "tail-coverage-5k"
    artifacts = read_json(scratch / "artifact-sha256.json")
    renderer = scratch / "build/libwinemetalgl.dylib"
    if (hashlib.sha256(renderer.read_bytes()).hexdigest() != artifacts["renderer_sha256"]
            or any(artifacts[key] != baseline["artifact_sha256"][key]
                   for key in ("runtime_unsigned_sha256", "runtime_signed_sha256"))):
        raise ValueError("The diagnostics used an unexpected renderer or signed runtime")
    suite = re.search(r"^(\d+) tests, 0 failed checks$", (scratch / "gpu-tests.log").read_text(), re.M)
    if not suite:
        raise ValueError("The renderer did not pass its suite")

    runs, signatures = [], []
    compressed = None
    shared = None
    for index in (1, 2):
        case = root / f"native-5k-tail-coverage-5k-{index}"
        verified = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=25)
        if (case / "tail-coverage-mode.txt").read_text().split() != ["1", "0"]:
            raise ValueError("The readback diagnostic was disabled")
        groups = texture_reads((case / "client.log").read_text())
        signatures.append(Counter((group[0]["program"], group[0]["slot"], group[0]["format"],
                                   tuple((row["width"], row["height"], row["fnv64"]) for row in group))
                                  for group in groups))
        compressed = [g for g in groups if g[0]["format"].startswith("BC")]
        if any((g[-1]["width"], g[-1]["height"]) != (1, 1) for g in compressed):
            raise ValueError("A compressed readback omits the smallest level")
        shared, = [g[0] for g in groups if (g[0]["program"], g[0]["slot"], g[0]["format"], g[0]["width"], g[0]["height"])
                   == (20, 0, "RGBA8Unorm", 64, 8) and len(g) == 1]
        if shared["box"] != (1, 0, 63, 8) or shared["may_contribute"] != 496:
            raise ValueError("The measured shared alpha support differs from the projection")
        runs.append({
            "gpu_window": verified["verified_gpu_window"], "cast_rows": verified["verified_cast_rows"],
            "world_readback_sha256": verified["world_readback_sha256"],
            "texture_view_reads": len(groups), "mip_level_reads": sum(map(len, groups)),
        })
    if signatures[0] != signatures[1]:
        raise ValueError("The two captures observed different resource bytes or bindings")

    boxes = [support_box(g) for g in compressed]
    fully_covered = sum(b is not None and b[0] <= 0 and b[1] <= 0 and b[2] >= 1 and b[3] >= 1 for b in boxes)
    archived = read_json(scratch / "source-summary.json")
    geometry = archived["geometry_projection"]
    for key in ("area_kept_by_uv_clip", "area_kept_by_per_draw_scissor"):
        if not 0 <= geometry[key] <= geometry["geometric_area_before_depth"]:
            raise ValueError("Invalid geometric coverage estimate")
    return {
        "artifact_sha256": artifacts, "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_graphics": baseline["graphics"]["actual"], "gpu_tests_with_probe_disabled": int(suite[1]),
        "verified_readback_runs": runs, "identical_texture_signatures_across_runs": True,
        "shared_single_level_readback": {key: value for key, value in shared.items() if key != "name"},
        "compressed_mip_support": {
            "texture_view_reads": len(compressed),
            "format_counts": Counter(g[0]["format"] for g in compressed),
            "potentially_nonzero_1x1_level": sum(g[-1]["may_contribute"] > 0 for g in compressed),
            "full_domain_bilinear_support_box_over_all_levels": fully_covered,
            "distinct_readback_content_chains": len({tuple(row["fnv64"] for row in g) for g in compressed}),
        },
        "archived_late_draws": archived,
        "estimated_uv_clip_area_reduction": 1 - geometry["area_kept_by_uv_clip"] / geometry["geometric_area_before_depth"],
        "estimated_draw_scissor_area_reduction": 1 - geometry["area_kept_by_per_draw_scissor"] / geometry["geometric_area_before_depth"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.capture_root), indent=2))
