"""Check pass-wide depth replay coverage, correctness and paired native 5K results."""

import argparse
from collections import Counter
import hashlib
from itertools import groupby
import json
from pathlib import Path
import re
from runpy import run_path
from statistics import median

HERE = Path(__file__).resolve().parent
REPLAY = run_path(str(HERE / "summarize-raid-native-5k-replay-prefixes.py"))
ARB = run_path(str(HERE / "summarize-raid-native-5k-arb-textures.py"))
POST = run_path(str(HERE / "summarize-raid-native-5k-early-depth.py"))["read_post_window_gpu"]
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
METRICS = ("average_completed_fps", "p99_gpu_completion_gap_ns")
LOG_ROW = re.compile(
    r"^winemetalgl: pass visibility groups=(\d+) occluders=(\d+) blended=(\d+) unrestorable=(\d+)$", re.M
)
WORLD = "native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1"
TEST = "arb_pass_visibility_preserves_blended_depth_and_msaa_color"
STENCIL_KEEP = "Always, fail=Keep, zFail=Keep, pass=Keep"


def read_json(path):
    return json.loads(path.read_text())


def snapshot(case, session, archived):
    main = archived["main_encoder"]
    if main["first_draw"] != 0:
        raise ValueError("The archived main pass no longer starts the captured output")
    return REPLAY["snapshot_draw_states"](case, session, main["draws"])


def read_archive(case, states, archived):
    path = case / "client.log"
    stream, sequence, _, labels = REPLAY["CAPTURE"]["read_capture_log"](path)
    log = path.read_text().split("WMGL_CAPTURE begin", 1)[1].split("WMGL_CAPTURE end", 1)[0]
    observations = [tuple(map(int, fields)) for fields in ARB["ALPHA"].findall(log)]
    main = archived["main_encoder"]
    draws = states["draws"]
    if (main["first_draw"] != 0 or len(observations) != len(labels)
            or [draw["draw"] for draw in draws] != list(range(main["draws"]))
            or [draw["shader_label"] for draw in draws] != labels[:main["draws"]]):
        raise ValueError("The OpenGL and Metal audit streams do not cover the same ordered draws")

    roles = []
    for draw, (serial, alpha, comparison, write, blend) in zip(draws, observations):
        pipeline = states["pipelines"][draw["pipeline"]]
        depth = states["depth"][draw["depth_state"]]
        color = pipeline["colorAttachments"]
        metal_blend = re.search(r"blendEnabled:[ \t]*(yes|no)", color)[1] == "yes"
        fields = dict(re.findall(r"^\s+(\w+):[ \t]*(\w*)$", color, re.M))
        if (pipeline["sampleCount"] != "4" or pipeline["depth"] != "Depth32Float_Stencil8"
                or color.count("format:") != 1 or fields.get("format") != "RGBA8Unorm"
                or depth["depthCompareFunction"] != "LessEqual"
                or depth["frontFaceStencil"] != STENCIL_KEEP or depth["backFaceStencil"] != STENCIL_KEEP
                or bool(blend) != metal_blend or bool(write) != (depth["depthWriteEnabled"] == "yes")):
            raise ValueError(f"Unexpected effective depth, coverage or blend state at draw {draw['draw']}")
        independent = (
            fields.get("dstRGB") == fields.get("dstAlpha") == "Zero"
            and fields.get("opRGB") == fields.get("opAlpha") == "Add"
            and {fields.get("srcRGB"), fields.get("srcAlpha")}
            <= {"Zero", "One", "SourceAlpha", "OneMinusSourceAlpha"}
        )
        program = archived["programs"].get(str(serial))
        if not write:
            role = "read_only_blended" if blend else "read_only"
        elif fields.get("writeMask") != "RGBA" or (blend and not independent):
            role = "color_dependent_depth_write"
        elif blend:
            role = "color_independent_blended_depth_write"
        elif (program and not (program["kill"] or program["writes_depth"])
              and program["color_mask"] == 1 and (not alpha or comparison == 519)):
            role = "possible_depth_replay"
        else:
            role = "full_replacement_preserve_original_coverage"
        roles.append(role)

    spans = []
    for barrier, run in groupby(enumerate(roles), key=lambda item: item[1] == "color_dependent_depth_write"):
        span = list(run)
        if barrier:
            continue
        occluders = [index for index, role in span if role == "possible_depth_replay"]
        if not occluders:
            continue
        end = occluders[-1]
        blends = [index for index, role in span if role == "read_only_blended" and index < end]
        spans.append({
            "first_draw": span[0][0], "last_possible_occluder": end,
            "possible_occluders": len(occluders), "read_only_blended_draws_crossed": len(blends),
            "first_crossed_blended_draw": blends[0] if blends else None,
            "possible_occluders_after_first_crossed_draw": sum(index > blends[0] for index in occluders) if blends else 0,
            "possible_replayed_vertex_references_after_first_crossed_draw": sum(
                int(draws[index]["geometry"]) for index in occluders if blends and index > blends[0]
            ),
        })
    last = max(index for index, role in enumerate(roles) if role == "possible_depth_replay")
    return {
        "completed_stream": stream, "completed_sequence": sequence,
        "main_draws": len(draws), "pipeline_states": len(states["pipelines"]),
        "depth_stencil_states": len(states["depth"]), "draw_roles": Counter(roles),
        "candidate_spans_before_runtime_checks": spans,
        "draw_roles_after_last_possible_occluder": Counter(roles[last + 1:]),
        "read_only_blended_arb_draws_after_last_possible_occluder": Counter(
            serial for index, (serial, *_state) in enumerate(observations[:len(roles)])
            if index > last and serial and roles[index] == "read_only_blended"
        ),
    }


