"""Verify archived color consumers and measure the memoryless 5K scene handoff."""

import argparse
import json
from pathlib import Path
from runpy import run_path


HERE = Path(__file__).resolve().parent
CAPTURE = run_path(str(HERE / "analyze-raid-native-5k-terrain-lighting.py"))
GLOW = run_path(str(HERE / "analyze-native-5k-glow-composite.py"))
TERRAIN = run_path(str(HERE / "analyze-native-5k-terrain-cache.py"))
GEOMETRY = CAPTURE["GEOMETRY"]
VIEWPORT = [5120, 2880]


def subresources(debugger, encoder):
    children = debugger.run(f"go {encoder}")[-1]["children"]
    return {row["name"]: row["values"][-1]["value"].split()[0]
            for row in children if row["name"] in ("color0", "color10")}


def color_consumers(capture, session, original):
    fixture, frames = CAPTURE["fixture_and_frames"](capture)
    if fixture != original["fixture"]:
        raise ValueError("The selected archive is a different verified raid")
    debugger = GEOMETRY["Debugger"](capture, session, "raid-burst.gputrace")
    CAPTURE["command_groups"](debugger, frames)
    copy_selector = "copyFromTexture:sourceSlice:sourceLevel:sourceOrigin:sourceSize:toTexture:"
    report = []
    for frame in frames:
        scene, final = frame["first_pass"], frame["final"]
        scene_colors = subresources(debugger, scene)
        final_colors = subresources(debugger, final)
        if scene_colors != final_colors or set(scene_colors) != {"color0", "color10"}:
            raise ValueError("The native MSAA and resolve attachments changed within the output")
        scope = debugger.run(f"info {scene}/color0", f"info {final}/color0")
        if ([item["loadAction"] for item in scope] != ["Clear", "Load"]
                or any((item["dimensions"], item["sampleCount"]) != ("5120x2880", "4") for item in scope)):
            raise ValueError("The attachment lifetime differs from the tested handoff")
        main_draws = frame["draw_counts_by_buffer_and_encoder"][0][0]
        last, first = debugger.run(f"go {scene}/draw{main_draws-1}", f"go {final}/draw0")
        last_api, first_api = [int(GEOMETRY["API"].search(row["links"]["a"])[1]) for row in (last, first)]
        events = []
        for position in range(last_api + 1, first_api, 32):
            events.extend(debugger.run(*(f"info /api_calls/api{i}" for i in range(position, min(position + 32, first_api)))))
        copies = [row for row in events if copy_selector in row["text"]
                  and row["sourceTexture"].split()[0] == scene_colors["color10"]]
        if (len(copies) != 1 or copies[0]["sourceSize"] != "5120x2880x1"
                or any(copies[0][key] != "0, 0, 0" for key in ("sourceOrigin", "destinationOrigin"))):
            raise ValueError("Expected one full-size copy of the resolved scene")
        copied = copies[0]["destinationTexture"].split()[0]
        fragment = debugger.run(f"go {final}/draw0/fragment")[-1]["children"]
        view, = [row["values"][-1]["value"] for row in fragment if row["name"] == "tex[0]"]
        binding, = debugger.run(f"info {view}")
        if binding["parentTexture"].split()[0] != copied:
            raise ValueError("Glow does not sample the full-size resolved scene copy")
        msaa = scene_colors["color0"]
        explicit_msaa_consumers = sum(row[key].split()[0] == msaa for row in events
                                      for key in ("sourceTexture", "texture") if row.get(key, "").split())
        scene_store, = [row["storeAction"] for row in events[:1]
                        if "setColorStoreAction" in row["text"] and row["colorAttachmentIndex"] == "0"]
        if scene_store != "StoreAndMultisampleResolve":
            raise ValueError("The original main pass uses a different store policy")
        report.append({"sequence": frame["sequence"], "original_main_draws": main_draws,
                       "original_scene_store_action": scene_store, "original_glow_load_action": "Load",
                       "full_resolution_resolve_texture_copy_bytes": 5120 * 2880 * 4,
                       "explicit_msaa_source_bindings_before_glow": explicit_msaa_consumers})
    return report


def isolated(path):
    data = GLOW["load"](path.with_suffix(".isolation.json"))
    if data != GLOW["ISOLATION"]:
        raise ValueError("The earlier client rendered during this comparison")
    return GLOW["load"](path)


def validate_handoff(paths, sequences, mode):
    focus, *timed = [isolated(path) for path in paths]
    frames = focus["tile_handoff_validation"]
    if ([row["sequence"] for row in frames] != sequences
            or any(row[key] != [0, 0] for row in frames for key in
                   ("scene_resolved_diff", "composite_resolved_diff", "composite_sample_diff"))):
        raise ValueError("The two-pass handoff changed color or a retained sample")
    for replay in (focus, *timed):
        if (replay["handoff_export_mode"] != mode or not replay["tile_handoff_eligible"]
                or replay["memoryless_scene_bytes"] or replay["tile_handoff_validation"] != frames
                or replay["viewport"] != VIEWPORT or replay["msaa"] != 4):
            raise ValueError("The timing did not use the exact validated handoff")
    return {"validation": frames, "memoryless_color_bytes": focus["memoryless_scene_bytes"],
            "paired_command_buffer_gpu_span_ms": [TERRAIN["paired"](replay, 1) for replay in timed]}


def validate_terrain(paths, trace, sequences):
    focus, *timed = [isolated(path) for path in paths]
    traced = GLOW["load"](trace / "replay.json")
    frames = focus["frames"]
    if ([row["sequence"] for row in frames] != sequences
            or any(row["archive_export_mismatch"] or row["resolved_pixel_diff"]
                   or row["border_depth_stencil_sample_diff"] != [0, 0, 0] for row in frames)):
        raise ValueError("The native terrain border, resolve or depth/stencil differed")
    for replay in (focus, *timed, traced):
        if (replay["viewport"] != VIEWPORT or replay["msaa"] != 4 or replay["frames"] != frames
                or replay["memoryless_color_bytes"] or replay["border_bytes"] != 256_000
                or replay["stored_color_bytes"] != focus["stored_color_bytes"]):
            raise ValueError("The timing did not match the reference native terrain render")
    return {"validation": frames, "memoryless_color_bytes": focus["memoryless_color_bytes"],
            "stored_color_bytes": focus["stored_color_bytes"], "border_bytes": focus["border_bytes"],
            "paired_stage_envelopes_ms": [
                {name: TERRAIN["paired"](replay, index) for index, name in ((1, "vertex"), (2, "fragment"))}
                for replay in timed
            ], "hardware_activity": TERRAIN["trace_report"](trace)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("archive_case", type=Path)
    parser.add_argument("session", type=int)
    for mode in ("tile", "fragment", "terrain"):
        parser.add_argument("--" + mode, nargs=3, type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    args = parser.parse_args()
    original = GLOW["scope"](GLOW["load"](args.manifest))
    runs = {mode: validate_handoff(files, original["sequences"], mode)
            for mode, files in (("tile", args.tile), ("border_fragments", args.fragment))}
    print(json.dumps({"native_scope": original, "archived_color_consumers": color_consumers(
        args.archive_case, args.session, original), "two_pass_replay": runs,
        "original_131_draw_terrain": validate_terrain(args.terrain, args.trace, original["sequences"])}, indent=2))
