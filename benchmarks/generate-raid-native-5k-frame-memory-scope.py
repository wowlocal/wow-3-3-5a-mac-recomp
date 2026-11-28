"""Choose i386 instruction sites from verified preparation ancestry in the native 5K raid."""

import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import struct
import subprocess

HERE = Path(__file__).resolve().parent
FRAME = run_path(str(HERE / "summarize-raid-native-5k-frame-preparation.py"))
GUEST = FRAME["GUEST"]
INSTRUCTION_START = re.compile(r"^\s*([a-f0-9]+):\t[0-9a-f ]+\t[\w.]")


def combine(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def positions(binary, ranges):
    starts = [first for first, _ in ranges]
    cmd = ["xcrun", "llvm-objdump", "--arch=i386", "-d", str(binary)]
    pcs = set()
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as process:
        in_text = False
        for line in process.stdout:
            if line.startswith("(") and " section" in line:
                in_text = line.strip() == "(__TEXT,__text) section"
            match = INSTRUCTION_START.match(line) if in_text else None
            if match:
                pc = int(match[1], 16)
                region = bisect_right(starts, pc) - 1
                if region >= 0 and pc < ranges[region][1]:
                    pcs.add(pc)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, cmd)
    if not 0 < len(pcs) < 262144:
        raise ValueError("The probe requires a bounded scope of decoded instructions")
    return sorted(pcs)


def scope(root, binary):
    baseline = FRAME["load"](HERE / "results/raid-native-5k-guest-profile.json")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != baseline["guest_image_sha256"]:
        raise ValueError("The scope was measured using a different i386 guest image")
    captures, _ = FRAME["verified_captures"](root, baseline)
    fresh = [row for name, _, samples, _ in captures if name.startswith("native-5k-frame-preparation-profile-")
             for row in samples if row.leaf]
    ranges = GUEST["read_unwind_ranges"](binary)
    lookup = FRAME["entry_at"](ranges)
    end_of = dict(ranges)
    sites = GUEST["find_i386_call_sites"](binary, {ip for row in fresh for ip in row.returns})
    selected = set()
    sample_weights = Counter()
    for sample in fresh:
        covered = [sample.leaf]
        for ip in sample.returns:
            if ip not in sites:
                break
            covered.append(sites[ip])
        entries = [lookup(pc) for pc in covered]
        if FRAME["PARENT"] not in entries:
            continue
        sample_weights[sample.leaf] += sample.weight
        for pc, entry in zip(covered, entries):
            if entry is not None:
                selected.add((entry, end_of[entry]))
            elif pc < 0x1120000:
                # A sampled page can include an original function that lacks
                # unwind metadata. The final table is intersected with __text.
                first = pc & ~4095
                selected.add((first, first + 4096))
            if entry == FRAME["PARENT"]:
                break
    selected = combine(selected)
    pcs = positions(binary, selected)
    point_set = set(pcs)
    return pcs, {
        "instructions": len(pcs), "region_count": len(selected),
        "sampled_parent_cpu_usec": sum(sample_weights.values()),
        "sampled_cpu_usec_with_scope": sum(weight for pc, weight in sample_weights.items() if pc in point_set),
        "weighted_samples_by_leaf": len(sample_weights),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("i386_executable", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    pcs, report = scope(args.capture_root, args.i386_executable)
    artifact = args.output or args.capture_root / "frame-dependencies-5k"
    artifact.mkdir(exist_ok=True)
    (artifact / "scope-pcs.bin").write_bytes(struct.pack(f"<{len(pcs)}I", *pcs))
    (artifact / "scope.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