def replay_counts(text):
    rows = [tuple(map(int, match)) for match in LOG_ROW.findall(text)]
    if any(min(occluders, blended) < 8 * groups for groups, occluders, blended, _ in rows):
        raise ValueError("Reported replay groups fall below the active trial thresholds")
    applied = [row for row in rows if row[0]]
    return {
        "encoders_with_replay": len(applied),
        "groups": sum(row[0] for row in applied),
        "replayed_depth_draws": sum(row[1] for row in applied),
        "crossed_blended_draws": sum(row[2] for row in applied),
        "skips_for_unrestorable_state": sum(row[3] for row in rows),
        "median_depth_draws_per_replay_encoder": median(row[1] for row in applied) if applied else 0,
        "median_blended_draws_crossed_per_replay_encoder": median(row[2] for row in applied) if applied else 0,
    }


def renderer_tests(scratch):
    validation = {}
    for mode in (0, 1):
        full = (scratch / f"gpu-tests-{mode}.log").read_text()
        focused = (scratch / f"focused-{mode}.log").read_text()
        total = re.search(r"^(\d+) tests, 0 failed checks$", full, re.M)
        color = re.search(r"^Pass visibility RGBA FNV-1a ([0-9a-f]{16}) ([0-9a-f]{16})$", focused, re.M)
        if (not total or not color or f"PASS {TEST}" not in full or f"PASS {TEST}" not in focused
                or "1 tests, 0 failed checks" not in focused):
            raise ValueError(f"The renderer correctness tests failed in mode {mode}")
        validation[mode] = {"passed": int(total[1]), "complete_rgba_hashes": color.groups(),
                            "focused_replay": replay_counts(focused)}
    a, b = validation.values()
    if (a["passed"] != b["passed"] or a["complete_rgba_hashes"] != b["complete_rgba_hashes"]
            or a["focused_replay"]["groups"] or b["focused_replay"]["groups"] != 1
            or b["focused_replay"]["replayed_depth_draws"] != 13
            or b["focused_replay"]["crossed_blended_draws"] != 54):
        raise ValueError("The active replay did not preserve the focused output or honor its barrier")
    return validation


