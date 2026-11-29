#!/usr/bin/env python3
"""Run the native 5K anisotropy-cap A/B: four warmed windows with the cap unset, 8, 8, unset.

usage: OCERZ_NATIVE_5K_ROOT=PRIVATE_5K_ROOT run-ab.py CAPTURE_ROOT LIBRARY [--dry-run]

Both arms use the same trial renderer (patches/winemetalgl-anisotropy-cap-trial.patch) with the copy-free
scene-resolve handoff. The live mode needs a coordinated window with no other client on the shared realm and uses
the original signed 5K runtime and client copy. It records the earlier FPS client's state around each window and
never signals it, so its GPU work can overlap a live window. --dry-run uses stub-client.py instead of the client:
it never reads credentials, opens the game or contacts the realm, and checks every launch environment witness.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from runpy import run_path

SHARED = Path(os.environ["OCERZ_NATIVE_5K_ROOT"]).resolve(strict=True)  # private native 5K raid root
APP = SHARED / "Client/Wrath Native 5K Prefetch.app"
FORBIDDEN = (Path.home() / ".codex", SHARED)
ORDER = ("unset", "8", "8", "unset")
WITNESSES = {
    "anisotropy-mode.txt": lambda cap: [cap, "1"],
    "resolve-handoff-mode.txt": lambda cap: ["1", "0"],
    "scene-prefetch-mode.txt": lambda cap: ["0", "0"],
    "pass-mode.txt": lambda cap: ["2048", "0"],
    "render-end-mode.txt": lambda cap: ["deferred", "0"],
    "color-only-msaa-mode.txt": lambda cap: ["1", "0"],
    "deferred-swap-mode.txt": lambda cap: ["0", "0"],
}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def legacy_state():
    """The earlier FPS client, recorded only; this script never signals it."""
    rows = subprocess.run(["/bin/ps", "-ax", "-o", "pid=,state=,pcpu=,comm="], capture_output=True, text=True,
                          check=True).stdout
    return [row.split(None, 3) for row in rows.splitlines() if "Wrath Trial.app/Contents/MacOS/ocerz" in row]


def main():
    root, library = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True)
    dry = sys.argv[3:] == ["--dry-run"]
    if sys.argv[3:] not in ([], ["--dry-run"]):
        raise SystemExit(__doc__)
    if any(root.is_relative_to(path.resolve()) for path in FORBIDDEN):
        raise SystemExit("Keep A/B captures outside the shared 5K root and other worktrees")
    repo = Path(__file__).resolve().parents[2]
    work = Path(__file__).resolve().parent
    artifacts = {"renderer_sha256": sha(library)}
    if not dry:
        artifacts["runtime_signed_sha256"] = sha(APP / "Contents/MacOS/ocerz")
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(APP)], check=True)
        verify = run_path(str(repo / "benchmarks/verify-raid-native-5k.py"))["verify_renderer_mode"]
        baseline = json.loads((repo / "benchmarks/results/raid-native-5k-max-baseline.json").read_text())
    root.mkdir(parents=True, exist_ok=True)
    seconds = 4 if dry else 60
    for index, cap in enumerate(ORDER, 1):
        subprocess.run([sys.executable, str(repo / "benchmarks/check-isolated-raid-processes.py"), str(APP.parent)],
                       check=True)
        case = root / f"native-5k-anisotropy-cap-{index}-{cap}"
        case.mkdir()
        before = legacy_state()
        command = ["zsh", str(work / "launch-case.zsh"), str(case), str(seconds), str(78 + seconds), cap]
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin", "HOME": str(Path.home()),
               "USER": Path.home().name, "TMPDIR": "/tmp", "OCERZ_ANISOTROPY_LIBRARY": str(library), "OCERZ_NATIVE_5K_ROOT": str(SHARED),
               "OCERZ_AB_DRY_RUN": "1" if dry else "0"}
        with (case / "run.log").open("wb") as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=60 if dry else 240,
                           env=env)
        if sha(library) != artifacts["renderer_sha256"]:
            raise RuntimeError("The trial renderer changed during the A/B")
        for name, expected in WITNESSES.items():
            found = (case / name).read_text().split()
            if found != expected(cap):
                raise RuntimeError(f"{case.name}/{name} is {found}, expected {expected(cap)}")
        (case / "artifact-sha256.json").write_text(json.dumps(artifacts) + "\n")
        (case / "legacy.json").write_text(json.dumps({"signalled": False, "before": before, "after": legacy_state()}) + "\n")
        if dry:
            plan = json.loads((case / "dry-launch-plan.json").read_text())
            print(case.name, "dry", plan["env"].get("WINEMETALGL_MAX_ANISOTROPY", "unset"),
                  plan["env"]["WINEMETALGL_SCENE_RESOLVE_HANDOFF"], flush=True)
            continue
        fixture = verify(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=seconds)
        (case / "verified-fixture.json").write_text(json.dumps(fixture, indent=2) + "\n")
        window = fixture["verified_gpu_window"]
        print(case.name, window["verified_completed_renders"], round(window["average_completed_fps"], 3),
              round(window["p99_gpu_completion_gap_ns"] / 1e6, 3), flush=True)


if __name__ == "__main__":
    main()
