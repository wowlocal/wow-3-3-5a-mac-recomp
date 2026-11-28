#include "core/shader/fragment_alpha_audit.h"

#import <Metal/Metal.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

namespace {
constexpr unsigned side = 128;
constexpr unsigned slots = 128;
constexpr unsigned binding = 16;

const char vertexSource[] = R"MSL(
#include <metal_stdlib>
using namespace metal;
struct Varyings {
    float4 position [[position]];
    float2 uv [[user(wmgl_uv)]];
};
vertex Varyings cover(uint index [[vertex_id]]) {
    float2 corners[3] = {{-1, -1}, {3, -1}, {-1, 3}};
    float2 p = corners[index];
    return {float4(p, (p.y + 1) * 0.5, 1), (p + 1) * 0.5};
}
)MSL";

const char source[] = R"MSL(
#include <metal_stdlib>
using namespace metal;
struct main0_in {
    float2 uv [[user(wmgl_uv)]];
};
struct main0_out {
    float4 color [[color(0)]];
};
inline void wmgl_alphaTest(float a) {
    if (a < 0.5) {
        discard_fragment();
    }
}
fragment main0_out main0(main0_in in [[stage_in]]) {
    main0_out out = {};
    wmgl_alphaTest(in.uv.x);
    out.color = float4(0.25, 0.5, 0.75, 1);
    return out;
}
)MSL";

uint32_t pixelHash(unsigned x, unsigned y) {
    uint32_t hash = (x * 0x9e3779b9u) ^ (y * 0x85ebca6bu);
    hash ^= hash >> 16;
    hash *= 0x7feb352du;
    return hash ^ (hash >> 15);
}
} // namespace

static bool render(id<MTLDevice> device, id<MTLCommandQueue> queue, bool withDepth, int group,
                   std::vector<uint8_t>& pixels, unsigned& tried, unsigned& rejected) {
    NSError* error = nil;
    std::string msl = group < 0 ? source : wmgl::shader::fragmentAlphaAudit(source, static_cast<unsigned>(group), binding);
    if (msl.empty())
        return false;
    id<MTLLibrary> library = [device newLibraryWithSource:[NSString stringWithUTF8String:msl.c_str()]
                                                 options:nil error:&error];
    if (!library) {
        std::fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
        return false;
    }
    id<MTLLibrary> vertexLibrary = [device newLibraryWithSource:@(vertexSource) options:nil error:&error];
    if (!vertexLibrary) {
        std::fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
        return false;
    }

    auto* pipelineDesc = [MTLRenderPipelineDescriptor new];
    pipelineDesc.rasterSampleCount = 4;
    pipelineDesc.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
    if (withDepth) pipelineDesc.depthAttachmentPixelFormat = MTLPixelFormatDepth32Float;
    pipelineDesc.vertexFunction = [vertexLibrary newFunctionWithName:@"cover"];
    pipelineDesc.fragmentFunction = [library newFunctionWithName:@"main0"];
    id<MTLRenderPipelineState> pipeline = [device newRenderPipelineStateWithDescriptor:pipelineDesc error:&error];
    if (!pipeline) {
        std::fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
        return false;
    }

    auto* tex = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
                                                                  width:side height:side mipmapped:NO];
    tex.storageMode = MTLStorageModeShared;
    tex.usage = MTLTextureUsageRenderTarget;
    id<MTLTexture> resolve = [device newTextureWithDescriptor:tex];
    tex.textureType = MTLTextureType2DMultisample;
    tex.sampleCount = 4;
    tex.storageMode = MTLStorageModePrivate;
    id<MTLTexture> multisampled = [device newTextureWithDescriptor:tex];
    id<MTLBuffer> counts = [device newBufferWithLength:slots * sizeof(uint32_t) options:MTLResourceStorageModeShared];
    if (!resolve || !multisampled || !counts)
        return false;
    std::memset(counts.contents, 0, counts.length);

    id<MTLCommandBuffer> command = [queue commandBuffer];
    auto* pass = [MTLRenderPassDescriptor new];
    auto* attachment = pass.colorAttachments[0];
    attachment.texture = multisampled;
    attachment.resolveTexture = resolve;
    attachment.loadAction = MTLLoadActionClear;
    attachment.clearColor = MTLClearColorMake(0, 0, 0, 1);
    attachment.storeAction = MTLStoreActionMultisampleResolve;
    if (withDepth) {
        tex.pixelFormat = MTLPixelFormatDepth32Float;
        pass.depthAttachment.texture = [device newTextureWithDescriptor:tex];
        if (!pass.depthAttachment.texture) return false;
        pass.depthAttachment.loadAction = MTLLoadActionClear;
        pass.depthAttachment.clearDepth = 0.5;
    }
    id<MTLRenderCommandEncoder> encoder = [command renderCommandEncoderWithDescriptor:pass];
    [encoder setRenderPipelineState:pipeline];
    if (withDepth) {
        auto* desc = [MTLDepthStencilDescriptor new];
        desc.depthCompareFunction = MTLCompareFunctionLess;
        desc.depthWriteEnabled = NO;
        [encoder setDepthStencilState:[device newDepthStencilStateWithDescriptor:desc]];
    }
    if (group >= 0)
        [encoder setFragmentBuffer:counts offset:0 atIndex:binding];
    [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [encoder endEncoding];
    [command commit];
    [command waitUntilCompleted];
    if (command.status != MTLCommandBufferStatusCompleted)
        return false;
    pixels.resize(side * side * 4);
    [resolve getBytes:pixels.data() bytesPerRow:side * 4 fromRegion:MTLRegionMake2D(0, 0, side, side) mipmapLevel:0];
    tried = rejected = 0;
    const uint32_t* values = static_cast<const uint32_t*>(counts.contents);
    if (group >= 0) {
        for (unsigned i = 0; i < 64; i += 2) {
            tried += values[group * 64 + i];
            rejected += values[group * 64 + i + 1];
            if (values[(1 - group) * 64 + i] || values[(1 - group) * 64 + i + 1])
                return false;
        }
    }
    return true;
}

