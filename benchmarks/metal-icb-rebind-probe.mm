/* Native 5K check of indirect indexed commands with per-draw buffer bindings. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#if defined(WMGL_PROBE_QUEUED_ICB)
#include "core/metal/queued_render_encoder.h"
constexpr bool ProbeQueuedRenderer = true;
#else
constexpr bool ProbeQueuedRenderer = false;
#endif

constexpr NSUInteger Width = 5120, Height = 2880, Samples = 4;
constexpr NSUInteger Draws = 45, ArgumentStride = 256;
constexpr NSUInteger OutputBytes = Width * Height * 4;

const char* shader = R"(
#include <metal_stdlib>
using namespace metal;
struct VertexOut {
    float4 point [[position]];
    float2 uv;
};
vertex VertexOut make_vertex(uint index [[vertex_id]],
                             constant float4& placement [[buffer(0)]]) {
    constexpr float2 corners[] = { {-1,-1}, {1,-1}, {-1,1}, {1,1} };
    float2 corner = corners[index];
    return {float4(placement.xy + corner * placement.z, placement.w, 1),
            corner * float2(0.5, -0.5) + 0.5};
}
struct TextureArguments {
    texture2d<float> image [[id(0)]];
    sampler filtering [[id(1)]];
};
fragment float4 make_fragment(VertexOut in [[stage_in]], constant float4& color [[buffer(0)]],
#if USE_ARGUMENTS
                              constant TextureArguments& textures [[buffer(16)]]) {
    float4 sampled = textures.image.sample(textures.filtering, in.uv) * color;
#else
                              texture2d<float> image [[texture(0)]], sampler filtering [[sampler(0)]]) {
    float4 sampled = image.sample(filtering, in.uv) * color;
#endif
    if (sampled.a < 0.34) discard_fragment();
    return sampled;
}
)";

[[noreturn]] static void fail(const char* reason, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", reason, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static id<MTLTexture> makeAttachment(id<MTLDevice> device, MTLPixelFormat format, NSUInteger samples) {
    MTLTextureDescriptor* desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format
                                                                                   width:Width
                                                                                  height:Height
                                                                               mipmapped:NO];
    desc.sampleCount = samples;
    desc.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
    desc.storageMode = samples == 1 ? MTLStorageModeShared : MTLStorageModePrivate;
    desc.usage = MTLTextureUsageRenderTarget;
    auto texture = [device newTextureWithDescriptor:desc];
    if (!texture) fail("unable to allocate the native attachment");
    return texture;
}

struct Fixture {
    id<MTLCommandQueue> queue;
    id<MTLRenderPipelineState> directPipeline, indirectPipeline;
    id<MTLDepthStencilState> depthState;
    id<MTLTexture> color, depth, output, source;
    id<MTLSamplerState> sampler;
    id<MTLBuffer> indices, arguments, textures;
    id<MTLIndirectCommandBuffer> indirect;
};

static void writeArguments(const Fixture& fixture, unsigned phase) {
    auto* bytes = static_cast<unsigned char*>(fixture.arguments.contents);
    for (unsigned i = 0; i < Draws; i++) {
        const float dx = 0.22f * (int(i % 9) - 4);
        const float dy = 0.38f * (int(i / 9) - 2);
        const std::array<float, 4> placement{dx, dy, 0.27f, float(i % 3) * 0.12f + 0.25f};
        const unsigned k = i + phase * 11;
        const std::array<float, 4> color{float((k * 3 + 2) % 32) / 31.0f,
                                        float((k * 5 + 4) % 32) / 31.0f,
                                        float((k * 7 + 6) % 32) / 31.0f, 1.0f};
        std::memcpy(bytes + (2 * i) * ArgumentStride, placement.data(), sizeof(placement));
        std::memcpy(bytes + (2 * i + 1) * ArgumentStride, color.data(), sizeof(color));
    }
}

static void render(const Fixture& fixture, bool indirect, std::vector<unsigned char>& bytes) {
    MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture = fixture.color;
    pass.colorAttachments[0].resolveTexture = fixture.output;
    pass.colorAttachments[0].loadAction = MTLLoadActionClear;
    pass.colorAttachments[0].storeAction = MTLStoreActionMultisampleResolve;
    pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
    pass.depthAttachment.texture = fixture.depth;
    pass.depthAttachment.loadAction = MTLLoadActionClear;
    pass.depthAttachment.storeAction = MTLStoreActionDontCare;
    pass.depthAttachment.clearDepth = 1;
    auto commands = [fixture.queue commandBuffer];
    auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
    if (!encoder) fail("unable to open the native Metal render pass");
#if defined(WMGL_PROBE_QUEUED_ICB)
    if (indirect) {
        static dispatch_queue_t encoding = dispatch_queue_create("wmgl.icb.rebind-probe", DISPATCH_QUEUE_SERIAL);
        encoder = wmgl::makeQueuedRenderEncoder(encoder, encoding, 1);
    }
#endif
    [encoder setRenderPipelineState:indirect && !ProbeQueuedRenderer ? fixture.indirectPipeline : fixture.directPipeline];
    [encoder setDepthStencilState:fixture.depthState];
    if (indirect && !ProbeQueuedRenderer) {
        [encoder useResource:fixture.arguments usage:MTLResourceUsageRead stages:MTLRenderStageVertex | MTLRenderStageFragment];
        [encoder useResource:fixture.indices usage:MTLResourceUsageRead stages:MTLRenderStageVertex];
        [encoder useResource:fixture.textures usage:MTLResourceUsageRead stages:MTLRenderStageFragment];
        [encoder useResource:fixture.source usage:MTLResourceUsageRead stages:MTLRenderStageFragment];
        [encoder executeCommandsInBuffer:fixture.indirect withRange:NSMakeRange(0, Draws)];
    } else {
        [encoder setFragmentTexture:fixture.source atIndex:0];
        [encoder setFragmentSamplerState:fixture.sampler atIndex:0];
        for (NSUInteger i = 0; i < Draws; i++) {
            // Terminate the last group to exercise the original draw path
            // after the queued renderer has restored the native bindings.
            if (ProbeQueuedRenderer && i == Draws - 1)
                [encoder setDepthStencilState:fixture.depthState];
            [encoder setVertexBuffer:fixture.arguments offset:(2 * i) * ArgumentStride atIndex:0];
            [encoder setFragmentBuffer:fixture.arguments offset:(2 * i + 1) * ArgumentStride atIndex:0];
            [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:6 indexType:MTLIndexTypeUInt16
                               indexBuffer:fixture.indices indexBufferOffset:0 instanceCount:1 baseVertex:0 baseInstance:0];
        }
    }
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted)
        fail("the 4x MSAA draw failed", commands.error);
    [fixture.output getBytes:bytes.data() bytesPerRow:Width * 4 fromRegion:MTLRegionMake2D(0, 0, Width, Height) mipmapLevel:0];
}

int main() {
    @autoreleasepool {
        if (ProbeQueuedRenderer && setenv("WINEMETALGL_INDIRECT_BATCH", "2", 1))
            fail("unable to configure the queued encoder comparison");
        auto device = MTLCreateSystemDefaultDevice();
        if (!device || ![device supportsTextureSampleCount:Samples]) fail("native 4x MSAA is unavailable");
        NSError* error = nil;
        auto library = [device newLibraryWithSource:[NSString stringWithUTF8String:shader] options:nil error:&error];
        if (!library) fail("unable to compile the Metal fixture", error);
        auto desc = [MTLRenderPipelineDescriptor new];
        desc.vertexFunction = [library newFunctionWithName:@"make_vertex"];
        desc.fragmentFunction = [library newFunctionWithName:@"make_fragment"];
        desc.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
        desc.depthAttachmentPixelFormat = MTLPixelFormatDepth32Float;
        desc.rasterSampleCount = Samples;
        auto directPipeline = [device newRenderPipelineStateWithDescriptor:desc error:&error];
        if (!directPipeline) fail("unable to build the original binding pipeline", error);
        desc.supportIndirectCommandBuffers = YES;
        const bool directBindingsSupportIndirect = [device newRenderPipelineStateWithDescriptor:desc error:&error] != nil;
        auto options = [MTLCompileOptions new];
        options.preprocessorMacros = @{@"USE_ARGUMENTS": @1};
        auto argumentLibrary = [device newLibraryWithSource:[NSString stringWithUTF8String:shader] options:options error:&error];
        if (!argumentLibrary) fail("unable to compile the argument-buffer shader", error);
        auto argumentFragment = [argumentLibrary newFunctionWithName:@"make_fragment"];
        desc.fragmentFunction = argumentFragment;
        auto indirectPipeline = [device newRenderPipelineStateWithDescriptor:desc error:&error];
        if (!indirectPipeline) fail("unable to build the indirect-capable argument-buffer pipeline", error);
        auto depthState = [MTLDepthStencilDescriptor new];
        depthState.depthCompareFunction = MTLCompareFunctionLessEqual;
        depthState.depthWriteEnabled = YES;
        auto texture = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
                                                                           width:2 height:2 mipmapped:NO];
        texture.storageMode = MTLStorageModeShared;
        texture.usage = MTLTextureUsageShaderRead;
        auto source = [device newTextureWithDescriptor:texture];
        constexpr uint8_t texels[] = {255, 176, 80, 255, 110, 255, 96, 32,
                                      56, 119, 230, 255, 255, 140, 150, 255};
        [source replaceRegion:MTLRegionMake2D(0, 0, 2, 2) mipmapLevel:0 withBytes:texels bytesPerRow:8];
        auto filter = [MTLSamplerDescriptor new];
        filter.minFilter = filter.magFilter = MTLSamplerMinMagFilterLinear;
        constexpr uint16_t indices[] = {0, 1, 2, 2, 1, 3};
        auto indirect = [MTLIndirectCommandBufferDescriptor new];
        indirect.commandTypes = MTLIndirectCommandTypeDrawIndexed;
        indirect.inheritPipelineState = YES;
        indirect.inheritBuffers = NO;
        indirect.maxVertexBufferBindCount = 1;
        indirect.maxFragmentBufferBindCount = 17;
        auto textureArguments = [argumentFragment newArgumentEncoderWithBufferIndex:16];
        if (!textureArguments) fail("unable to get the encoded texture argument layout");
        Fixture fixture{
            [device newCommandQueue], directPipeline, indirectPipeline, [device newDepthStencilStateWithDescriptor:depthState],
            makeAttachment(device, MTLPixelFormatRGBA8Unorm, Samples),
            makeAttachment(device, MTLPixelFormatDepth32Float, Samples),
            makeAttachment(device, MTLPixelFormatRGBA8Unorm, 1),
            source, [device newSamplerStateWithDescriptor:filter],
            [device newBufferWithBytes:indices length:sizeof(indices) options:MTLResourceStorageModeShared],
            [device newBufferWithLength:2 * Draws * ArgumentStride options:MTLResourceStorageModeShared],
            [device newBufferWithLength:textureArguments.encodedLength options:MTLResourceStorageModeShared],
            [device newIndirectCommandBufferWithDescriptor:indirect maxCommandCount:Draws options:MTLResourceStorageModeShared],
        };
        if (!fixture.queue || !fixture.depthState || !fixture.source || !fixture.sampler ||
            !fixture.indices || !fixture.arguments || !fixture.textures || !fixture.indirect)
            fail("unable to allocate indirect drawing input");
        [textureArguments setArgumentBuffer:fixture.textures offset:0];
        [textureArguments setTexture:fixture.source atIndex:0];
        [textureArguments setSamplerState:fixture.sampler atIndex:1];
#if defined(WMGL_PROBE_QUEUED_ICB)
        wmgl::registerIndirectPipeline(directPipeline, indirectPipeline, textureArguments, 1);
#endif
        for (NSUInteger i = 0; i < Draws; i++) {
            auto command = [fixture.indirect indirectRenderCommandAtIndex:i];
            [command setVertexBuffer:fixture.arguments offset:(2 * i) * ArgumentStride atIndex:0];
            [command setFragmentBuffer:fixture.arguments offset:(2 * i + 1) * ArgumentStride atIndex:0];
            [command setFragmentBuffer:fixture.textures offset:0 atIndex:16];
            [command drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:6 indexType:MTLIndexTypeUInt16
                              indexBuffer:fixture.indices indexBufferOffset:0 instanceCount:1 baseVertex:0 baseInstance:0];
        }

        std::vector<unsigned char> directBytes(OutputBytes), indirectBytes(OutputBytes), before(OutputBytes);
        for (unsigned phase = 0; phase < 2; phase++) {
            writeArguments(fixture, phase);
            render(fixture, false, directBytes);
            render(fixture, true, indirectBytes);
            if (directBytes != indirectBytes) fail("the native direct and indirect readbacks differ");
            if (!phase) before = directBytes;
        }
        size_t changed = 0;
        for (size_t i = 0; i < OutputBytes; i += 4)
            changed += std::memcmp(before.data() + i, directBytes.data() + i, 4) != 0;
        if (!changed) fail("the updated per-draw buffer contents did not affect either render");
        std::printf("{\"width\":%lu,\"height\":%lu,\"samples\":%lu,\"indexed_commands\":%lu,"
                    "\"render_comparisons\":2,\"bytes_matched_per_comparison\":%lu,\"changed_pixels_after_buffer_update\":%zu,"
                    "\"separate_texture_bindings_supported_by_icb\":%s}\n",
                    Width, Height, Samples, Draws, OutputBytes, changed, directBindingsSupportIndirect ? "true" : "false");
    }
}
