"""Verify the native terrain visibility experiments and their paired Metal timings."""

import argparse
import json
from pathlib import Path
from runpy import run_path


HERE = Path(__file__).resolve().parent
TERRAIN = run_path(str(HERE / "analyze-native-5k-terrain-cache.py"))
ISOLATED = {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}


def load(path):
    return json.loads(path.read_text())


def original_scope():
    archive = load(HERE / "results/raid-native-5k-terrain-lighting.json")
    fixture = archive["fixture"]
    frames = archive["frames"]
    pairs = archive["input_comparisons"]
    sequences = [frame["sequence"] for frame in frames]
    if (fixture["viewport"] != [0, 0, 5120, 2880] or fixture["multisample_count"] != 4
            or fixture["graphics"]["issues"] or fixture["verified_cast_rows"] != 26
            or len(sequences) != 4 or sequences != list(range(sequences[0], sequences[0] + 4))
            or [pair["sequences"] for pair in pairs] != [list(pair) for pair in zip(sequences, sequences[1:])]):
        raise ValueError("Expected the verified four-frame native raid archive")
    immutable = ("vertices", "triangles", "driver", "cull_mode", "winding", "vertex_program")
    for pair in pairs:
        if (not pair["vertex_programs_match"] or any(pair["changed_draw_inputs"][key] for key in immutable)
                or pair["changed_vertex_outputs"]["clip_position"]
                or not pair["changed_vertex_outputs"]["primary_color"]):
            raise ValueError("The archived vertices, coverage inputs or lighting did not match")
    return {"viewport": [5120, 2880], "msaa": 4, "draws": 131, "sequences": sequences,
            "caster_count": 24, "verified_cast_rows": fixture["verified_cast_rows"],
            "archive_artifact_sha256": fixture["artifact_sha256"], "adjacent_input_comparisons": pairs}


def checked_replay(path, scope, isolation=None):
    if isolation is None:
        isolation = load(path.with_suffix(".isolation.json"))
    if isolation != ISOLATED:
        raise ValueError("An earlier WoW process rendered during the replay")
    raw = load(path)
    if (raw["viewport"] != scope["viewport"] or raw["msaa"] != scope["msaa"]
            or [row["sequence"] for row in raw["frames"]] != scope["sequences"]
            or any(row["archive_export_mismatch"] for row in raw["frames"])):
        raise ValueError("The original shader did not reproduce the archived samples")
    return raw


def stage_pairs(raw):
    return {stage: TERRAIN["paired"](raw, index) for stage, index in (("vertex", 1), ("fragment", 2))}


def depth_reuse(paths, scope):
    validation, *timed = [checked_replay(path, scope) for path in paths]
    if any(raw["frames"] != validation["frames"] or not raw["invalid_depth_pixel_diff"]
           or any(row["resolved_pixel_diff"] or row["sample_diff"] != [0, 0, 0] for row in raw["frames"])
           for raw in (validation, *timed)):
        raise ValueError("The reused depth and stale-seed control did not produce their expected samples")
    return {"sample_validation": validation["frames"],
            "retained_depth_allocated_bytes": validation["retained_depth_allocated_bytes"],
            "invalid_seed_pixel_diff": validation["invalid_depth_pixel_diff"],
            "setup_gpu_spans_ms": [raw["retained_depth_setup_ms"] for raw in timed],
            "paired_stage_envelopes_ms": [stage_pairs(raw) for raw in timed]}


def index_pruning(paths, trace, scope):
    triangles, draws, *timed = [checked_replay(path, scope) for path in paths]
    raw_trace_isolation = load(trace / "isolation.json")
    traced = checked_replay(trace / "replay.json", scope, {
        name: raw_trace_isolation[name] for name in ISOLATED
    })
    if triangles["prune_mode"] != "triangles" or triangles["eligibility_passed"] or "stage_batches_ms" in triangles:
        raise ValueError("The mismatching triangle list was not rejected before timing")
    if (triangles["owner_depth_sample_diff"]
            or not all(row["resolved_pixel_diff"] and row["sample_diff"][1] for row in triangles["frames"])):
        raise ValueError("The triangle comparison does not reproduce its per-sample difference")
    for raw in (draws, *timed, traced):
        if (raw["prune_mode"] != "draws" or not raw["eligibility_passed"] or raw["owner_depth_sample_diff"]
                or raw["original_draws"] != scope["draws"] or raw["original_triangles"] != triangles["original_triangles"]
                or raw["frames"] != draws["frames"]
                or any(row["resolved_pixel_diff"] or row["sample_diff"] != [0, 0, 0] for row in raw["frames"])):
            raise ValueError("Whole-draw removal did not preserve the original output")
    return {"original_triangles": draws["original_triangles"], "original_draws": draws["original_draws"],
            "seed_owner_depth_sample_diff": draws["owner_depth_sample_diff"],
            "triangle_pruning_validation": triangles["frames"],
            "whole_draw_pruning_validation": draws["frames"],
            "owner_setup_render_spans_ms": [raw["owner_pass_ms"] for raw in timed],
            "whole_draw_pruning_stage_envelopes_ms": [stage_pairs(raw) for raw in timed],
            "whole_draw_pruning_hardware": TERRAIN["trace_report"](trace)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--depth", type=Path, nargs=3, required=True)
    parser.add_argument("--pruning", type=Path, nargs=4, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    args = parser.parse_args()
    scope = original_scope()
    print(json.dumps({"native_scope": scope, "retained_depth": depth_reuse(args.depth, scope),
                      "pruned_indices": index_pruning(args.pruning, args.trace, scope)}, indent=2))
