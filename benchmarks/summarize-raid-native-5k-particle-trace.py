"""Verify guarded particle-region tracing and warmed native 5K A/B timings."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
STAGE = run_path(str(HERE / "summarize-raid-native-5k-bounds-stage.py"))
BINS = run_path(str(HERE / "summarize-raid-native-5k-guarded-descriptor-ab.py"))["completion_bins"]
VERIFY = STAGE["PROFILE"]["VERIFY"]
METRICS = STAGE["METRICS"]
ACTIVATION = "ocerz: guarded particle trace active"
ROW = re.compile(r"^ocerz: particle trace pc=(0x[0-9a-f]+) insns=(\d+) calls=(\d+) returns=(\d+) "
                 r"jumps=(\d+) branches=(\d+) taken=(\d+) spans=(0x[0-9a-f]+) cut=([01])$", re.M)


def read_json(path):
    return json.loads(path.read_text())


def read_case(case, mode, baseline, artifacts, seconds):
    verified = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=seconds)
    if (case / "particle-trace-mode.txt").read_text().split() != [str(mode), "off"]:
        raise ValueError(f"Wrong particle compiler or cache mode in {case.name}")
    log = (case / "client.log").read_text()
    if (ACTIVATION in log) != bool(mode) or bool(ROW.search(log)) != (mode == 2):
        raise ValueError(f"Wrong compiler activation or diagnostic logging in {case.name}")
    window = verified["verified_gpu_window"]
    STAGE["gpu_ticks"](case, window)
    return verified, log


def emitted_region(log):
    rows = [(int(pc, 16), *(int(x) for x in other[:6]), int(other[6], 16), int(other[7]))
            for pc, *other in ROW.findall(log)]
    if not rows:
        raise ValueError("The region compiler has no emission witness")
    mask = 0
    counts = Counter()
    cross_entries = set()
    for pc, insns, calls, returns, jumps, branches, taken, spans, cut in rows:
        if not 0 < insns <= 256 or taken > branches or returns > calls or (spans & ~63):
            raise ValueError("The emitted region trace exceeds its admitted scope")
        mask |= spans
        counts["joined_calls"] += calls
        counts["guarded_returns"] += returns
        counts["joined_jumps"] += jumps
        counts["internal_conditionals"] += branches
        counts["preferred_taken_paths"] += taken
        counts["cuts_to_original"] += cut
        if spans & (spans - 1):
            cross_entries.add(pc)
    if mask != 63 or not cross_entries or not counts["joined_calls"] or not counts["internal_conditionals"]:
        raise ValueError("The raid diagnostic did not compile the full connected region")
    return {
        "emitted_traces": len(rows),
        "distinct_trace_entries": len({row[0] for row in rows}),
        "admitted_function_mask": hex(mask),
        "distinct_entries_with_multiple_function_spans": len(cross_entries),
        "maximum_guest_instructions_emitted_together": max(row[1] for row in rows),
        "assembly_shape_counts": counts,
    }


def verify_unit_checks(scratch):
    broad = {}
    for mode in (0, 1):
        run = (scratch / f"general-{mode}.log").read_text()
        checks = re.search(r"^test_m32: (\d+) checks, 0 failed$", run, re.M)
        if not checks:
            raise ValueError("The i386 runtime suite did not pass")
        broad[mode] = int(checks[1])
    focused = [scratch / f"focused-{mode}-{case}.log" for mode in (0, 1) for case in range(6)]
    focused += [scratch / f"focused-taken-{case}.log" for case in (0, 1, 3)]
    checks = [path.read_text() for path in focused]
    if any("FAIL" in run or not re.search(r"^  ok  .+", run, re.M) for run in checks):
        raise ValueError("A focused interpreter comparison failed")
    if "calls=2 returns=2" not in checks[6] or "taken=1" not in checks[12]:
        raise ValueError("The focused tests did not exercise nested and biased control flow")
    declined = (scratch / "focus-outside-region.log").read_text()
    if not re.search(r"^  ok  .+", declined, re.M) or ACTIVATION in declined or ROW.search(declined):
        raise ValueError("The opted-in run did not fall back outside its admitted region")
    return {"general_checks_per_mode": broad, "focused_interpreter_comparisons": len(checks) + 1}


def summarize(root, guest, diagnostic_only):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    reference = read_json(HERE / "results/raid-native-5k-bounds-inline-ab.json")
    region = read_json(HERE / "results/raid-native-5k-particle-region.json")
    scratch = root / "whole-region-5k"
    artifacts = read_json(scratch / "artifact-sha256.json")
    restored = read_json(scratch / "restored-runtime.json")
    expected = reference["restored_reference_artifact_sha256"]
    guest_sha = hashlib.sha256(guest.read_bytes()).hexdigest()
    if (restored != expected or artifacts["renderer_sha256"] != expected["renderer_sha256"]
            or guest_sha != region["i386_executable_sha256"]):
        raise ValueError("A measured trial changed the renderer or the restored signed reference")
    capture = root / "native-5k-particle-trace-compare"
    verification, log = read_case(capture, 2, baseline, artifacts, 25)
    result = {
        "i386_executable_sha256": guest_sha,
        "artifact_sha256": artifacts,
        "restored_reference_artifact_sha256": restored,
        "unit_validation": verify_unit_checks(scratch),
        "live_verified_fixture": verification,
        "live_emission": emitted_region(log),
    }
    if diagnostic_only:
        return result
    runs = []
    for index, mode in enumerate((0, 1, 1, 0), 1):
        case = root / f"native-5k-particle-trace-{index}-{mode}"
        verified, _ = read_case(case, mode, baseline, artifacts, 60)
        window = verified["verified_gpu_window"]
        runs.append({"mode": mode, "gpu_window": window, "world_readback_sha256": verified["world_readback_sha256"],
                     "verified_cast_rows": verified["verified_cast_rows"], "completed_outputs_per_10s": BINS(case, window)})
    return {
        **result,
        "runs_in_capture_order": runs,
        "medians_by_mode": {mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode)
                                   for metric in METRICS} for mode in (0, 1)},
        "absolute_control_repeat_spread": {
            metric: abs(runs[0]["gpu_window"][metric] - runs[3]["gpu_window"][metric]) for metric in METRICS
        },
        "paired_enabled_minus_disabled": [
            {metric: runs[candidate]["gpu_window"][metric] - runs[control]["gpu_window"][metric] for metric in METRICS}
            for control, candidate in ((0, 1), (3, 2))
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--diagnostic-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root, args.i386_executable, args.diagnostic_only), indent=2))
