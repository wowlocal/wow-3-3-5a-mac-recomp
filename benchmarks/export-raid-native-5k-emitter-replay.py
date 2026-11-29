"""Export complete emitter calls for an isolated AArchX replay."""

import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
import mmap
import os
from pathlib import Path
from runpy import run_path
import shutil
from statistics import median
import struct
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
FOOTPRINT = run_path(str(HERE / "summarize-raid-native-5k-particle-footprints.py"))
PLAN, LIFE = FOOTPRINT["PLAN"], FOOTPRINT["LIFE"]
ROW_SIZE = 37776
ROW_LIMIT = 4096
ROW_HEADER = struct.Struct("<6Q6I")
FORMAT_OFFSET = 900
PAYLOAD_OFFSET = FORMAT_OFFSET + 8
MEMORY = FOOTPRINT["MEMORY"]
IMAGE_FIRST, IMAGE_END = 0x1000, 0x113AF30


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def coalesce_bytes(values):
    spans = []
    for address, value in sorted(values.items()):
        if spans and address == spans[-1][0] + len(spans[-1][1]):
            spans[-1][1].append(value)
        else:
            spans.append((address, bytearray([value])))
    return spans


def extract_case(raw, sample, fill, scope):
    seq, start, stop, cpu, first, end, emitter, layout, normal, dest, byte_count, _ = ROW_HEADER.unpack_from(sample)
    job = FOOTPRINT["Job"](cpu, fill)
    initial, written = {}, set()
    issues = Counter()
    root_sp, = struct.unpack_from("<Q", sample, ROW_HEADER.size + 4 * 8)
    stride, flags = struct.unpack_from("<II", sample, FORMAT_OFFSET)
    if (root_sp != fill.quad_before[1][4] or fill.vertices * stride != byte_count
            or (stride, flags) != (fill.quad_before[1][10], fill.quad_before[1][18])):
        raise ValueError("Recorded emitter differs from its original stack or vertex advance")
    last = start
    view = memoryview(raw)[(first + 1) * MEMORY.size:(end + 1) * MEMORY.size]
    try:
        for index, data in enumerate(MEMORY.iter_unpack(view), first + 1):
            ordinal, tick, owner, pc, address, size, mode, esp, *_, kind = data
            if ordinal != index or not last <= tick <= stop or owner != cpu or pc not in scope:
                raise ValueError(f"Out-of-order memory record for whole emitter {seq}")
            last = tick
            job.record(kind, pc, address, size, mode, esp)
            if kind not in (1, 5) or mode not in (1, 2, 3):
                continue
            private_stack = esp <= address < address + size <= root_sp
            if mode != 2 and kind == 1 and not private_stack:
                at = index * MEMORY.size + 44
                for lane, byte in enumerate(raw[at:at + size], address):
                    if lane not in written and initial.setdefault(lane, byte) != byte:
                        issues["changed_external_input_during_call"] += 1
            if mode != 1 and not private_stack:
                written.update(range(address, address + size))
    finally:
        view.release()
    reasons = Counter()
    if FOOTPRINT["classify"](job, reasons, issues)[2] is None:
        issues["excluded_by_original_memory_model"] += 1
    if issues:
        return None, issues
    args = struct.pack("<4I", emitter, layout, fill.selected, fill.quad_before[1][3])
    for address, byte in enumerate(args, root_sp):
        if initial.setdefault(address, byte) != byte:
            raise ValueError("The caller arguments disagree with captured input")
    # The caller supplies all layout words even if some are unused by this branch.
    for address, byte in enumerate(struct.pack("<9I", *fill.quad_before[1][6:15]), layout):
        if address in initial and initial[address] != byte:
            raise ValueError("The layout snapshot disagrees with captured input")
        initial[address] = byte
    if not fill.quad_before[1][11]:
        for address, byte in enumerate(struct.pack("<3I", *fill.quad_before[1][15:18]), normal):
            initial.setdefault(address, byte)
    return (coalesce_bytes(initial), len(initial), len(written), stride, flags), reasons


