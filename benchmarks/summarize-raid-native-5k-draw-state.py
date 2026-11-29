"""Audit draw-adjacency eligibility and repeated native encoder bindings in the 5K raid."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
from itertools import groupby
import json
from pathlib import Path
from runpy import run_path

HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
LIFE = run_path(str(HERE / "summarize-raid-native-5k-vertex-consumers.py"))["LIFE"]
FIELDS = ("raster_and_pipeline", "vertex_bindings", "fragment_buffers", "fragment_textures_and_samplers")


@dataclass(frozen=True)
class Draw:
    state: tuple
    indexed: bool
    triangles: bool
    visibility: bool
    writes: bool
    index: int
    args: tuple

    def same_draw_binding(self, other):
        return (self.state, self.indexed, self.index, self.args) == (other.state, other.indexed, other.index, other.args)


@dataclass
class Pass:
    index: int
    serial: int
    begin: int
    draws: list
    setters: tuple
    unknown: Counter


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_text())


def read_passes(path):
    with path.open() as file:
        while line := file.readline():
            tag, *cols = line.split()
            if tag != "B" or len(cols) != 13:
                raise ValueError("Missing native queued-encoder state header")
            ident, serial, begin, draws, unknown, *counters = map(int, cols)
            if not ident or not serial or not begin or not 0 < draws < 50000:
                raise ValueError("Invalid encoder key or draw count")
            setters = tuple(zip(counters[::2], counters[1::2]))
            if any(not 0 <= duplicate <= count for count, duplicate in setters):
                raise ValueError("Invalid recorded setter counts")
            skipped = Counter()
            for _ in range(unknown):
                tag, name, n = file.readline().split()
                if tag != "X" or name in skipped or int(n) < 1:
                    raise ValueError("Invalid opaque encoder command")
                skipped[name] = int(n)
            packets = []
            for _ in range(draws):
                tag, *cols = file.readline().split()
                if tag != "D" or len(cols) != 16:
                    raise ValueError("Invalid native draw packet")
                a, b, c, d, indexed, tri, visibility, writes, index, *args = map(int, cols)
                if any(flag not in (0, 1) for flag in (indexed, tri, visibility, writes)) or bool(index) != bool(indexed):
                    raise ValueError("Invalid native draw resource or primitive")
                packets.append(Draw((a, b, c, d), indexed, tri, visibility, writes, index, tuple(args)))
            yield Pass(ident, serial, begin, packets, setters, skipped)


def contiguous_indices(a, b):
    if not (a.indexed and b.indexed and a.triangles and b.triangles and
            a.state == b.state and not (a.visibility or b.visibility or a.writes or b.writes) and a.index == b.index):
        return False
    # MTLIndexTypeUInt16 = 0, MTLIndexTypeUInt32 = 1.
    prim, n, index_type, offset, instances, base, instance_base = a.args
    right_prim, right_count, right_type, right_offset, right_instances, right_base, right_instance_base = b.args
    return (prim == right_prim and n > 0 and right_count > 0 and n % 3 == 0 and right_count % 3 == 0
            and index_type in (0, 1) and index_type == right_type and instances == right_instances == 1
            and base == right_base and instance_base == right_instance_base
            and right_offset == offset + n * (2 if index_type == 0 else 4))


def count_pass(draws):
    same_raster = same_state = ranges = 0
    buffer_binding_pairs = indexed_buffer_binding_pairs = 0
    longest_buffer_run = buffer_run = 1
    changes = Counter()
    for left, right in zip(draws, draws[1:]):
        if left.state[0] == right.state[0]:
            same_raster += 1
            for i, (a, b) in enumerate(zip(left.state, right.state)):
                if a != b:
                    changes[FIELDS[i]] += 1
        same_state += left.state == right.state and not (left.visibility or right.visibility or left.writes or right.writes)
        ranges += contiguous_indices(left, right)
        # Indirect commands can vary the bound buffers. The enclosing render
        # encoder still supplies a common raster and texture/sampler state.
        common = (left.state[0] == right.state[0] and left.state[3] == right.state[3] and
                  not (left.visibility or right.visibility or left.writes or right.writes))
        if common:
            buffer_binding_pairs += 1
            indexed_buffer_binding_pairs += left.indexed and right.indexed and left.triangles and right.triangles
            buffer_run += 1
            longest_buffer_run = max(longest_buffer_run, buffer_run)
        else:
            buffer_run = 1
    runs = [len(tuple(parts)) for _, parts in groupby(draw.state for draw in draws)]
    return {
        "recorded_draws": len(draws), "adjacent_draw_pairs": len(draws) - 1,
        "same_raster_adjacent_pairs": same_raster, "same_recorded_state_pairs_without_hazards": same_state,
        "contiguous_native_index_pairs": ranges, "longest_identical_recorded_state_run": max(runs),
        "same_raster_and_texture_pairs_allowing_buffer_changes": buffer_binding_pairs,
        "indexed_triangle_pairs_allowing_buffer_changes": indexed_buffer_binding_pairs,
        "longest_run_allowing_buffer_binding_changes": longest_buffer_run,
    }, changes


def compare_frames(a, b):
    hashed = pipeline = vertex = fragment = textures = prefix = len_seen = 0
    for left, right in zip(a.draws, b.draws):
        fields = [x == y for x, y in zip(left.state, right.state)]
        pipeline += fields[0]
        vertex += fields[1]
        fragment += fields[2]
        textures += fields[3]
        same = left.same_draw_binding(right)
        hashed += same
        if prefix == len_seen:
            prefix += same
        len_seen += 1
    return {"same_draw_bindings": hashed, "same_raster": pipeline, "same_vertex_bindings": vertex,
            "same_fragment_buffers": fragment, "same_fragment_textures": textures, "matching_prefix": prefix}


def read_capture(case, baseline, artifacts):
    verified = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                      measurement_seconds=45, submission_logging=True)
    window = verified["verified_gpu_window"]
    if ((case / "draw-state-mode.txt").read_text().strip() != "1" or any((case / "draw-state-gate.bin").read_bytes())
            or load(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}):
        raise ValueError("The original fixture and recorder process differ")
    by_end, stream = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    finals = [frame.final.submit for frame in frames]
    submits = {row.serial: row for row in stream[window["stream"]]}
    gates = load(case / "draw-state-gates.json")
    if len(gates) != 3:
        raise ValueError("Expected three warmed gates")
    selected = {}
    count = Counter()
    unknown = Counter()
    seen = set()
    for render in read_passes(case / "draw-state.tsv"):
        if render.index in seen or not any(gate["begin_ns"] <= render.begin <= gate["end_ns"] for gate in gates):
            raise ValueError("Encoder reused an audit identifier or began outside its armed gate")
        seen.add(render.index)
        count["recorded_native_4x_encoders"] += 1
        submission = submits.get(render.serial)
        if not submission:
            continue
        index = bisect_left(finals, submission.submit)
        if (index <= 0 or index >= len(frames) or not finals[index - 1] < render.begin <= submission.submit
                or not any(gate["begin_ns"] <= finals[index - 1] and finals[index] <= gate["end_ns"] for gate in gates)):
            continue
        count["observation_in_complete_verified_output"] += 1
        if render.unknown:
            count["encoders_with_opaque_operations"] += 1
            unknown.update(render.unknown)
        old = selected.get(index)
        if old is None or len(render.draws) > len(old.draws):
            selected[index] = render
    results = defaultdict(list)
    totals, changes = Counter(), Counter()
    setters, duplicates = Counter(), Counter()
    latest = None
    for index, render in sorted(selected.items()):
        count["verified_outputs_with_audited_native_pass"] += 1
        if render.unknown:
            count["largest_passes_with_opaque_operations"] += 1
            latest = None
            continue
        metrics, changed = count_pass(render.draws)
        totals.update({k: v for k, v in metrics.items() if not k.startswith("longest_")})
        changes.update(changed)
        for key, value in metrics.items():
            results[key].append(value)
        for category, (observed, redundant) in zip(FIELDS, render.setters):
            setters[category] += observed
            duplicates[category] += redundant
        if latest is not None and latest[0] == index - 1:
            for key, value in compare_frames(latest[1], render).items():
                results[f"adjacent_frame_{key}"].append(value)
            count["compared_adjacent_native_frames"] += 1
        latest = index, render
    if not results["recorded_draws"] or not seen:
        raise ValueError("There is no complete native pass with observed effective bindings")
    return {
        "case": case.name, "verified_gpu_window": window, "cast_rows": verified["verified_cast_rows"],
        "encoder_coverage": count, "opaque_operations": unknown,
        "native_state_metrics": {key: LIFE["distribution"](values) for key, values in results.items() if values},
        "native_draw_pairs": totals, "binding_changes_in_same_raster_pairs": changes,
        "setters": setters, "repeated_setters": duplicates,
    }


def summarize(root):
    results = HERE / "results"
    baseline = load(results / "raid-native-5k-max-baseline.json")
    reference = load(results / "raid-native-5k-guest-profile.json")
    scratch = root / "native-draw-state-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    restored = load(scratch / "restored-runtime.json")
    if (restored != reference["restored_runtime_sha256"] or
            any(artifacts[k] != v for k, v in restored.items()) or
            artifacts["renderer_sha256"] != sha(scratch / "renderer-build/libwinemetalgl.dylib")):
        raise ValueError("Native renderer, original game runtime, or restoration differs")
    tests = (scratch / "gpu-tests.log").read_text().splitlines()[-1]
    if tests not in ("344 tests, 0 failed checks", "345 tests, 0 failed checks"):
        raise ValueError("The audited renderer did not pass its native GPU suite")
    probe = load(scratch / "icb-rebind.json")
    if (probe["width"], probe["height"], probe["samples"], probe["indexed_commands"],
            probe["render_comparisons"], probe["bytes_matched_per_comparison"]) != (
                5120, 2880, 4, 45, 2, 5120 * 2880 * 4):
        raise ValueError("The indirect command probe used a different native fixture")
    if not probe["changed_pixels_after_buffer_update"] or not isinstance(probe["separate_texture_bindings_supported_by_icb"], bool):
        raise ValueError("The indirect replay did not verify the changing resource inputs")
    return {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "artifacts": artifacts, "restored_reference_runtime": restored, "gpu_checks_passed": int(tests.split()[0]),
        "captures": [read_capture(root / f"native-5k-draw-state-{i}", baseline, artifacts) for i in (1, 2)],
        "native_indirect_rebinding_probe": probe,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root), indent=2))
