#!/usr/bin/env python3
"""Witness the anisotropy cap and scene-resolve handoff in a running client's environment.

usage: verify-anisotropy-env.py PID CAP HANDOFF
CAP is `unset` for the control arm or 1-16. The control must carry no WINEMETALGL_MAX_ANISOTROPY; a capped arm must
carry exactly one with the requested value. Prints `CAP HANDOFF` for anisotropy-mode.txt.
"""
import re
import subprocess
import sys

pid, cap, handoff = sys.argv[1:]
if cap != "unset" and not (cap.isdigit() and 1 <= int(cap) <= 16 and str(int(cap)) == cap):
    raise SystemExit(f"invalid requested cap {cap!r}")
row = subprocess.run(["ps", "eww", "-p", pid], check=True, capture_output=True, text=True).stdout
found = re.findall(r"\bWINEMETALGL_MAX_ANISOTROPY=([^\s]*)", row)
if found != ([] if cap == "unset" else [cap]):
    raise SystemExit(f"WINEMETALGL_MAX_ANISOTROPY in process {pid} is {found}, expected {cap}")
if re.findall(r"\bWINEMETALGL_SCENE_RESOLVE_HANDOFF=([^\s]*)", row) != [handoff]:
    raise SystemExit(f"WINEMETALGL_SCENE_RESOLVE_HANDOFF in process {pid} differs from {handoff}")
print(cap, handoff)
