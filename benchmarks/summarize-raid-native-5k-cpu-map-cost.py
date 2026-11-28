"""Attribute native 5K CPU samples and verify the mapped-buffer copy counters."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from runpy import run_path


HERE = Path(__file__).resolve().parent
PROFILE = run_path(str(HERE / "summarize-raid-native-5k-profile.py"))
CPU = PROFILE["CPU"]
VERIFY = run_path(str(HERE / "verify-raid-native-5k.py"))["verify_renderer_mode"]
LIFE = run_path(str(HERE / "summarize-raid-frame-tail.py"))
TARGETS = ("array_bytes", "element_bytes", "pack_bytes", "unpack_bytes", "other_bytes")
MAP_FLAGS = {
    "OCERZ_M32_GL_MAP_STATS": "1",
    "OCERZ_M32_REUSE_GL_SHADOW_STORAGE": "1",
    "OCERZ_WMGL_GUEST_STORAGE": "1",
}
NATIVE_IMAGES = {"ocerz", "libwinemetalgl.dylib"}
INCLUSIVE = {
    "gl_draw_range_elements": ("e_glDrawRangeElementsEXT(",),
    "renderer_draw_issue": ("wmgl::DrawState::issue(",),
    "renderer_draw_prepare": ("wmgl::DrawState::prepare(",),
    "renderer_uniform_binding": ("wmgl::DrawState::bindUniforms(",),
    "runtime_gl_map_buffer": ("sp_glMapBuffer",),
    "runtime_gl_unmap_buffer": ("sp_glUnmapBuffer",),
}


def native_cpu_weights(path, pid):
    output = PROFILE["cpu_profile"](path, pid)
    running_ns = output["main_sample_weight_ns_by_state"]["Running"]
    columns = {"thread", "thread-state", "weight", "stack"}
    inclusive = Counter()
    copies = Counter()
    samples = 0
    for row in CPU["read_table"](path, "time-profile", columns):
        if not CPU["is_main_thread"](row["thread"][0], pid) or row["thread-state"][1] != "Running" or not row["stack"]:
            continue
        frames = row["stack"]
        weight = int(row["weight"][1])
        names = {name for _, name, image in frames if image in NATIVE_IMAGES and name}
        samples += 1
        for label, patterns in INCLUSIVE.items():
            if any(pattern in name for pattern in patterns for name in names):
                inclusive[label] += weight
        if any(op in (frames[0][1] or "") for op in ("memcpy", "memmove")):
            owner = next(((image, name) for _, name, image in frames[1:] if image in NATIVE_IMAGES and name),
                         ("unattributed", "unresolved"))
            copies[owner] += weight
    if not running_ns or not samples or not copies:
        raise ValueError("No attributable main-thread CPU activity or copy samples")
    output["highest_weight_main_running_leaves"] = [row for row in output["highest_weight_main_running_leaves"] if row["image"] != "Unattributed"]
    output["main_thread_cpu_samples_with_stack"] = samples
    output["sampled_inclusive_calls"] = {
        label: {"weight_ns": inclusive[label], "share": inclusive[label] / running_ns}
        for label in INCLUSIVE
    }
    output["copy_leaf_weight_ns"] = sum(copies.values())
    output["copy_leaf_weight_by_closest_runtime_or_renderer_caller"] = [
        {"image": image, "symbol": name, "weight_ns": weight}
        for (image, name), weight in copies.most_common()
    ]
    return output


def verified_gpu_ticks(case, window):
    return [tick for pid, stream, sequence, tick, _, _ in
            (tuple(map(int, fields)) for fields in LIFE["rows"](case / "gpu.ns", 6))
            if (pid, stream) == (window["pid"], window["stream"])
            and window["first_sequence"] <= sequence <= window["last_sequence"]]


def read_traffic(case, window):
    if json.loads((case / "map-policy.json").read_text()) != MAP_FLAGS:
        raise ValueError("The native runtime did not use the selected map policy")
    witness = json.loads((case / "map-witness.json").read_text())
    start, end = witness["start"], witness["end"]
    if not start["before_uptime_ns"] <= start["after_uptime_ns"] < end["before_uptime_ns"] <= end["after_uptime_ns"]:
        raise ValueError("The warmed map counter samples do not use a consistent uptime clock")
    rows = (case / "client.log").read_text().partition("native trial GL viewport 0 0 5120 2880 draw-fbo 0 samples 4 buffers 1")[2].splitlines()
    old = rows.index(start["counter_row"])
    new = rows.index(end["counter_row"])
    if old >= new or not all(item["counter_row"].startswith("ocerz: GL maps=") for item in (start, end)):
        raise ValueError("The logged native 5K counter sample window did not advance")
    values = [{key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", item["counter_row"])}
              for item in (start, end)]
    if values[0].keys() != values[1].keys() or any(values[0][k] > values[1][k] for k in values[0]):
        raise ValueError("Native map counters did not advance monotonically")
    delta = {key: values[1][key] - values[0][key] for key in values[0]}
    if delta["maps"] <= 0 or delta["incoming_bytes"] <= 0 or delta["incoming_bytes"] != sum(delta[key] for key in TARGETS):
        raise ValueError("Recorded native-to-guest buffer traffic does not balance")
    ticks = verified_gpu_ticks(case, window)
    if not ticks or not ticks[0] < start["before_uptime_ns"] < end["after_uptime_ns"] < ticks[-1]:
        raise ValueError("The map counter readings fall outside the verified native 5K output window")
    between = sum(start["after_uptime_ns"] < tick < end["before_uptime_ns"] for tick in ticks)
    if between < 100:
        raise ValueError("The map counter snapshot gate did not span a warmed sequence of outputs")
    return {"scope": witness, "outputs_between_observations": between,
            "fallback_map_counters": delta, "incoming_bytes_per_counted_fallback_map": delta["incoming_bytes"] / delta["maps"]}


def summarize(root):
    reference = json.loads((HERE / "results/raid-native-5k-max-baseline.json").read_text())
    pilot = json.loads((HERE / "results/raid-native-5k-guarded-descriptor.json").read_text())
    artifacts = pilot["verified_fixture"]["artifact_sha256"]
    cpu = root / "native-5k-processor-trace"
    traffic = root / "native-5k-map-traffic"
    fixtures = {name: VERIFY(case, reference, artifacts, "color-only-msaa-mode.txt", 1, 0, measurement_seconds=25)
                for name, case in (("cpu", cpu), ("traffic", traffic))}
    attempt = json.loads((cpu / "processor-witness.json").read_text())
    fallback = json.loads((cpu / "cpu-witness.json").read_text())
    cpu_window = fixtures["cpu"]["verified_gpu_window"]
    pid = cpu_window["pid"]
    ticks = verified_gpu_ticks(cpu, cpu_window)
    if (attempt["attach_pid"] != pid or fallback["attach_pid"] != pid or not attempt["returncode"]
            or "not configured for tracing" not in (cpu / "processor-record.log").read_text()
            or fallback["returncode"] or not fallback["trace_exists"] or fallback["template"] != "Time Profiler"
            or not ticks or ticks[-1] != fallback["last_verified_gpu_completion_ns"]
            or not ticks[-1] < attempt["begin_uptime_ns"] < attempt["end_uptime_ns"]
            <= fallback["begin_uptime_ns"] < fallback["end_uptime_ns"]):
        raise ValueError("The native CPU probe and fallback records do not match the verified capture")
    return {"verified_fixtures": fixtures, "processor_trace_attempt": attempt,
            "processor_trace_setup_required": "Developer Tools requires Processor Trace to be enabled",
            "cpu_sample_witness": fallback,
            "cpu_profile": native_cpu_weights(cpu / "time-profile.xml", pid),
            "map_traffic": read_traffic(traffic, fixtures["traffic"]["verified_gpu_window"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture_root), indent=2))
