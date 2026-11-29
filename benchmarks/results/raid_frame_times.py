#!/usr/bin/env python3
"""Measure a previously witnessed in-world interval using the two WineMetalGL clocks."""
import argparse
import json
from math import ceil
from pathlib import Path
from statistics import median


def records(path, pid):
    with path.open() as stream:
        for line in stream:
            if not line.endswith("\n"):
                break
            process, surface, seq, x, y, z = map(int, line.split())
            if process == pid:
                yield surface, seq, x, y, z


def summarize(root, pid, begin, end):
    # Metal GPUEndTime converted to ns and CLOCK_UPTIME_RAW share the boot-time epoch.
    dimensions = 5120 << 32 | 2880
    rows = list(records(root / "gpu.ns", pid))
    window = [row for row in rows if begin <= row[2] <= end]
    if any(row[4] != dimensions for row in window):
        raise ValueError("drawable dimensions changed during the measurement")
    gpu = [row[:4] for row in window]
    if end <= begin or len(gpu) < 2 or len({row[0] for row in gpu}) != 1:
        raise ValueError("expected a unique native render stream in the measurement interval")
    gpu.sort(key=lambda r: r[1])
    surface, first, last = gpu[0][0], gpu[0][1], gpu[-1][1]
    if not (any(s == surface and stamp < begin for s, _, stamp, _, _ in rows)
            and any(s == surface and stamp > end for s, _, stamp, _, _ in rows)):
        raise ValueError("the completion log does not span both ends of the requested window")
    cpu = [(seq, thread, wall, clock) for s, seq, thread, wall, clock in records(root / "cpu.ns", pid)
           if s == surface and first <= seq <= last]
    cpu.sort()
    expected = list(range(first, last + 1))
    if [r[1] for r in gpu] != expected or [r[0] for r in cpu] != expected:
        raise ValueError("missing or repeated CPU/GPU frame ID")
    if len({r[1] for r in cpu}) != 1 or cpu[0][1] == 0 or min(r[3] for r in gpu) < 600:
        raise ValueError("unverified rendering thread or low-draw scene")
    for a, b, prev, cur in zip(cpu, cpu[1:], gpu, gpu[1:]):
        if not (a[2] < b[2] <= cur[2] and a[3] < b[3] and prev[2] < cur[2]):
            raise ValueError("out-of-order timestamps")
    def gaps(values):
        ms = sorted((b - a) / 1e6 for a, b in zip(values, values[1:]))
        return dict(median=median(ms), p99=ms[ceil(.99 * len(ms)) - 1])
    elapsed = (gpu[-1][2] - gpu[0][2]) / 1e9
    return dict(pid=pid, surface=surface, thread=cpu[0][1], sequence=[first, last],
                gpu_completions=len(gpu), intervals=len(cpu)-1, elapsed_s=elapsed,
                fps=(len(gpu)-1)/elapsed, thread_cpu_ms=gaps([r[3] for r in cpu]),
                swap_wall_ms=gaps([r[2] for r in cpu]), gpu_completion_gap_ms=gaps([r[2] for r in gpu]),
                draws_range=[min(r[3] for r in gpu), max(r[3] for r in gpu)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("pid", type=int)
    parser.add_argument("begin_ns", type=int)
    parser.add_argument("end_ns", type=int)
    args = parser.parse_args()
    print(json.dumps(summarize(args.run_dir, args.pid, args.begin_ns, args.end_ns), indent=2))
