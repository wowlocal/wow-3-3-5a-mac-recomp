/* Check whether a zero-layer flag per indexed primitive preserves native filtering. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <array>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

constexpr NSUInteger Width = 5120, Height = 2880, Samples = 4;
constexpr NSUInteger Columns = 12, Rows = 8, DrawTriangles = Columns * Rows;
constexpr NSUInteger TotalTriangles = DrawTriangles * 2, ImageBytes = Width * Height * 4;

const char* terrain = R"MSL(
#pragma clang fp reassociate(off)
#include <metal_stdlib>
using namespace metal;

struct Vertex {
    float4 clip;
    float2 maskUV;
    float2 colorUV;
};
struct In {
    float4 clip [[position]];
    float2 maskUV;
    float2 colorUV;
};
vertex In terrain_vertex(uint index [[vertex_id]], constant Vertex* vertices [[buffer(0)]]) {
    const auto v = vertices[index];
    return {v.clip, v.maskUV, v.colorUV};
}

static float4 terrain_blend(float4 base, float4 layer, float weight) {
    return base + (layer - base) * weight;
}

fragment float4 terrain_original(In in [[stage_in]],
                                 texture2d<float> base [[texture(0)]],
                                 texture2d<float> layer [[texture(1)]],
                                 texture2d<float> mask [[texture(2)]],
                                 sampler colorSampler [[sampler(0)]], sampler maskSampler [[sampler(1)]]) {
    const float w = mask.sample(maskSampler, in.maskUV).x;
    return terrain_blend(base.sample(colorSampler, in.colorUV),
                         layer.sample(colorSampler, in.colorUV), w);
}
fragment float4 terrain_classified(In in [[stage_in]], uint primitive [[primitive_id]],
                                   constant uchar* flags [[buffer(0)]],
                                   texture2d<float> base [[texture(0)]],
                                   texture2d<float> layer [[texture(1)]],
                                   texture2d<float> mask [[texture(2)]],
                                   sampler colorSampler [[sampler(0)]], sampler maskSampler [[sampler(1)]]) {
    const float w = mask.sample(maskSampler, in.maskUV).x;
    float4 color = float4(0);
    if (!flags[primitive])
        color = layer.sample(colorSampler, in.colorUV);
    return terrain_blend(base.sample(colorSampler, in.colorUV), color, w);
}
fragment float4 terrain_covered(In in [[stage_in]], uint primitive [[primitive_id]],
                                uint samples [[sample_mask]], uint lane [[thread_index_in_simdgroup]],
                                constant uchar* flags [[buffer(0)]],
                                texture2d<float> base [[texture(0)]],
                                texture2d<float> layer [[texture(1)]],
                                texture2d<float> mask [[texture(2)]],
                                sampler colorSampler [[sampler(0)]], sampler maskSampler [[sampler(1)]]) {
    const float w = mask.sample(maskSampler, in.maskUV).x;
    const bool helper = simd_is_helper_thread();
    const auto ballot = (simd_vote::vote_t)simd_ballot(!helper && (samples & 15u) == 15u);
    const bool complete = !helper && ((ballot >> (lane & ~3u)) & 15u) == 15u;
    float4 color = float4(0);
    if (!complete || !flags[primitive])
        color = layer.sample(colorSampler, in.colorUV);
    return terrain_blend(base.sample(colorSampler, in.colorUV), color, w);
}
)MSL";

struct Vertex {
    std::array<float, 4> clip;
    std::array<float, 2> maskUV, colorUV;
};

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static id<MTLTexture> attachment(id<MTLDevice> device, MTLPixelFormat format, NSUInteger samples) {
    auto desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format width:Width height:Height mipmapped:NO];
    desc.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
    desc.storageMode = samples == 1 ? MTLStorageModeShared : MTLStorageModePrivate;
    desc.sampleCount = samples;
    desc.usage = MTLTextureUsageRenderTarget;
    auto texture = [device newTextureWithDescriptor:desc];
    if (!texture) fail("Unable to allocate the native 5K target");
    return texture;
}

static id<MTLTexture> material(id<MTLDevice> device, unsigned seed, bool weightMask) {
    auto desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
                                                                   width:128 height:128 mipmapped:!weightMask];
    desc.storageMode = MTLStorageModeShared;
    desc.usage = MTLTextureUsageShaderRead;
    auto texture = [device newTextureWithDescriptor:desc];
    if (!texture) fail("Unable to allocate a terrain input texture");
    for (NSUInteger level = 0, size = 128; level < desc.mipmapLevelCount; level++, size /= 2) {
        std::vector<uint8_t> rgba(size * size * 4);
        for (NSUInteger y = 0; y < size; y++) {
            for (NSUInteger x = 0; x < size; x++) {
                NSUInteger at = (y * size + x) * 4;
                if (weightMask) rgba[at] = x < 62 ? 0 : uint8_t(64 + (7 * x + 13 * y) % 192);
                else for (unsigned c = 0; c < 3; c++)
                    rgba[at + c] = uint8_t(x * (29 + seed) + y * (17 + c * seed) + level * 47 + c * 67);
                rgba[at + 3] = 255;
            }
        }
        [texture replaceRegion:MTLRegionMake2D(0, 0, size, size) mipmapLevel:level
                        withBytes:rgba.data() bytesPerRow:4 * size];
    }
    return texture;
}

struct Fixture {
    id<MTLDevice> device;
    id<MTLCommandQueue> queue;
    id<MTLTexture> resolved, color, depth, base, layer, mask;
    id<MTLSamplerState> colorSampler, maskSampler;
    id<MTLDepthStencilState> depthState;
    id<MTLBuffer> vertices, indices, flags;
    id<MTLRenderPipelineState> original, candidate;
};

static unsigned buildMesh(Fixture& f, bool coverage) {
    std::vector<Vertex> vertices;
    std::vector<uint16_t> indices;
    std::vector<uint8_t> flags;
    unsigned zeros = 0;
    for (unsigned i = 0; i < TotalTriangles; ++i) {
        const float x = -1.05f + float(i % Columns) * 0.18f + (i >= DrawTriangles ? 0.043f : 0);
        const float y = -1.10f + float((i / Columns) % Rows) * 0.30f - (i >= DrawTriangles ? 0.028f : 0);
        const bool sliver = coverage && i == TotalTriangles - 1;
        const bool zero = sliver || (i * 7 + i / Columns) % 5 < 2;
        const float z = i >= DrawTriangles ? 0.3f : 0.45f;
        const float u = zero ? 0.04f : 0.61f;
        const float textureShift = float(i % 7) * 0.17f;
        std::array<Vertex, 3> triangle{
            Vertex{{x * 0.76f, y * 0.76f, z * 0.76f, 0.76f}, {u, 0.02f}, {textureShift, 0.2f}},
            Vertex{{(x + 0.30f) * 1.24f, (y + 0.04f) * 1.24f, z * 1.24f, 1.24f}, {u + 0.26f, 0.2f}, {18.4f, textureShift}},
            Vertex{{(x + 0.66f) * 0.98f, (y + 0.35f) * 0.98f, z * 0.98f, 0.98f}, {u + 0.08f, 0.86f}, {textureShift, 1.57f}},
        };
        if (sliver) {
            // The top row's covered sample lies in the triangle while its
            // center extrapolates across the weight boundary.
            const auto vertex = [](float px, float py, float weightU) {
                return Vertex{{2 * px / Width - 1, 1 - 2 * py / Height, 0.01f, 1},
                              {weightU, 0.4f}, {px / 128, 0.25f}};
            };
            triangle = {vertex(700.1f, Height / 2 + 0.10f, 0.38f),
                        vertex(850.1f, Height / 2 + 0.10f, 0.38f),
                        vertex(850.1f, Height / 2 + 0.22f, 0.43f)};
        }
        for (const auto& v : triangle) {
            indices.push_back(static_cast<uint16_t>(vertices.size()));
            vertices.push_back(v);
        }
        flags.push_back(zero);
        zeros += zero;
    }
    f.vertices = [f.device newBufferWithBytes:vertices.data() length:vertices.size() * sizeof(Vertex)
                                      options:MTLResourceStorageModeShared];
    f.indices = [f.device newBufferWithBytes:indices.data() length:indices.size() * sizeof(uint16_t)
                                     options:MTLResourceStorageModeShared];
    f.flags = [f.device newBufferWithBytes:flags.data() length:flags.size() options:MTLResourceStorageModeShared];
    if (!f.vertices || !f.indices || !f.flags) fail("Unable to import triangle vertices and mask classifications");
    return zeros;
}

static void render(const Fixture& f, bool classified, std::vector<unsigned char>& image) {
    auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture = f.color;
    pass.colorAttachments[0].resolveTexture = f.resolved;
    pass.colorAttachments[0].loadAction = MTLLoadActionClear;
    pass.colorAttachments[0].storeAction = MTLStoreActionMultisampleResolve;
    pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
    pass.depthAttachment.texture = f.depth;
    pass.depthAttachment.loadAction = MTLLoadActionClear;
    pass.depthAttachment.storeAction = MTLStoreActionDontCare;
    pass.depthAttachment.clearDepth = 1.0;
    auto commands = [f.queue commandBuffer];
    auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
    [encoder setRenderPipelineState:classified ? f.candidate : f.original];
    [encoder setDepthStencilState:f.depthState];
    [encoder setVertexBuffer:f.vertices offset:0 atIndex:0];
    [encoder setFragmentTexture:f.base atIndex:0];
    [encoder setFragmentTexture:f.layer atIndex:1];
    [encoder setFragmentTexture:f.mask atIndex:2];
    [encoder setFragmentSamplerState:f.colorSampler atIndex:0];
    [encoder setFragmentSamplerState:f.maskSampler atIndex:1];
    for (unsigned draw = 0; draw < 2; draw++) {
        if (classified)
            [encoder setFragmentBuffer:f.flags offset:draw * DrawTriangles atIndex:0];
        [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:DrawTriangles * 3 indexType:MTLIndexTypeUInt16
                           indexBuffer:f.indices indexBufferOffset:draw * DrawTriangles * 3 * sizeof(uint16_t)];
    }
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted)
        fail("The protected terrain draw failed", commands.error);
    [f.resolved getBytes:image.data() bytesPerRow:Width * 4 fromRegion:MTLRegionMake2D(0, 0, Width, Height) mipmapLevel:0];
}

int main(int argc, char** argv) {
    const bool coverage = argc == 2 && std::strcmp(argv[1], "--guard-coverage") == 0;
    if (argc != (coverage ? 2 : 1)) fail("Usage: metal-terrain-primitive-probe [--guard-coverage]");
    @autoreleasepool {
        Fixture f{};
        f.device = MTLCreateSystemDefaultDevice();
        if (!f.device || ![f.device supportsTextureSampleCount:Samples]) fail("Native four-sample Metal is unavailable");
        f.queue = [f.device newCommandQueue];
        NSError* error = nil;
        auto options = [MTLCompileOptions new];
        options.languageVersion = MTLLanguageVersion3_1;
        options.mathMode = MTLMathModeRelaxed;
        auto library = [f.device newLibraryWithSource:[NSString stringWithUTF8String:terrain] options:options error:&error];
        if (!library) fail("Unable to compile the native terrain probe", error);
        auto pipeline = [MTLRenderPipelineDescriptor new];
        pipeline.vertexFunction = [library newFunctionWithName:@"terrain_vertex"];
        pipeline.fragmentFunction = [library newFunctionWithName:@"terrain_original"];
        pipeline.rasterSampleCount = Samples;
        pipeline.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
        pipeline.depthAttachmentPixelFormat = MTLPixelFormatDepth32Float;
        f.original = [f.device newRenderPipelineStateWithDescriptor:pipeline error:&error];
        if (!f.original) fail("Unable to compile the unmodified sampler path", error);
        pipeline.fragmentFunction = [library newFunctionWithName:@"terrain_classified"];
        f.candidate = [f.device newRenderPipelineStateWithDescriptor:pipeline error:&error];
        if (!f.candidate) fail("Unable to compile the primitive-classified sampler path", error);
        const auto unguarded = f.candidate;
        if (coverage) {
            pipeline.fragmentFunction = [library newFunctionWithName:@"terrain_covered"];
            f.candidate = [f.device newRenderPipelineStateWithDescriptor:pipeline error:&error];
            if (!f.candidate) fail("Unable to compile the full-coverage primitive path", error);
        }
        f.color = attachment(f.device, MTLPixelFormatRGBA8Unorm, Samples);
        f.depth = attachment(f.device, MTLPixelFormatDepth32Float, Samples);
        f.resolved = attachment(f.device, MTLPixelFormatRGBA8Unorm, 1);
        auto depth = [MTLDepthStencilDescriptor new];
        depth.depthCompareFunction = MTLCompareFunctionLessEqual;
        depth.depthWriteEnabled = YES;
        f.depthState = [f.device newDepthStencilStateWithDescriptor:depth];
        auto sampler = [MTLSamplerDescriptor new];
        sampler.minFilter = sampler.magFilter = MTLSamplerMinMagFilterLinear;
        sampler.normalizedCoordinates = YES;
        f.maskSampler = [f.device newSamplerStateWithDescriptor:sampler];
        sampler.mipFilter = MTLSamplerMipFilterLinear;
        sampler.sAddressMode = sampler.tAddressMode = MTLSamplerAddressModeRepeat;
        sampler.maxAnisotropy = 16;
        f.colorSampler = [f.device newSamplerStateWithDescriptor:sampler];
        f.base = material(f.device, 71, false);
        f.mask = material(f.device, 0, true);
        unsigned zeroTriangles = buildMesh(f, coverage);
        std::vector<unsigned char> original(ImageBytes), tested(ImageBytes);
        for (unsigned phase = 0; phase < 2; phase++) {
            f.layer = material(f.device, 37 + phase * 31, false);
            render(f, false, original);
            render(f, true, tested);
            if (original != tested) fail("First/native versus classified terrain pixels differ");
        }
        unsigned unguardedPixels = 0;
        if (coverage) {
            const auto guarded = f.candidate;
            f.candidate = unguarded;
            render(f, true, tested);
            f.candidate = guarded;
            for (size_t i = 0; i < ImageBytes; i += 4)
                unguardedPixels += std::memcmp(original.data() + i, tested.data() + i, 4) != 0;
            if (!unguardedPixels) fail("The sliver did not expose extrapolation with four samples");
        }
        std::memset(f.flags.contents, 1, f.flags.length);
        render(f, true, tested);
        if (original == tested) fail("The negative control did not exercise the nonzero layer");
        std::printf("{\"viewport\":[%lu,%lu],\"msaa\":%lu,\"triangles\":%lu,"
                    "\"classified_zero\":%u,\"complete_image_comparisons\":2,\"bytes_per_image\":%lu,"
                    "\"invalid_classification_changed_image\":true",
                    Width, Height, Samples, TotalTriangles, zeroTriangles, ImageBytes);
        if (coverage)
            std::printf(",\"coverage_guard\":true,\"unguarded_mismatching_pixels\":%u", unguardedPixels);
        std::printf("}\n");
    }
}