int main() {
    @autoreleasepool {
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        if (!device || ![device supportsTextureSampleCount:4])
            return 1;
        id<MTLCommandQueue> queue = [device newCommandQueue];
        std::vector<uint8_t> original, instrumented;
        unsigned attempted = 0, rejected = 0;
        for (bool withDepth : {false, true}) {
            if (!render(device, queue, withDepth, -1, original, attempted, rejected))
                return 1;
            unsigned expectedTried = 0, expectedRejected = 0, visibleRows = 0;
            for (unsigned y = 0; y < side; ++y) {
                if (original[y * side * 4]) return 1;
                if (!original[(y * side + side - 1) * 4]) continue;
                visibleRows++;
                for (unsigned x = 0; x < side; ++x)
                    if ((pixelHash(x, y) & 127u) == 0u) {
                        expectedTried++;
                        expectedRejected += x < side / 2;
                    }
            }
            if (visibleRows != (withDepth ? side / 2 : side) || !expectedTried)
                return 1;
            for (int group = 0; group < 2; ++group) {
                if (!render(device, queue, withDepth, group, instrumented, attempted, rejected) || original != instrumented) {
                    std::fprintf(stderr, "Alpha audit group %d differs from the original RGBA readback\n", group);
                    return 1;
                }
                // Resource writes can make a 4× MSAA fragment execute at sample rate.
                const unsigned rate = attempted / expectedTried;
                if (!rate || rate > 4 || rate * expectedTried != attempted || rate * expectedRejected != rejected) {
                    std::fprintf(stderr, "Alpha audit group %d got %u/%u with per-pixel expectation %u/%u\n",
                                 group, rejected, attempted, expectedRejected, expectedTried);
                    return 1;
                }
                std::printf("Alpha audit %sgroup %d verified %u rejected of %u sampled fragments and %zu matching RGBA bytes\n",
                            withDepth ? "depth-filtered " : "", group, rejected, attempted, original.size());
            }
        }
    }
}
