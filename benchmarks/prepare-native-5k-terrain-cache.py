"""Prepare the original native terrain draws and split sampled material from lighting."""

import argparse
import hashlib
import json
from pathlib import Path
from runpy import run_path

HERE = Path(__file__).resolve().parent
GEOMETRY = run_path(str(HERE / "collect-raid-native-5k-terrain-geometry.py"))

transforms = {
    "38": ("r_5", "t0", "t2"),
    "39": ("r_8", "t0", "t2"),
    "40": ("r_11", "t1", "t0"),
}


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Unexpected original shader expression {old!r}")
    return text.replace(old, new, 1)


def parts(source, split):
    begin = source.index("    float4 r = wmgl_bcs_0(")
    finish = source.index("    float4 " + split + " = ", begin)
    user_end = source.index("\n}", finish)
    return begin, finish, user_end


def writer(original, split, mixed, mask):
    _, end, user_end = parts(original,split)
    source = original[:end] + f"    wmgl_FragColor = {mixed};\n    cachedAlpha = {mask}.w;" + original[user_end:]
    source=once(source, "    float4 wmgl_FragColor [[color(0)]];",
                "    float4 wmgl_FragColor [[color(0)]];\n    uint2 cacheKey [[color(1)]];")
    source=once(source, "thread float& ff_fogCoord)",
                "thread float& ff_fogCoord, thread float& cachedAlpha)")
    signature = "fragment main0_out main0("
    source=once(source,signature, signature + "uint primitive [[primitive_id]], constant uint2& policy [[buffer(3)]], ")
    source=once(source, "    wmgl_user_main(_51,", "    float weight = 0.0f;\n    wmgl_user_main(_51,")
    source=once(source, "out.wmgl_FragColor, in.ff_fogCoord);","out.wmgl_FragColor, in.ff_fogCoord, weight);")
    source=once(source,
                "    float param = out.wmgl_FragColor.w;\n    wmgl_alphaTest(param, _51);",
                "    out.cacheKey = uint2(as_type<uint>(weight), primitive + policy.x + 1u);")
    return source


def reader(original, split, mixed, mask):
    begin,end,_=parts(original,split)
    extent=original.index("\n}",end)+2
    declaration=original.rindex("static inline",0,begin)
    cachedBody=original[declaration:begin] + (
        f"    {mixed} = cachedMaterial;\n    {mask}.w = cachedAlpha;\n") + original[end:extent]
    cachedBody=once(cachedBody,"wmgl_user_main(","wmgl_cached_main(")
    cachedBody=once(cachedBody,"thread float& ff_fogCoord)",
                    "thread float& ff_fogCoord, float4 cachedMaterial, float cachedAlpha)")
    source=original[:extent]+"\n\n"+cachedBody+original[extent:]
    signature="fragment main0_out main0("
    source=once(source,signature,signature + """float4 pixel [[position]], uint primitive [[primitive_id]],
                             uint lane [[thread_index_in_simdgroup]],
                             constant uint2& policy [[buffer(3)]],
                             texture2d<float, access::read> materialCache [[texture(5)]],
                             texture2d<uint, access::read> cacheKeys [[texture(6)]], """)
    guard="""    const bool visible = !simd_is_helper_thread();
    uint2 key = uint2(0u);
    const uint2 at = uint2(pixel.xy);
    if (visible && policy.y != 1u)
        key = cacheKeys.read(at).xy;
    const bool matches = key.y == primitive + policy.x + 1u;
    const auto valid = (simd_vote::vote_t)simd_ballot(visible && matches);
    const bool useCache = visible && ((valid >> (lane & ~3u)) & 15u) == 15u;
    float4 cached = float4(0.0f);
    if (useCache)
        cached = policy.y == 3u ? float4(0.5f) : materialCache.read(at);
"""
    call_start=source.index("    wmgl_user_main(_51,")
    call_end=source.index("\n",call_start)
    call=source[call_start:call_end].strip()
    hit=once(call,"wmgl_user_main(","wmgl_cached_main(")
    hit=once(hit,"in.ff_fogCoord);","in.ff_fogCoord, cached, as_type<float>(key.x));")
    source=source[:call_start]+guard+f"    if (useCache) {{\n        {hit}\n    }} else {{\n        {call}\n    }}"+source[call_end:]
    source=once(source,"    return out;",
                "    if (policy.y == 2u) out.wmgl_FragColor = float4(0.0f, useCache ? 1.0f : 0.0f, 0.0f, 1.0f);\n    return out;")
    return source