def verify_case(case, baseline, artifacts, mode, log, duration):
    fixture = VERIFY(case, baseline, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=duration)
    if (case / "pass-visibility-mode.txt").read_text().split() != [str(mode), str(log)]:
        raise ValueError(f"The expected live mode differs in {case.name}")
    client = (case / "client.log").read_text()
    if "opaque depth pipeline unavailable" in client or (not log and LOG_ROW.search(client)):
        raise ValueError(f"Unexpected pipeline failure or logging in {case.name}")
    result = {"mode": mode, "gpu_window": fixture["verified_gpu_window"],
              "verified_cast_rows": fixture["verified_cast_rows"], "world_readback_sha256": fixture["world_readback_sha256"]}
    if log:
        counts = replay_counts(client.partition(WORLD)[2])
        if counts["encoders_with_replay"] < 100 or counts["crossed_blended_draws"] < 5000:
            raise ValueError("The verified full-raid launch did not exercise pass-wide replay")
        result["replay_after_raid_viewport_witness"] = counts
    return result


def summarize(root, archived, legacy_pid, diagnostic_only):
    baseline = read_json(HERE / "results/raid-native-5k-max-baseline.json")
    scratch = root / "pass-visibility-5k"
    artifacts = read_json(scratch / "artifact-sha256.json")
    artifact_sha = hashlib.sha256((scratch / "build/libwinemetalgl.dylib").read_bytes()).hexdigest()
    if (artifact_sha != artifacts["renderer_sha256"]
            or any(artifacts[key] != baseline["artifact_sha256"][key]
                   for key in ("runtime_signed_sha256", "runtime_unsigned_sha256"))):
        raise ValueError("The benchmark used an unexpected renderer build or runtime")
    result = {
        "viewport": baseline["viewport"], "multisample_count": baseline["multisample_count"],
        "verified_graphics": baseline["graphics"]["actual"], "artifact_sha256": artifacts,
        "archived_pass_coverage": read_archive(root / "native-5k-arb-alpha-audit", read_json(scratch / "draw-states.json"), archived),
        "correctness": renderer_tests(scratch),
        "diagnostic_run": verify_case(root / "native-5k-pass-visibility-5k-diagnostic", baseline, artifacts, 1, 1, 25),
    }
    if diagnostic_only:
        return result
    modes = (0, 1, 1, 0)
    cases = [root / f"native-5k-pass-visibility-5k-{index}-{mode}" for index, mode in enumerate(modes, 1)]
    runs = [verify_case(case, baseline, artifacts, mode, 0, 60) for case, mode in zip(cases, modes)]
    result.update({
        "runs_in_capture_order": runs,
        "medians_by_mode": {
            mode: {metric: median(run["gpu_window"][metric] for run in runs if run["mode"] == mode) for metric in METRICS}
            for mode in (0, 1)
        },
        "absolute_control_repeat_spread": {
            metric: abs(runs[0]["gpu_window"][metric] - runs[3]["gpu_window"][metric]) for metric in METRICS
        },
        "paired_enabled_minus_disabled": [
            {metric: runs[b]["gpu_window"][metric] - runs[a]["gpu_window"][metric] for metric in METRICS}
            for a, b in ((0, 1), (3, 2))
        ],
    })
    if legacy_pid is not None:
        result["post_window_gpu_profiles"] = {
            run["mode"]: POST(case, run["gpu_window"], legacy_pid) for run, case in zip(runs[2:], cases[2:])
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    parser.add_argument("--snapshot-session", type=int)
    parser.add_argument("--diagnostic-only", action="store_true")
    parser.add_argument("--legacy-pid", type=int)
    args = parser.parse_args()
    archived = read_json(HERE / "results/raid-native-5k-arb-textures.json")
    report = (snapshot(args.capture_root / "native-5k-arb-alpha-audit", args.snapshot_session, archived)
              if args.snapshot_session is not None
              else summarize(args.capture_root, archived, args.legacy_pid, args.diagnostic_only))
    print(json.dumps(report, indent=2))
