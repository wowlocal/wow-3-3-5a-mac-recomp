"""Verify native glow coverage and paired load-versus-border-preservation timings."""

import argparse
import hashlib
import json
from pathlib import Path
from runpy import run_path
import struct


HERE = Path(__file__).resolve().parent
PAIRED = run_path(str(HERE / "analyze-native-5k-terrain-cache.py"))["paired"]
ISOLATION = {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}


def load(path):
    return json.loads(path.read_text())


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def scope(manifest):
    archived = load(HERE / "results/raid-native-5k-full-replay.json")
    fixture = manifest["verified_fixture"]
    frames = manifest["frames"]
    if (manifest["archive_sha256"] != archived["archive_command_stream_sha256"]
            or fixture != archived["verified_fixture"] or fixture["graphics"]["issues"]
            or [row["sequence"] for row in frames] != [row["sequence"] for row in archived["replayed_frames"]]
            or any(row["archived_load_action"] != "Load" for row in frames)):
        raise ValueError("The composite parameters do not come from the verified native 5K raid")
    bound = {}
    for name in ("vertices", "indices", "fixed", "driver", "fragment_source", "vertex_source"):
        bound[name] = digest(frames[0][name])
        if any(digest(row[name]) != bound[name] for row in frames):
            raise ValueError(f"The captured fullscreen draw changed its {name}")
    inputs = [{role: digest(frame[role]) for role in ("scene", "blur", "archive_samples")} for frame in frames]
    if len({row["scene"] for row in inputs}) != 4 or len({row["archive_samples"] for row in inputs}) != 4:
        raise ValueError("Expected four distinct scene inputs and composite results")
    positions = [list(row[:3]) for row in struct.iter_unpack("<3fI4f", Path(frames[0]["vertices"]).read_bytes())]
    return {"fixture": fixture, "archive_sha256": manifest["archive_sha256"], "archived_load_action": "Load",
            "original_draw_parameters_sha256": bound, "quad_vertex_positions": positions,
            "archived_input_images_sha256": inputs, "sequences": [row["sequence"] for row in frames]}


def verified(path, sequences):
    if load(path.with_suffix(".isolation.json")) != ISOLATION:
        raise ValueError("The earlier client rendered during the isolated draw")
    raw = load(path)
    if (raw["viewport"] != [5120, 2880] or raw["msaa"] != 4 or not raw["eligible"]
            or [row["sequence"] for row in raw["frames"]] != sequences):
        raise ValueError("The selected composite tests did not all complete")
    return raw


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("validation", type=Path)
    parser.add_argument("timings", type=Path, nargs=2)
    args = parser.parse_args()
    original = scope(load(args.manifest))
    validation = verified(args.validation, original["sequences"])["frames"]
    for frame in validation:
        if (frame["archive_interior_sample_diff"] or frame["different_seeds_interior_diff"]
                or frame["preserved_border_sample_diff"] != [0, 0]
                or not frame["different_seeds_sample_diff"] or not frame["discard_sample_diff"]
                or not frame["clipped_negative_control_interior_diff"]):
            raise ValueError("The retained border or the negative coverage controls failed")
    result = []
    for path in args.timings:
        raw = verified(path, original["sequences"])
        if raw["frames"] != validation or raw["border_buffer_bytes"] != 256_000:
            raise ValueError("The measured draw differs from the validated input or candidate")
        result.append({name: PAIRED(raw, index) for index, name in enumerate(
            ("vertex", "fragment", "total_gpu_span", "border_compute"), 1)})
    print(json.dumps({"native_scope": original, "sample_validation": validation,
                      "border_buffer_bytes": 256_000, "stage_timing_ms": result}, indent=2))
