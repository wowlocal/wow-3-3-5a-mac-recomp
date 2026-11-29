"""Compare stale and current renderer PGO on the same native 5K raid."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex


HERE = Path(__file__).resolve().parent
ISOLATED = {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}
PROFILE_WARNING = re.compile(r"Inconsistent number of value sites|profile-instr-out-of-date|profile.*hash mismatch",
                             re.IGNORECASE)


def load(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compiler_commands(path):
    selected = {}
    for row in load(path):
        arguments = shlex.split(row["command"]) if "command" in row else row["arguments"]
        profiles = [argument for argument in arguments if argument.startswith("-fprofile-use=")]
        if not profiles:
            # The vendored compilers build normally in both configurations.
            continue
        if len(profiles) != 1 or row["file"] in selected:
            raise ValueError("An optimized renderer object has an ambiguous compiler profile")
        selected[row["file"]] = ["-fprofile-use=PROFILE" if arg in profiles else arg for arg in arguments]
    if not selected:
        raise ValueError("Missing current and stale compiler commands")
    return selected


def build(folder, mode):
    path = folder / "artifacts" / mode
    metadata = load(path / "build.json")
    if metadata["mode"] != mode or metadata["renderer_sha256"] != sha(path / "libwinemetalgl.dylib"):
        raise ValueError(f"The renderer in {mode} changed after the build")
    sections = (path / "load-commands.txt").read_text()
    counters = bool(re.search(r"^\s+sectname __llvm_prf_cnts$", sections, re.M))
    if counters != (mode == "training"):
        raise ValueError(f"The {mode} renderer has the wrong LLVM instrumentation")
    size = (path / "size.txt").read_text()
    match = re.search(r"^\s*Section __text:\s*(\d+)\s*$", size, re.M)
    if "Segment __TEXT:" not in size or not match:
        raise ValueError(f"Cannot read the {mode} Mach-O text size")
    warnings = [line for line in (path / "build.log").read_text().splitlines()
                if "warning:" in line and PROFILE_WARNING.search(line)]
    return {**metadata, "text_bytes": int(match[1]), "contains_instrumentation": counters,
            "profile_warning_count": len(warnings),
            "value_site_warning_count": sum("Inconsistent number of value sites" in line for line in warnings),
            "draw_issue_profile_warning_count": sum("DrawState5issue" in line or "DrawState::issue" in line
                                                    for line in warnings)}


def case(root, name, mode, build_info, reference):
    run = root / name
    fixture = load(run / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    training = mode == "training"
    expected = "training 1" if training else "candidate 0"
    if ((run / "profile-variant.txt").read_text().strip() != mode
            or (run / "pgo-mode.txt").read_text().strip() != expected
            or (run / "resolve-handoff-mode.txt").read_text().split() != ["1", "0"]
            or (run / "pass-mode.txt").read_text().split() != ["2048", "0"]
            or (run / "deferred-swap-mode.txt").read_text().split() != ["0", "0"]
            or load(run / "legacy.json") != ISOLATED
            or fixture["graphics"]["issues"] or fixture["graphics"]["actual"] != reference["graphics"]["actual"]
            or fixture["verified_cast_rows"] != 26 or fixture["multisample_count"] != 4
            or window["window_size"] != [5120, 2880] or window["missing_sequences"]
            or window["measurement_duration_ns"] != 60_000_000_000
            or not fixture["world_readback_sha256"]):
        raise ValueError(f"The runtime controls changed in {name}")
    if (fixture["artifact_sha256"]["renderer_sha256"] != build_info[mode]["renderer_sha256"]
            or any(fixture["artifact_sha256"][name] != reference["artifact_sha256"][name]
                   for name in ("runtime_unsigned_sha256", "runtime_signed_sha256"))):
        raise ValueError(f"The measured window came from different code in {name}")
    if training:
        record = load(run / "training-profile.json")
        path = run / record["name"]
        if record["size"] <= 0 or path.stat().st_size != record["size"] or sha(path) != record["sha256"]:
            raise ValueError(f"The training profile changed after collection in {name}")
        return {"verified_fixture": fixture, "raw_profile": record}
    if list(run.glob("*.profraw")):
        raise ValueError(f"The timed renderer emitted a training profile in {name}")
    return fixture


def draw_issue_profile(work, mode):
    text = (work / f"{mode}-profile.txt").read_text()
    count = re.search(r"^\s+Counters: (\d+)$", text, re.M)
    fingerprint = re.search(r"^\s+Hash: (0x[0-9a-f]+)$", text, re.M)
    functions = re.search(r"^Total functions: (\d+)$", text, re.M)
    blocks = re.search(r"^\s+Block counts: \[([^\n]+)\]$", text, re.M)
    if not all((count, fingerprint, functions, blocks)) or "Functions shown: 1" not in text:
        raise ValueError("The native draw issue profile is missing")
    measured = [int(value) for value in blocks[1].split(",")]
    if len(measured) != int(count[1]) or not max(measured):
        raise ValueError("The native draw issue profile did not capture execution")
    return {"function_hash": fingerprint[1], "instrumented_counters": int(count[1]),
            "profiled_functions": int(functions[1]), "nonzero_block_counters": sum(i > 0 for i in measured),
            "maximum_block_count": max(measured)}


def summarize(capture_root, work):
    reference = load(HERE / "results/raid-native-5k-resolve-handoff.json")["live_handoff"]["live_activation"]["verified_fixture"]
    builds = {mode: build(work, mode) for mode in ("training", "stale", "fresh")}
    source_hashes = {value["source_tree_sha256"] for value in builds.values()}
    compilers = {value["clang_version"] for value in builds.values()}
    if (len(source_hashes) != 1 or len(compilers) != 1
            or builds["fresh"]["profile_sha256"] != sha(work / "fresh.profdata")
            or builds["stale"]["profile_sha256"] == builds["fresh"]["profile_sha256"]):
        raise ValueError("The comparison builds differ in source or compiler")
    commands = [compiler_commands(work / "artifacts" / mode / "compile_commands.json") for mode in ("stale", "fresh")]
    if commands[0] != commands[1]:
        raise ValueError("The optimized compile commands differ beyond the profile path")
    training = [case(capture_root, f"native-5k-pgo-refresh-train-{i}", "training", builds, reference) for i in (1, 2)]
    order = ("stale", "fresh", "fresh", "stale")
    timed = [case(capture_root, f"native-5k-pgo-refresh-{i}-{mode}", mode, builds, reference)
             for i, mode in enumerate(order, 1)]
    windows = [fixture["verified_gpu_window"] for fixture in timed]
    metrics = ("average_completed_fps", "p99_gpu_completion_gap_ns")
    deltas = [{key: windows[b][key] - windows[a][key] for key in metrics} for a, b in ((0, 1), (3, 2))]
    test_status = {}
    for mode in ("stale", "fresh"):
        text = (work / f"gpu-tests-{mode}.log").read_text()
        library = work / "artifacts" / mode / "libwinemetalgl.dylib"
        passed = re.search(r"^(\d+) tests, 0 failed checks$", text, re.M)
        if (not passed or str(library) not in text
                or "PASS gpu_native_scene_resolve_handoff_preserves_both_storage_owners" not in text):
            raise ValueError(f"GPU compatibility tests did not complete with the {mode} renderer")
        test_status[mode] = int(passed[1])
    return {"builds": builds, "normalized_pgo_compile_commands": len(commands[0]),
            "profiled_draw_issue": {mode: draw_issue_profile(work, mode) for mode in ("stale", "fresh")},
            "training": training, "gpu_compatibility_tests": test_status,
            "paired_order": list(order), "native_5k_windows": timed, "paired_changes": deltas,
            "control_repeat_spread": {key: abs(windows[3][key] - windows[0][key]) for key in metrics}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("build_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.build_root), indent=2))
