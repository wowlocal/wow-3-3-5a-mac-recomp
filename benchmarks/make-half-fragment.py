#!/usr/bin/env python3
"""Rewrite the color path of a captured WineMetalGL ARB fragment program in half precision.

Texture reads, ARB temporaries and their results use half. Uniform reads and interpolated colors are
converted at their use. Coordinates, fog and the alpha test stay in float. The output is a diagnostic
candidate for the native replay, which compiles it and compares every resolved pixel.
"""
import json
import re
import sys
from pathlib import Path


def body_span(text, start):
    open_at = text.index("{", start)
    depth = 0
    for at in range(open_at, len(text)):
        depth += {"{": 1, "}": -1}.get(text[at], 0)
        if depth == 0:
            return open_at, at
    raise ValueError("unbalanced function body")


def convert(text):
    # Both signatures read the color and mask textures as half.
    for marker in ("void wmgl_user_main(", "fragment main0_out main0("):
        at = text.index(marker)
        end = text.index("\n", at)
        signature = text[at:end]
        text = text[:at] + re.sub(r"texture2d<float> (ff_tex\d)", r"texture2d<half> \1", signature) + text[end:]
    user = text.index("void wmgl_user_main(")
    start, end = body_span(text, user)
    body = text[start:end]
    original = body
    body = re.sub(r"float4 (t\d) = float4\(0\.0\);", r"half4 \1 = half4(0.0h);", body)
    body = re.sub(r"float4 (r(?:_\d+)?) = ", r"half4 \1 = ", body)
    body = re.sub(r"(?<!spvUnsafeArray<float4, 12> )\bp0\[(\d+)\]", r"half4(p0[\1])", body)
    body = re.sub(r"\b(ff_frontSecondary|ff_front)\b(?!\s*\[)", r"half4(\1)", body)
    if body == original or "half4 t0" not in body:
        raise ValueError("unexpected ARB fragment layout")
    return text[:start] + body + text[end:]


def main():
    manifest, output = Path(sys.argv[1]), Path(sys.argv[2])
    output.mkdir(parents=True, exist_ok=True)
    sources = json.loads(manifest.read_text())["fragment_sources"]
    mapping = {}
    for program, path in sources.items():
        target = output / f"frag-{program}-half.metal"
        target.write_text(convert(Path(path).read_text()))
        mapping[program] = str(target)
    (output / "half-fragments.json").write_text(json.dumps(mapping, indent=1) + "\n")
    print(output / "half-fragments.json")


if __name__ == "__main__":
    main()
