#!/usr/bin/env python3
"""Offline stand-in for `/usr/bin/open` and the client in dry runs of the anisotropy A/B launcher.

`launch LOGS LIBRARY OPEN_ARGS...` reads the exact argument list that launch.zsh would pass to `open`. It saves the
launch plan without the stdin path, then starts `serve` detached with only the `--env` values as its environment, as
LaunchServices does for `open --env`. The served process holds the renderer library open so the existing `lsof`
mapping check sees it. It writes one six-field GPU log row with its PID, the field run-case.zsh reads, and waits to
be stopped. It never reads the stdin path, signs in or touches the game or realm.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def launch(logs, library, args):
    env, plan, app, i = {}, {"flags": []}, None, 0
    while i < len(args):
        arg = args[i]
        if arg == "--env":
            key, _, value = args[i + 1].partition("=")
            if not key or key in env:
                raise SystemExit(f"duplicate or empty --env {key!r}")
            env[key] = value
            i += 2
        elif arg in ("--stdin", "--stdout", "--stderr"):
            plan[arg[2:]] = None if arg == "--stdin" else args[i + 1]
            i += 2
        elif arg == "--args":
            plan["client_args"] = args[i + 1:]
            break
        elif arg.startswith("-"):
            plan["flags"].append(arg)
            i += 1
        else:
            app = arg
            i += 1
    if app is None or "client_args" not in plan or not plan.get("stdout") or not plan.get("stderr"):
        raise SystemExit("unexpected open argument layout")
    plan.update(app=app, env=env, library=library)
    (Path(logs) / "dry-launch-plan.json").write_text(json.dumps(plan, indent=1, sort_keys=True) + "\n")
    with open(plan["stdout"], "ab") as out, open(plan["stderr"], "ab") as err:
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "serve", logs, library],
                         env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
                         close_fds=True)


def serve(logs, library):
    held = open(library, "rb")
    with open(Path(logs) / "gpu.ns", "a") as gpu:
        gpu.write(f"{os.getpid()} 0 0 0 0 0\n")
    print("stub client holding", held.name, flush=True)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        time.sleep(1)


if __name__ == "__main__":
    if sys.argv[1] == "launch":
        launch(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1] == "serve":
        serve(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit("usage: stub-client.py launch LOGS LIBRARY OPEN_ARGS... | serve LOGS LIBRARY")
