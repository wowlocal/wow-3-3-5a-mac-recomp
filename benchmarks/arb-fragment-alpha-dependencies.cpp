// Analyze the renderer's actual ARB fragment instruction representation.
#include "core/compat/arb_program.cpp"

#include <array>
#include <fstream>
#include <iostream>
#include <iterator>
#include <string_view>
#include <vector>

namespace {
using namespace wmgl::compat::arb;

constexpr uint8_t x = 1, y = 2, z = 4, w = 8, xyz = x | y | z, xyzw = xyz | w;

bool isTexture(Op op) { return op == Op::TEX || op == Op::TXP || op == Op::TXB; }

std::array<uint8_t, 3> usedLanes(const Instruction& instruction, uint8_t result) {
    switch (instruction.op) {
    case Op::ABS: case Op::FLR: case Op::FRC: case Op::MOV: case Op::SWZ:
        return {result, 0, 0};
    case Op::ADD: case Op::MAX: case Op::MIN: case Op::MUL:
    case Op::SGE: case Op::SLT: case Op::SUB:
        return {result, result, 0};
    case Op::CMP: case Op::LRP: case Op::MAD:
        return {result, result, result};
    case Op::DP3: return {xyz, xyz, 0};
    case Op::DP4: return {xyzw, xyzw, 0};
    case Op::DPH: return {xyz, xyzw, 0};
    case Op::DST: return {static_cast<uint8_t>(result & (y | z)), static_cast<uint8_t>(result & (y | w)), 0};
    case Op::LIT:
        return {static_cast<uint8_t>((result & z) ? x | y | w : result & y ? x : 0), 0, 0};
    case Op::POW: return {x, x, 0};
    case Op::COS: case Op::EX2: case Op::LG2: case Op::RCP: case Op::RSQ: case Op::SIN:
        return {x, 0, 0};
    case Op::EXP: case Op::LOG:
        return {static_cast<uint8_t>((result & xyz) ? x : 0), 0, 0};
    case Op::SCS:
        return {static_cast<uint8_t>((result & (x | y)) ? x : 0), 0, 0};
    case Op::XPD:
        return {static_cast<uint8_t>((result & xyz) ? xyz : 0), static_cast<uint8_t>((result & xyz) ? xyz : 0), 0};
    case Op::TEX: case Op::TXP: case Op::TXB: {
        const auto target = instruction.target;
        const bool shadow = target == TexTarget::Shadow1D || target == TexTarget::Shadow2D || target == TexTarget::ShadowRect;
        if (shadow && !(result & xyz)) return {0, 0, 0};
        if (instruction.op == Op::TXP && target != TexTarget::Cube) return {xyzw, 0, 0};
        uint8_t coord = xyz;
        if (target == TexTarget::T1D) coord = x;
        if (target == TexTarget::T2D || target == TexTarget::Rect) coord = x | y;
        if (target == TexTarget::Shadow1D) coord = x | z;
        if (instruction.op == Op::TXB && target != TexTarget::Rect && target != TexTarget::ShadowRect) coord |= w;
        return {coord, 0, 0};
    }
    case Op::KIL: return {xyzw, 0, 0};
    case Op::ARL: return {x, 0, 0};
    }
    return {xyzw, xyzw, xyzw};
}

uint8_t sourceLanes(const Operand& operand, uint8_t mask) {
    uint8_t result = 0;
    for (int lane = 0; lane < 4; ++lane) {
        const uint8_t from = operand.extended ? operand.extSelect[lane] : operand.swizzle[lane];
        if ((mask & (1 << lane)) && from < 4) result |= 1 << from;
    }
    return result;
}

struct Slice {
    std::vector<bool> textures;
    bool writesAllRequestedColor = false;
    int lastAlphaWrite = -1;
};

Slice slice(const Parsed& parsed, uint8_t color) {
    const Body& body = *parsed.body;
    std::vector<uint8_t> live(body.temps, 0);
    Slice out{std::vector<bool>(body.code.size(), false)};
    uint8_t remaining = color;
    for (size_t index = body.code.size(); index-- > 0;) {
        const auto& inst = body.code[index];
        const Dest& dest = inst.dst;
        uint8_t used = 0;
        if (dest.base == Dest::Temp) {
            used = dest.mask & live[dest.index];
            live[dest.index] &= ~dest.mask;
        } else if (dest.base == Dest::Out && dest.output == Output::Color && dest.index == 0) {
            used = dest.mask & remaining;
            remaining &= ~dest.mask;
            if ((used & w) && out.lastAlphaWrite < 0) out.lastAlphaWrite = static_cast<int>(index);
        } else if (inst.op == Op::KIL) {
            used = xyzw;
        }
        if (!used) continue;
        const auto reads = usedLanes(inst, used);
        out.textures[index] = isTexture(inst.op) && reads[0];
        for (size_t src = 0; src < reads.size(); ++src) {
            const auto& operand = inst.src[src];
            if (operand.base == Operand::Temp && reads[src])
                live[operand.index] |= sourceLanes(operand, reads[src]);
        }
    }
    out.writesAllRequestedColor = !remaining;
    return out;
}

int countTextures(const Slice& path) {
    return static_cast<int>(std::count(path.textures.begin(), path.textures.end(), true));
}

struct Summary {
    int instructions, textures, colorTextures, alphaTextures, rgbOnlyTextures, rgbOnlyAfterAlpha;
    int alphaDestination, writesAlpha, kills, writesDepth, outputs, addressRegisters;
};

Summary summarize(const Parsed& parsed) {
    const Slice alpha = slice(parsed, w), color = slice(parsed, xyzw);
    Summary out{parsed.instructions, parsed.texInstructions, countTextures(color), countTextures(alpha),
                0, 0, alpha.lastAlphaWrite, alpha.writesAllRequestedColor, parsed.kills, parsed.depthWritten,
                static_cast<int>(parsed.colorOutputs), parsed.addressRegisters};
    for (size_t i = 0; i < color.textures.size(); ++i) {
        if (!color.textures[i] || alpha.textures[i]) continue;
        ++out.rgbOnlyTextures;
        if (alpha.lastAlphaWrite >= 0 && static_cast<int>(i) > alpha.lastAlphaWrite) ++out.rgbOnlyAfterAlpha;
    }
    return out;
}

Summary analyze(std::string_view text) {
    const auto parsed = parse(Kind::Fragment, text.data(), text.size());
    if (!parsed->ok) throw std::runtime_error("ARB parser rejected an input at byte " + std::to_string(parsed->errorPosition));
    return summarize(*parsed);
}

void selfCheck() {
    const auto first = analyze(
        "!!ARBfp1.0\nTEMP a, b, c, dead;\n"
        "TEX a, fragment.texcoord[0], texture[0], 2D;\n"
        "MOV result.color.w, a.w;\n"
        "TEX b, fragment.texcoord[1], texture[1], 2D;\n"
        "TEX c, fragment.texcoord[2], texture[2], 2D;\n"
        "TEX dead, fragment.texcoord[3], texture[3], 2D;\n"
        "ADD result.color.xyz, b, c;\nEND\n");
    const auto dependent = analyze(
        "!!ARBfp1.0\nTEMP a, b, c;\n"
        "TEX a, fragment.texcoord[0], texture[0], 2D;\n"
        "TEX b, a, texture[1], 2D;\n"
        "TEX c, fragment.texcoord[1], texture[2], 2D;\n"
        "MOV c.w, b.y;\nMOV result.color, c;\nEND\n");
    if (first.textures != 4 || first.colorTextures != 3 || first.alphaTextures != 1 ||
        first.rgbOnlyTextures != 2 || first.rgbOnlyAfterAlpha != 2 || !first.writesAlpha ||
        dependent.colorTextures != 3 || dependent.alphaTextures != 2 || dependent.rgbOnlyTextures != 1 ||
        dependent.rgbOnlyAfterAlpha != 0 || !dependent.writesAlpha)
        throw std::runtime_error("The alpha dependency self-check produced a different slice");
}
}  // namespace

int main(int argc, char** argv) {
    try {
        if (argc == 2 && std::string_view(argv[1]) == "--self-check") {
            selfCheck();
            return 0;
        }
        if (argc != 2) throw std::runtime_error("Pass one ARB fragment source on stdin using '-'");
        if (std::string_view(argv[1]) != "-") throw std::runtime_error("Expected '-' for stdin");
        const std::string input{std::istreambuf_iterator<char>(std::cin), std::istreambuf_iterator<char>()};
        const auto a = analyze(input);
        std::cout << a.instructions << ' ' << a.textures << ' ' << a.colorTextures << ' ' << a.alphaTextures << ' '
                  << a.rgbOnlyTextures << ' ' << a.rgbOnlyAfterAlpha << ' ' << a.alphaDestination << ' '
                  << a.writesAlpha << ' ' << a.kills << ' ' << a.writesDepth << ' ' << a.outputs << ' ' << a.addressRegisters << '\n';
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