def read_samples(case, scope, verified_window):
    size = (ROW_LIMIT + 1) * ROW_SIZE
    manifest = load(case / "particle-memory-gates.json")
    if manifest["armed_ms"] != 160 or manifest["offsets"] != [3, 16, 29]:
        raise ValueError("The measurement fixture enabled different capture gates")
    by_time = {}
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", verified_window["pid"])
    frames, _ = LIFE["read_frames"](case, verified_window, by_end, False)
    submissions = [frame.final.submit for frame in frames]
    with (case / "particle-plan.bin").open("rb") as plan:
        with mmap.mmap(plan.fileno(), 0, access=mmap.ACCESS_READ) as layout:
            for gate in manifest["gates"]:
                start, end = gate["layout"]
                opened = struct.unpack_from("<Q", layout, (start + 1) * PLAN["ROW"].size + 8)[0]
                closed = struct.unpack_from("<Q", layout, end * PLAN["ROW"].size + 8)[0]
                for cpu, group, end_tick in PLAN["mapped_groups"](layout, start, end, quad_layout=True):
                    output = bisect_right(submissions, end_tick)
                    if (not bisect_right(submissions, opened) < output < bisect_right(submissions, closed)
                            or output != bisect_right(submissions, group.start)):
                        continue
                    counts, paths, failures = Counter(), Counter(), Counter()
                    PLAN["check_group"](group, counts, paths, failures)
                    if not counts["nonempty_groups_with_exact_prefix_positions"]:
                        continue
                    for fill in group.fills:
                        if fill.quad_before is not None:
                            by_time[cpu, fill.quad_before[0]] = fill
    counts, rejections = Counter(), Counter()
    shapes, particles_by_shape, flags = Counter(), Counter(), Counter()
    bytes_per_call, spans_per_call = [], []
    records = []
    with (case / "whole-emitter.bin").open("rb") as bin_file, (case / "particle-memory.bin").open("rb") as memory:
        with mmap.mmap(bin_file.fileno(), 0, access=mmap.ACCESS_READ) as samples:
            with mmap.mmap(memory.fileno(), 0, access=mmap.ACCESS_READ) as raw:
                n, = struct.unpack_from("<Q", samples)
                event_count, armed, owner = struct.unpack_from("<3Q", raw)
                if len(samples) != size or not 0 < n < ROW_LIMIT or armed or owner:
                    raise ValueError("Emitter state recorder incomplete or overwritten")
                before = 0
                for index in range(1, n + 1):
                    sample = samples[index * ROW_SIZE:(index + 1) * ROW_SIZE]
                    sequence, start, stop, cpu, first, end, emitter, layout, normal, dest, payload, selected = (
                        ROW_HEADER.unpack_from(sample)
                    )
                    if not sequence == index or not before <= first < end <= event_count or start >= stop:
                        raise ValueError("Invalid emitter sample sequence")
                    before = end
                    counts["captured_calls"] += 1
                    fill = by_time.get((cpu, start))
                    if fill is None:
                        counts["calls_without_verified_mapping"] += 1
                        continue
                    if fill.quad_after[0] != stop or fill.entry[0] != emitter or fill.selected != selected:
                        raise ValueError("The replay state differs from the original emitter call")
                    result, issues = extract_case(raw, sample, fill, scope)
                    if result is None:
                        rejections.update(issues)
                        counts["calls_requiring_original_path"] += 1
                        continue
                    spans, byte_count, written_bytes, stride, emitter_flags = result
                    counts["verified_call_snapshots"] += 1
                    counts["initial_input_bytes"] += byte_count
                    counts["initial_input_spans"] += len(spans)
                    counts["classified_external_written_bytes"] += written_bytes
                    counts["vertex_bytes"] += payload
                    counts["classified_accesses"] += end - first
                    shapes[stride] += 1
                    particles_by_shape[stride] += fill.vertices // 4
                    flags[hex(emitter_flags)] += 1
                    bytes_per_call.append(byte_count)
                    spans_per_call.append(len(spans))
                    records.append((sample, spans))
    if not records:
        raise ValueError("No complete whole-emitter input and output was verified")
    sizes = {"snapshot_bytes_median": median(bytes_per_call), "snapshot_bytes_maximum": max(bytes_per_call),
             "snapshot_spans_median": median(spans_per_call), "snapshot_spans_maximum": max(spans_per_call)}
    formats = {width: {"calls": shapes[width], "particles": particles_by_shape[width]} for width in sorted(shapes)}
    rejected = []
    for reason, events in rejections.items():
        name, flags_word = (reason, None) if isinstance(reason, str) else (reason[0], hex(reason[1]))
        rejected.append({"reason": name, "emitter_flags": flags_word, "events": events})
    return records, counts, rejected, sizes, formats, flags


