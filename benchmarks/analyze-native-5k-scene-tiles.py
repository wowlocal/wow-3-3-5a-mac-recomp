"""Join native per-sample scene attachment comparisons to actual raid outputs."""

import argparse
from bisect import bisect_right
import json
from pathlib import Path
import re
from runpy import run_path
import struct


HERE = Path(__file__).resolve().parent
LIFECYCLE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
CAPTURE = run_path(str(HERE / "summarize-metal-frame-capture.py"))
WIDTH, HEIGHT, SAMPLES = 5120, 2880, 4
TILE_WIDTH, TILE_HEIGHT = 32, 16
COLUMNS, ROWS = WIDTH // TILE_WIDTH, HEIGHT // TILE_HEIGHT
TILE_PIXELS = TILE_WIDTH * TILE_HEIGHT
TILE_COUNT = COLUMNS * ROWS
HEADER, TILE = struct.Struct("<11Q"), struct.Struct("<5I")
CHANNELS = ("color", "depth", "stencil", "any_scene_attachment", "post_scene_color")


def load(path):
    return json.loads(path.read_text())


def damage_geometry(mask, scale):
    columns, rows = (COLUMNS + scale - 1) // scale, (ROWS + scale - 1) // scale
    affected = {(i % COLUMNS // scale, i // COLUMNS // scale) for i, changed in enumerate(mask) if changed}
    if not affected:
        return {"damage_pixels": 0, "rectangles": 0, "bounding_rectangle_pixels": 0}
    area = 0
    previous = set()
    rectangles = 0
    for y in range(rows):
        spans = []
        for x in range(columns):
            if (x, y) not in affected:
                continue
            area += min(scale, COLUMNS - x * scale) * min(scale, ROWS - y * scale) * TILE_PIXELS
            if spans and spans[-1][1] == x:
                spans[-1] = spans[-1][0], x + 1
            else:
                spans.append((x, x + 1))
        current = set(spans)
        rectangles += len(current - previous)
        previous = current
    start_x = min(x for x, _ in affected) * scale
    end_x = min(COLUMNS, (max(x for x, _ in affected) + 1) * scale)
    start_y = min(y for _, y in affected) * scale
    end_y = min(ROWS, (max(y for _, y in affected) + 1) * scale)
    return {"damage_pixels": area, "rectangles": rectangles,
            "bounding_rectangle_pixels": (end_x - start_x) * (end_y - start_y) * TILE_PIXELS}


def largest_clean_rectangle_pixels(clean):
    heights = [0] * COLUMNS
    largest = 0
    for row in range(ROWS):
        heights = [height + 1 if clean[row * COLUMNS + column] else 0
                   for column, height in enumerate(heights)]
        increasing = []
        for end, height in enumerate([*heights, 0]):
            start = end
            while increasing and increasing[-1][1] > height:
                start, previous_height = increasing.pop()
                largest = max(largest, (end - start) * previous_height)
            if not increasing or increasing[-1][1] < height:
                increasing.append((start, height))
    return largest * TILE_PIXELS


def sample(path):
    data = path.read_bytes()
    if len(data) != HEADER.size + TILE_COUNT * TILE.size:
        raise ValueError(f"An incomplete 5K scene tile comparison at {path.name}")
    header = HEADER.unpack_from(data)
    tiles = list(TILE.iter_unpack(data[HEADER.size:]))
    for color, depth, stencil, combined, late in tiles:
        if (max(color, depth, stencil) > combined or combined > color + depth + stencil
                or max(combined, late) > TILE_PIXELS):
            raise ValueError(f"The tile counts disagree in {path.name}")
    return header, tiles


def summarize(case):
    fixture = load(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    if (fixture["viewport"] != [0, 0, WIDTH, HEIGHT] or window["window_size"] != [WIDTH, HEIGHT]
            or fixture["multisample_count"] != SAMPLES or fixture["verified_cast_rows"] != 26
            or fixture["graphics"]["issues"] or window["missing_sequences"]
            or load(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("Expected the isolated, verified native 5K raid")
    pid, stream = window["pid"], window["stream"]
    completions = CAPTURE["read_completions"](case / "gpu.ns", pid, stream, WIDTH << 32 | HEIGHT)
    by_end, by_stream = LIFECYCLE["render_submissions"](case / "submissions.ns", pid)
    arrays = sorted((sample(path) for path in case.glob("scene-tiles.request.*.bin")), key=lambda row: row[0][1])
    if len(arrays) != 8:
        raise ValueError("Expected eight consecutive original scene snapshots")
    first_sequence = arrays[0][0][1]
    if first_sequence <= window["last_sequence"]:
        raise ValueError("Scene readback entered the verified timing window")
    stable = [True] * TILE_COUNT
    stable_on_reused_drawable = [True] * TILE_COUNT
    recovery_file = case / "legacy-recovered.json"
    isolation = {"method": "guarded process state and completion counter"}
    if recovery_file.exists():
        proof = load(recovery_file)
        begin, end = proof["verified_capture_gpu_range_ns"]
        before, after = proof["legacy_gpu_completion_brackets_ns"]
        if (proof["legacy_completed_frames_during_capture"] or not
                0 < before < begin == min(stamp for stamp, _ in completions.values())
                < end == max(stamp for stamp, _ in completions.values()) < after):
            raise ValueError("The reconstructed isolation witness is inconsistent with the GPU log")
        isolation = {"method": "verified legacy GPU completion brackets", **proof}
    prior_late = None
    outputs = []
    for index, (header, tiles) in enumerate(arrays):
        recording_stream, sequence, draws, submit_stream, scene_serial, final_serial, scene_draws, rank, width, height, samples = header
        if ((width, height, samples) != (WIDTH, HEIGHT, SAMPLES) or recording_stream != stream
                or sequence != first_sequence + index or rank != index or not 750 <= scene_draws <= draws):
            raise ValueError("The output did not follow the verified scene capture order")
        observed_end, observed_draws = completions[sequence]
        previous, = by_end[completions[sequence - 1][0]]
        final, = by_end[observed_end]
        submissions = by_stream[submit_stream]
        serials = [row.serial for row in submissions]
        frame = submissions[bisect_right(serials, previous.serial):bisect_right(serials, final.serial)]
        render = [row for row in frame if row.draws]
        if (draws != observed_draws or previous.stream != submit_stream or final.stream != submit_stream
                or final.serial != final_serial or sum(row.draws for row in frame) != draws
                or not render or render[0].serial != scene_serial or render[0].draws < scene_draws):
            raise ValueError(f"The captured scene was not on the first draw buffer of output {sequence}")
        changed = {field: {"pixels": sum(values), "tiles": sum(count != 0 for count in values)}
                   for field, values in zip(CHANNELS, zip(*tiles))}
        if changed["any_scene_attachment"]["pixels"] and index == 0:
            raise ValueError("The first snapshot compared against an uninitialized scene")
        late = [row[-1] != 0 for row in tiles]
        result = {"sequence": sequence, "draws": draws, "scene_draws": scene_draws,
                  "scene_submission": scene_serial, "final_submission": final_serial, "changed": changed}
        if prior_late is not None:
            scene_damage = [row[3] != 0 for row in tiles]
            drawable_damage = [scene or before or after for scene, before, after in zip(scene_damage, prior_late, late)]
            stable = [old and not dirty for old, dirty in zip(stable, scene_damage)]
            stable_on_reused_drawable = [old and not dirty for old, dirty in zip(stable_on_reused_drawable, drawable_damage)]
            result["mask_geometry"] = {
                "scene_changes": {str(k * TILE_WIDTH): damage_geometry(scene_damage, k) for k in (1, 2, 4, 8)},
                "scene_or_post_scene_color_changes": damage_geometry(drawable_damage, 1),
                "largest_unchanged_scene_rectangle_pixels": largest_clean_rectangle_pixels(
                    [not dirty for dirty in scene_damage]),
            }
        outputs.append(result)
        prior_late = late
    return {"verified_fixture": fixture, "isolation": isolation, "outputs": outputs,
            "same_scene_samples_in_all_eight_outputs_tiles": sum(stable),
            "same_scene_samples_and_no_post_scene_color_delta_tiles": sum(stable_on_reused_drawable),
            "largest_unchanged_scene_rectangle_in_all_eight_outputs_pixels": largest_clean_rectangle_pixels(stable)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--focused", type=Path, required=True)
    parser.add_argument("--gpu-test-log", type=Path, required=True)
    parser.add_argument("cases", type=Path, nargs="+")
    args = parser.parse_args()
    focused = load(args.focused)
    if focused != {"focus_passed": True, "samples": 4, "modified_sample": 3,
                   "tile_counts": [[1, 0, 0, 1, 0], [0, 1, 0, 1, 0], [0, 0, 1, 1, 1], [1, 1, 1, 1, 0]]}:
        raise ValueError("The focused sample and tile counters did not match their known changes")
    tests = re.search(r"^(\d+) tests, 0 failed checks$", args.gpu_test_log.read_text(), re.M)
    if not tests:
        raise ValueError("The original renderer's GPU suite did not pass")
    print(json.dumps({"tile_size": [TILE_WIDTH, TILE_HEIGHT], "tile_count": TILE_COUNT,
                      "focused_native_sample_validation": focused, "gpu_tests_with_audit_disabled": int(tests[1]),
                      "captures": [summarize(path) for path in args.cases]},
                     indent=2))
