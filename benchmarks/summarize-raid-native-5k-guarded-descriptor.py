"""Verify the existing guarded descriptor worker in a native 5K raid diagnostic."""

import argparse
import hashlib
import json
from pathlib import Path
from runpy import run_path


HERE = Path(__file__).resolve().parent
SNAPSHOT = run_path(str(HERE / "summarize-raid-word-snapshot.py"))
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify"]
FLAGS = {
    "OCERZ_M32_RAID_DESCRIPTOR": "1",
    "OCERZ_M32_RAID_DESCRIPTOR_WORKER": "1",
    "OCERZ_M32_RAID_GUARDED_WORD_SNAPSHOT": "1",
    "OCERZ_TCACHE": "off",
}


def summarize(case, guest_image):
    reference = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    profile = json.loads((HERE / "results/raid-native-5k-guest-profile.json").read_text())
    worker = json.loads((HERE / "results/raid-aarchx-guarded-word-snapshot-ab.json").read_text())
    digest = hashlib.sha256(guest_image.read_bytes()).hexdigest()
    if digest != worker["guest_image_sha256"]:
        raise ValueError("The original i386 guest differs from the checked worker image")
    original = SNAPSHOT["WORKER"]["EXPECTED"]
    decode = run_path(str(HERE / "summarize-raid-guest-native-stacks.py"))["guest_instructions"]
    actual = {pc: (opcode, operands.strip()) for pc, (opcode, operands) in decode(guest_image, original).items()}
    if actual != original:
        raise ValueError("Original dispatcher checkpoints or reader instructions differ")

    fixture = VERIFY(case, case / "graphics-settings.lua", measurement_seconds=25)
    artifact = fixture["artifact_sha256"]
    if (fixture["graphics"]["issues"] or fixture["graphics"]["actual"] != reference["graphics"]["actual"]
            or artifact["renderer_sha256"] != profile["artifact_sha256"]["renderer_sha256"]
            or any(artifact[key] != reference["artifact_sha256"][key]
                   for key in ("runtime_unsigned_sha256", "runtime_signed_sha256"))
            or json.loads((case / "mode-witness.json").read_text()) != FLAGS
            or (case / "pass-mode.txt").read_text().split() != ["2048", "1"]
            or (case / "render-end-mode.txt").read_text().split() != ["deferred", "0"]
            or (case / "color-only-msaa-mode.txt").read_text().split() != ["1", "0"]):
        raise ValueError("The descriptor diagnostic changed the session or active renderer policy")

    gate, scoped, total = SNAPSHOT["DESCRIPTOR"]["descriptor_counter_samples"](case, slots=32)
    summary = SNAPSHOT["capture_report"](scoped, 1)
    if (not gate["samples_inside_nominal_gpu_window"] or summary["worker"]["prefix_value_mismatches"]
            or any(reader["value_mismatches"] for reader in summary["readers"])):
        raise ValueError("The scoped descriptor values or timing witness differ from the original")
    summary["mean_producer_snapshot_ns_per_gpu_output"] = (
        summary["worker"]["producer_snapshot_elapsed_ns"] / gate["gpu_completions_between_counter_samples"]
    )
    return {"verified_fixture": fixture, "guest_image_sha256": digest, "verified_i386_instruction_count": len(original),
            "runtime_mode": FLAGS, "gate": gate, "counters_between_samples": summary,
            "whole_process_counters": SNAPSHOT["capture_report"](total, 1)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("guest_image", type=Path)
    options = parser.parse_args()
    print(json.dumps(summarize(options.capture, options.guest_image), indent=2))