def original_text(guest):
    with tempfile.TemporaryDirectory(prefix="raid-emitter-replay.") as folder:
        thin = Path(folder) / "guest-i386"
        subprocess.run(["xcrun", "lipo", "-thin", "i386", str(guest), "-output", str(thin)], check=True)
        text_section = FOOTPRINT["TRACE"]["text_section"]
        return text_section(thin.read_bytes())


def source_word(values, address):
    try:
        return struct.unpack("<I", bytes(values[address + i] for i in range(4)))[0]
    except KeyError:
        return None


def source_ranges(sample, values):
    *_, emitter, layout, normal, _, _, selected = ROW_HEADER.unpack_from(sample)
    stack = struct.unpack_from("<Q", sample, ROW_HEADER.size + 4 * 8)[0]
    stride = struct.unpack_from("<I", sample, FORMAT_OFFSET)[0]
    ranges = [(emitter, 0x230), (stack, 16), (layout, 36)]
    matrix = source_word(values, stack + 12)
    if matrix:
        ranges.append((matrix, 64))
    if stride == 24:
        ranges.append((normal, 12))
    colors = source_word(values, emitter + 0x11C)
    if colors:
        ranges.append((colors, 0x58))

    order = source_word(values, emitter + 0x54)
    if order:
        indices = [source_word(values, order + 4 * i) for i in range(selected)]
        ranges.append((order, selected * 4))
        for offset, size in ((0x34, 32), (0x44, 64)):
            particles = source_word(values, emitter + offset)
            if particles:
                ranges.extend((particles + size * index, size) for index in indices if index is not None)

    # The original renderer mode query calls a helper that adds 0x214
    # before loading the word at offset 0x14.
    link = source_word(values, 0x112106C)
    if link:
        ranges.append((link, 4))
        device = source_word(values, link)
        if device:
            ranges.append((device + 0x228, 4))
    return FOOTPRINT["merge"]([(address, address + size) for address, size in ranges])


def check_source_layouts(samples):
    input_bytes = owned_bytes = fully_covered_calls = 0
    image_bytes = set()
    reserved = []
    for sample, spans in samples:
        values = {address + lane: byte for address, data in spans for lane, byte in enumerate(data)}
        ranges = source_ranges(sample, values)
        image = {address for address in values if IMAGE_FIRST <= address < IMAGE_END}
        image_bytes.update(image)
        seen = sum(1 for lo, hi in ranges for address in range(lo, hi) if address in values and address not in image)
        input_bytes += len(values)
        owned_bytes += seen + len(image)
        fully_covered_calls += seen + len(image) == len(values)
        reserved.append(sum(hi - lo for lo, hi in ranges))
    return {
        "calls_with_all_observed_source_bytes_in_model": fully_covered_calls,
        "observed_source_bytes": input_bytes, "source_bytes_accounted_for": owned_bytes,
        "distinct_observed_image_source_bytes": len(image_bytes),
        "planned_non_image_bytes_median": median(reserved), "planned_non_image_bytes_maximum": max(reserved),
    }


def write_replay_file(guest, samples, output):
    code_base, code = original_text(guest)
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as log:
        log.write(struct.pack("<4sIII", b"WER2", code_base, len(code), len(samples)))
        log.write(code)
        for sample, spans in samples:
            log.write(sample)
            log.write(struct.pack("<I", len(spans)))
            for address, data in spans:
                log.write(struct.pack("<II", address, len(data)))
                log.write(data)


