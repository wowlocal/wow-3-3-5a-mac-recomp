"""Compare guarded AArchX descriptor work against the native 5K reference."""

import argparse
import json
from pathlib import Path
from runpy import run_path
from statistics import median


HERE = Path(__file__).resolve().parent
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
FPS, P99 = "average_completed_fps", "p99_gpu_completion_gap_ns"


def completion_bins(case, window):
    pid, stream = window["pid"], window["stream"]
    first, last = window["first_sequence"], window["last_sequence"]
    dimensions = 5120 << 32 | 2880
    selected = []
    for tokens in LIFE["rows"](case / "gpu.ns", 6):
        process, source, sequence, tick, draws, size = map(int, tokens)
        if (process, source) == (pid, stream) and first <= sequence <= last:
            if size != dimensions or draws <= 0:
                raise ValueError("A recorded output did not contain the full 5K raid")
            selected.append((sequence, tick))
    if [i for i, _ in selected] != list(range(first, last + 1)) or len(selected) != window["verified_completed_renders"]:
        raise ValueError("The matched output timestamps differ from the verified window")
    origin = selected[0][1]
    bins = [0] * 6
    for _, tick in selected:
        index = (tick - origin) // 10_000_000_000
        if not 0 <= index < len(bins):
            raise ValueError("The verified outputs exceed the six diagnostic time bins")
        bins[index] += 1
    return bins


def summarize(root):
    baseline = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    pilot = json.loads((HERE / "results/raid-native-5k-guarded-descriptor.json").read_text())
    artifacts = json.loads((root / "guarded-descriptor-5k/ab-artifacts.json").read_text())
    if (artifacts != pilot["verified_fixture"]["artifact_sha256"]
            or any(artifacts[k] != baseline["artifact_sha256"][k] for k in ("runtime_unsigned_sha256", "runtime_signed_sha256"))):
        raise ValueError("The benchmark did not use the same signed runtime and renderer as the worker pilot")

    runs = []
    for index, mode in enumerate((0, 1, 1, 0), 1):
        case = root / f"native-5k-guarded-descriptor-{index}-{mode}"
        validated = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0,
                           measurement_seconds=60)
        if (case / "descriptor-mode.txt").read_text().split() != [str(mode), "0"]:
            raise ValueError("The worker mode or diagnostic log scope differs")
        window = validated["verified_gpu_window"]
        runs.append({
            "mode": mode, "gpu_window": window, "verified_cast_rows": validated["verified_cast_rows"],
            "world_readback_sha256": validated["world_readback_sha256"],
            "completed_outputs_per_10s_from_first_output": completion_bins(case, window),
        })
    return {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_settings": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "guest_image_sha256": pilot["guest_image_sha256"],
        "witnessed_worker_fraction_of_read_sites": pilot["counters_between_samples"]["worker_fraction_of_original_read_sites"],
        "runs_in_capture_order": runs,
        "medians_by_mode": {
            mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode)
                   for metric in (FPS, P99)}
            for mode in (0, 1)
        },
        "paired_enabled_minus_disabled": [
            {metric: runs[candidate]["gpu_window"][metric] - runs[control]["gpu_window"][metric]
             for metric in (FPS, P99)}
            for control, candidate in ((0, 1), (3, 2))
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root), indent=2))