def read_json(path):
    return json.loads(path.read_text())


def prepare(args):
    source = args.burst_inputs.resolve()
    package = args.materials.resolve()
    root = args.output.resolve()
    root.mkdir(exist_ok=True)
    burst = read_json(source / "burst.json")
    material = read_json(package / "materials.json")
    if len(burst["frames"]) != 4 or len(material["draws"]) != 131 or len(material["materials"]) != 140:
        raise ValueError("The private native input packages do not cover the original terrain prefix")
    debugger = GEOMETRY["Debugger"](args.capture.resolve(), args.session, "raid-burst.gputrace")
    manifest = {"frames": [], "materials": str(package), "fragment_sources": {}, "writer_sources": {},
                "reader_sources": {}, "source_shader_sha256": {}}
    first = burst["frames"][0]
    for program, substitutions in transforms.items():
        ordinal = first["programs"].index(int(program))
        site = f"{first['first_pass']}/draw{ordinal}/fragment/sources"
        listing, = debugger.run(f"go {site}")
        entry, = listing["children"]
        original = root / f"frag-{program}.metal"
        raw = GEOMETRY["resource"](debugger, entry["name"], original)
        manifest["fragment_sources"][program] = str(original)
        manifest["source_shader_sha256"][program] = hashlib.sha256(raw).hexdigest()
        for mode, step in (("writer", writer), ("reader", reader)):
            target = root / f"{mode}-{program}.metal"
            target.write_text(step(raw.decode(), *substitutions))
            manifest[mode + "_sources"][program] = str(target)
    for index, frame in enumerate(burst["frames"]):
        sequence = frame["sequence"]
        captured = source / f"output-{sequence}"
        geometry = read_json(captured / "geometry.json")["draws"]
        if len(geometry) != 131:
            raise ValueError("The original terrain draw list differs")
        calls = []
        base = 0
        for row, binding in zip(geometry, material["draws"]):
            if row["fragment_program"] != binding["program"] or (row["cull_mode"], row["winding"]) != ("Back", "Clockwise"):
                raise ValueError("The native draw inputs differ from the verified material routing")
            ordinal = row["draw"]
            files = {
                "original_vertices": captured / row["vertices"]["path"],
                "vertex_source": captured / (row["vertex_program"] + ".metal"),
                "vertex_uniforms": captured / row["uniforms"]["path"],
                "driver": captured / row["driver"]["path"],
                "indices": captured / row["triangles"]["path"],
                "default_uniforms": captured / row["fragment_uniforms"]["path"],
                "fixed_uniforms": captured / f"draw-{ordinal:03d}-fixed.bin",
            }
            if not all(path.is_file() for path in files.values()):
                raise ValueError("An original stage buffer or shader is missing")
            slots = binding["materials"]
            expected = ["@sam3" if material["materials"][str(key)]["format"] == "RGBA8" else "@sam1" for key in slots]
            if row["sam"] != expected:
                raise ValueError("Physical texture and sampler assignments differ")
            calls.append({"draw": ordinal, "program": binding["program"], "index_count": row["index_count"],
                          "base_primitive": base, "slots": slots, "samplers": expected,
                          **{key: str(path) for key, path in files.items()}})
            base += row["triangle_count"]
        if base != 49_856:
            raise ValueError("The material producer and reader would use a different primitive order")
        reference = source / f"opaque_color-{index}.rgba"
        if reference.stat().st_size != 5120 * 2880 * 4:
            raise ValueError("The recorded debugger sample view has an unexpected extent")
        manifest["frames"].append({"sequence": sequence, "primitives": base, "draws": calls,
                                   "resolved_reference": str(reference)})
    (root / "replay-cache.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("session")
    parser.add_argument("burst_inputs", type=Path)
    parser.add_argument("materials", type=Path)
    parser.add_argument("output", type=Path)
    prepare(parser.parse_args())