def export(root, guest, output):
    baseline = load(HERE / "results/raid-native-5k-max-baseline.json")
    reference = load(HERE / "results/raid-native-5k-guest-profile.json")
    scratch = root / "emitter-replay-5k"
    artifacts = load(scratch / "artifact-sha256.json")
    if sha(guest) != reference["guest_image_sha256"] or artifacts["renderer_sha256"] != reference["artifact_sha256"]["renderer_sha256"]:
        raise ValueError("Emitter replay requires the recorded native 5K client and renderer")
    restored = load(scratch / "restored-runtime.json")
    if restored != reference["restored_runtime_sha256"]:
        raise ValueError("The installed runtime has yet to be restored")
    pcs, closures = FOOTPRINT["TRACE"]["instruction_table"](guest, {"mapped_quad_generator": (0x882C80, 6)})
    if (scratch / "emit-pcs.bin").read_bytes() != struct.pack(f"<{len(pcs)}I", *pcs):
        raise ValueError("The recorder scope does not match the original call graph")
    if sha(scratch / "runtime-source/ocerz") != artifacts["runtime_unsigned_sha256"]:
        raise ValueError("The checked runtime does not match the diagnostic")
    if not (scratch / "i386.log").read_text().endswith("test_m32: 812 checks, 0 failed\n"):
        raise ValueError("The diagnostic did not pass the recorded i386 suite")
    runs, samples = [], []
    for number in (3, 4):
        case = root / f"native-5k-emitter-replay-{number}"
        verified = FOOTPRINT["VERIFY"](case, case / "graphics-settings.lua", measurement_seconds=45)
        if (verified["artifact_sha256"] != artifacts or verified["graphics"]["actual"] != baseline["graphics"]["actual"]
                or verified["graphics"]["issues"] or (case / "color-only-msaa-mode.txt").read_text().split() != ["1", "0"]
                or (case / "pass-mode.txt").read_text().split() != ["2048", "1"]):
            raise ValueError("The capture did not use the full native 5K fixture")
        window = verified["verified_gpu_window"]
        found, counts, rejections, sizes, formats, flags = read_samples(case, set(pcs), window)
        samples.extend(found)
        runs.append({"case": case.name, "counts": counts, "rejected": rejections, "sources": sizes,
                     "vertex_formats": formats, "emitter_flags": flags, "verified_gpu_window": window,
                     "cast_rows": verified["verified_cast_rows"]})
    write_replay_file(guest, samples, output)
    return {"captures": runs, "guest_image_sha256": sha(guest), "emitter_scope": closures, "artifact_sha256": artifacts,
            "restored_reference_runtime": restored, "replay_file_sha256": sha(output),
            "exported_complete_emitters": len(samples), "general_i386_checks_passed": 812,
            "observed_source_layout_model": check_source_layouts(samples)}


def check_runner(runner, cases, expected_calls, expected_particles, expected_bytes):
    command = [str(runner.resolve()), str(cases)]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    replay = json.loads(result.stdout)
    if (replay["emitter_calls"] != expected_calls or replay["particles"] != expected_particles
            or replay["vertex_bytes"] != expected_bytes or replay["output_mismatches"] or replay["cpu_state_mismatches"]
            or any(replay["state_fields"])):
        raise ValueError("The worker did not verify the complete captured result")
    return replay


def check_changed_vertex(runner, cases, expected_calls):
    with tempfile.TemporaryDirectory(prefix="raid-emitter-replay-negative.", dir=cases.parent) as folder:
        changed = Path(folder) / "changed-vertex.bin"
        shutil.copyfile(cases, changed)
        with changed.open("r+b") as data:
            _, _, code_size, calls = struct.unpack("<4sIII", data.read(16))
            data.seek(code_size, os.SEEK_CUR)
            for index in range(calls):
                row = data.tell()
                sample = data.read(ROW_SIZE)
                if ROW_HEADER.unpack_from(sample)[10]:
                    data.seek(row + PAYLOAD_OFFSET)
                    data.write(bytes([sample[PAYLOAD_OFFSET] ^ 1]))
                    break
                spans, = struct.unpack("<I", data.read(4))
                for _ in range(spans):
                    _, size = struct.unpack("<II", data.read(8))
                    data.seek(size, os.SEEK_CUR)
            else:
                raise ValueError("No captured vertex for the negative comparison")
        result = subprocess.run([str(runner.resolve()), str(changed)], capture_output=True, text=True)
        if result.returncode != 1:
            raise ValueError("The replay accepted a changed vertex witness")
        replay = json.loads(result.stdout)
        if (replay["emitter_calls"] != expected_calls or replay["output_mismatches"] != 1
                or replay["cpu_state_mismatches"] or "vertices 1, bounds 0, layout 0, normal 0" not in result.stderr):
            raise ValueError("The changed vertex did not cause the expected comparison failure")
        return {"sample": index + 1, "changed_output_bytes": 1, "detected_output_mismatches": 1}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runner", type=Path)
    args = parser.parse_args()
    report = export(args.capture_root, args.i386_executable, args.output)
    if args.runner:
        particles = sum(shape["particles"] for run in report["captures"] for shape in run["vertex_formats"].values())
        vertex_bytes = sum(run["counts"]["vertex_bytes"] for run in report["captures"])
        report["isolated_worker"] = check_runner(
            args.runner, args.output, report["exported_complete_emitters"], particles, vertex_bytes,
        )
        report["negative_comparison"] = check_changed_vertex(args.runner, args.output, report["exported_complete_emitters"])
    print(json.dumps(report, indent=2))
