"""Verify that the live texture handoff ran, then compare paired 5K raid windows."""

import argparse
from bisect import bisect_right
import json
from pathlib import Path
import re
from runpy import run_path


HERE = Path(__file__).resolve().parent
TRACE = run_path(str(HERE / "analyze-native-5k-resolve-copy.py"))
LIFE, LOAD = TRACE["LIFE"], TRACE["LOAD"]
HIT = re.compile(r"^WMGL_SCENE_RESOLVE_HANDOFF (\d+)$", re.M)


def read_case(case, mode, audited):
    fixture = LOAD(case / "verified-fixture.json")
    window = fixture["verified_gpu_window"]
    if (window["window_size"] != [5120, 2880] or fixture["multisample_count"] != 4
            or fixture["verified_cast_rows"] != 26 or fixture["graphics"]["issues"] or window["missing_sequences"]
            or (case / "resolve-handoff-mode.txt").read_text().split() != [str(mode), str(audited)]
            or (case / "pass-mode.txt").read_text().split() != ["2048", str(audited)]
            or (case / "deferred-swap-mode.txt").read_text().split() != ["0", str(audited)]
            or LOAD(case / "legacy.json") != {"legacy_paused": True, "legacy_completed_frames_during_launch": 0}
            or window["measurement_duration_ns"] != (25 if audited else 60) * 1_000_000_000):
        raise ValueError(f"The live native handoff experiment has a different fixture in {case.name}")
    return fixture


def verify_activation(case):
    fixture = read_case(case, 1, 1)
    window = fixture["verified_gpu_window"]
    by_end, _ = LIFE["render_submissions"](case / "submissions.ns", window["pid"])
    frames, _ = LIFE["read_frames"](case, window, by_end, False)
    hits = sorted(map(int, HIT.findall((case / "client.log").read_text())))
    fallbacks = sorted(int(serial) for kind, _, serial, *_ in LIFE["rows"](case / "scene-copy.tsv", 6) if kind == "copy")
    counts = []
    fallback_count = 0
    for previous, current in zip(frames, frames[1:]):
        first, last = previous.final.serial, current.final.serial
        counts.append(bisect_right(hits, last) - bisect_right(hits, first))
        fallback_count += bisect_right(fallbacks, last) - bisect_right(fallbacks, first)
    if not counts or sum(count == 1 for count in counts) < len(counts) * 0.99:
        raise ValueError("The handoff did not replace the original copy across the live raid")
    return {"verified_fixture": fixture, "verified_output_gaps": len(counts),
            "output_gaps_with_one_handoff": sum(count == 1 for count in counts),
            "full_native_copy_fallbacks": fallback_count}


def summarize_cases(root):
    activation = verify_activation(root / "native-5k-resolve-handoff-audit")
    modes = (0, 1, 1, 0)
    timed = []
    for index, mode in enumerate(modes, 1):
        case = root / f"native-5k-resolve-handoff-{index}-{mode}"
        fixture = read_case(case, mode, 0)
        if (fixture["artifact_sha256"] != activation["verified_fixture"]["artifact_sha256"]
                or fixture["graphics"]["actual"] != activation["verified_fixture"]["graphics"]["actual"]
                or (case / "scene-copy.tsv").exists() or HIT.search((case / "client.log").read_text())):
            raise ValueError("A timed launch changed graphics, code or diagnostic logging")
        timed.append(fixture)
    windows = [fixture["verified_gpu_window"] for fixture in timed]
    metrics = ("average_completed_fps", "p99_gpu_completion_gap_ns")
    changes = [dict((key, windows[candidate][key] - windows[control][key]) for key in metrics)
               for control, candidate in ((0, 1), (3, 2))]
    repeat = {key: abs(windows[3][key] - windows[0][key]) for key in metrics}
    return {"live_activation": activation, "paired_launch_order": list(modes),
            "independent_gpu_windows": timed, "paired_changes": changes, "control_repeat_spread": repeat}


def gpu_tests(folder):
    focused = []
    for mode in (0, 1):
        text = (folder / f"fixture-{mode}.log").read_text()
        log = (folder / f"fixture-{mode}.tsv").read_text()
        tests = (folder / f"gpu-tests-{mode}.log").read_text()
        if ("PASS gpu_native_scene_resolve_handoff_preserves_both_storage_owners" not in text
                or "Metal API Validation Enabled" not in text or "1 tests, 0 failed checks" not in text):
            raise ValueError("The multiframe copy, handoff and fallback fixture failed")
        hits = HIT.findall(text)
        if len(hits) != mode * 2 or len(re.findall(r"^copy ", log, re.M)) != (1 - mode) * 2:
            raise ValueError("The native GL test did not exercise its expected physical path")
        total = re.search(r"^(\d+) tests, 0 failed checks$", tests, re.M)
        if not total:
            raise ValueError("The general GPU suite failed")
        focused.append({"mode": mode, "full_handoffs": len(hits), "gpu_tests_passed": int(total[1]),
                        "metal_api_validation_focused": True})
    return focused


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("fixture_logs", type=Path)
    parser.add_argument("copy_trace_report", type=Path)
    args = parser.parse_args()
    print(json.dumps({"original_copy_traces": LOAD(args.copy_trace_report)["captures"],
                      "gl_validation": gpu_tests(args.fixture_logs),
                      "live_handoff": summarize_cases(args.capture_root)}, indent=2))
