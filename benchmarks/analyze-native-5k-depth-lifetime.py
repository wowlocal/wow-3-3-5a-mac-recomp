"""Verify exact native terrain replay under three depth/stencil lifetime policies."""

import argparse
import json
from pathlib import Path
from runpy import run_path


PAIRED = run_path(str(Path(__file__).with_name("analyze-native-5k-terrain-cache.py")))["paired"]


def summarize(path):
    raw = json.loads(path.read_text())
    isolation = json.loads(path.with_suffix(".isolation.json").read_text())
    if isolation != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}:
        raise ValueError("The native GPU trial was not isolated")
    if raw["viewport"] != [5120, 2880] or raw["msaa"] != 4 or len(raw["frames"]) != 4:
        raise ValueError("The replay has a different graphics scope")
    for frame in raw["frames"]:
        if frame["archive_export_mismatch"] or frame["pixel_diff"] != [0, 0] or frame["sample_diff"] != [0, 0]:
            raise ValueError("The original stored, private discarded and memoryless depth outputs differed")
    batches = raw.pop("stage_batches_ms")
    if len(batches) != 96:
        raise ValueError("The two paired native timing arms did not complete")
    raw["stage_timing"] = {}
    for index, name in enumerate(("discard_private_depth_after_last_use", "use_tile_local_depth")):
        group = {"stage_batches_ms": batches[index * 48:(index + 1) * 48]}
        raw["stage_timing"][name] = {stage: PAIRED(group, column, index, index + 1)
                                      for column, stage in ((1, "vertex"), (2, "fragment"))}
    raw["isolation"] = isolation
    return raw


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replay", type=Path)
    print(json.dumps(summarize(parser.parse_args().replay), indent=2))
