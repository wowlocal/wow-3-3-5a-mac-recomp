#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>

static void fail(NSString* reason) {
    std::fprintf(stderr, "%s\n", reason.UTF8String);
    std::exit(1);
}

static id<MTLTexture> texture(id<MTLDevice> device, MTLPixelFormat format, MTLTextureUsage usage) {
    auto descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format width:64 height:32 mipmapped:NO];
    descriptor.textureType = MTLTextureType2DMultisample;
    descriptor.sampleCount = 4;
    descriptor.storageMode = MTLStorageModePrivate;
    descriptor.usage = usage;
    auto buffer = [device newTextureWithDescriptor:descriptor];
    if (!buffer) fail(@"Unable to create the 4× test attachment");
    return buffer;
}

int main(int argc, const char** argv) {
    @autoreleasepool {
        if (argc != 2) fail(@"Pass the extracted Metal scene tile shader");
        NSError* error = nil;
        NSString* kernels = [NSString stringWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]
                                                      encoding:NSUTF8StringEncoding error:&error];
        if (!kernels) fail(error.localizedDescription);
        NSString* source = [kernels stringByAppendingString:@R"MSL(
vertex float4 testTriangle(uint id [[vertex_id]]) {
    const float2 corners[] = {float2(-1, -1), float2(3, -1), float2(-1, 3)};
    return float4(corners[id], 0, 1);
}
struct TestSample {
    float4 color [[color(0)]];
    float depth [[depth(any)]];
};
fragment TestSample changeSample(uint sample [[sample_id]]) {
    if (sample != 3) discard_fragment();
    return {float4(1, 0, 0, 1), 0.125f};
}
)MSL"];
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        auto library = [device newLibraryWithSource:source options:nil error:&error];
        if (!library) fail(error.localizedDescription);
        auto compare = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"compareScene"] error:&error];
        if (!compare) fail(error.localizedDescription);
        auto late = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"compareLate"] error:&error];
        if (!late) fail(error.localizedDescription);
        constexpr MTLTextureUsage usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead;
        auto color = texture(device, MTLPixelFormatRGBA8Unorm, usage);
        auto depth = texture(device, MTLPixelFormatDepth32Float_Stencil8, usage | MTLTextureUsagePixelFormatView);
        auto stencil = [depth newTextureViewWithPixelFormat:MTLPixelFormatX32_Stencil8];
        if (!stencil) fail(@"Unable to read the native 4× stencil view");
        auto queue = [device newCommandQueue];
        auto commands = [queue commandBuffer];
        auto previous = [device newBufferWithLength:64 * 32 * 9 * sizeof(uint32_t) options:MTLResourceStorageModePrivate];
        using Tile = std::array<uint32_t, 5>;
        using Tiles = std::array<Tile, 4>;
        auto initial = [device newBufferWithLength:sizeof(Tiles) options:MTLResourceStorageModeShared];
        auto result = [device newBufferWithLength:sizeof(Tiles) options:MTLResourceStorageModeShared];
        if (!previous || !initial || !result) fail(@"Unable to allocate test counters");

        const auto renderPass = [&](MTLLoadAction load) {
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            pass.colorAttachments[0].texture = color;
            pass.colorAttachments[0].loadAction = load;
            pass.colorAttachments[0].storeAction = MTLStoreActionStore;
            pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
            pass.depthAttachment.texture = depth;
            pass.depthAttachment.loadAction = load;
            pass.depthAttachment.storeAction = MTLStoreActionStore;
            pass.depthAttachment.clearDepth = 1;
            pass.stencilAttachment.texture = depth;
            pass.stencilAttachment.loadAction = load;
            pass.stencilAttachment.storeAction = MTLStoreActionStore;
            pass.stencilAttachment.clearStencil = 7;
            return [commands renderCommandEncoderWithDescriptor:pass];
        };
        const auto markPixel = [&](id<MTLRenderCommandEncoder> render, NSUInteger x, NSUInteger y, unsigned channels) {
            auto pipeline = [MTLRenderPipelineDescriptor new];
            pipeline.vertexFunction = [library newFunctionWithName:@"testTriangle"];
            pipeline.fragmentFunction = [library newFunctionWithName:@"changeSample"];
            pipeline.rasterSampleCount = 4;
            pipeline.colorAttachments[0].pixelFormat = color.pixelFormat;
            pipeline.colorAttachments[0].writeMask = channels & 1 ? MTLColorWriteMaskAll : MTLColorWriteMaskNone;
            pipeline.depthAttachmentPixelFormat = pipeline.stencilAttachmentPixelFormat = depth.pixelFormat;
            NSError* pipelineError = nil;
            auto state = [device newRenderPipelineStateWithDescriptor:pipeline error:&pipelineError];
            if (!state) fail(pipelineError.localizedDescription);
            auto depthStencil = [MTLDepthStencilDescriptor new];
            depthStencil.depthCompareFunction = MTLCompareFunctionAlways;
            depthStencil.depthWriteEnabled = (channels & 2) != 0;
            auto stencilOps = [MTLStencilDescriptor new];
            stencilOps.stencilCompareFunction = MTLCompareFunctionAlways;
            stencilOps.depthStencilPassOperation = channels & 4 ? MTLStencilOperationReplace : MTLStencilOperationKeep;
            depthStencil.frontFaceStencil = depthStencil.backFaceStencil = stencilOps;
            [render setRenderPipelineState:state];
            [render setDepthStencilState:[device newDepthStencilStateWithDescriptor:depthStencil]];
            [render setStencilReferenceValue:23];
            [render setScissorRect:MTLScissorRect{x, y, 1, 1}];
            [render drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
        };
        const auto measure = [&](id<MTLBuffer> destination, bool isLate, uint32_t compareWithPrevious) {
            auto encoder = [commands computeCommandEncoder];
            [encoder setComputePipelineState:isLate ? late : compare];
            [encoder setTexture:color atIndex:0];
            [encoder setBuffer:previous offset:0 atIndex:0];
            [encoder setBuffer:destination offset:0 atIndex:1];
            if (!isLate) {
                [encoder setTexture:depth atIndex:1];
                [encoder setTexture:stencil atIndex:2];
                [encoder setBytes:&compareWithPrevious length:sizeof(compareWithPrevious) atIndex:2];
            }
            [encoder dispatchThreadgroups:MTLSizeMake(2, 2, 1) threadsPerThreadgroup:MTLSizeMake(32, 16, 1)];
            [encoder endEncoding];
        };

        [renderPass(MTLLoadActionClear) endEncoding];
        measure(initial, false, 0);
        auto scene = renderPass(MTLLoadActionLoad);
        markPixel(scene, 5, 5, 1);
        markPixel(scene, 40, 5, 2);
        markPixel(scene, 5, 20, 4);
        markPixel(scene, 40, 20, 7);
        [scene endEncoding];
        measure(result, false, 1);
        auto tail = renderPass(MTLLoadActionLoad);
        markPixel(tail, 6, 20, 1);
        [tail endEncoding];
        measure(result, true, 0);
        [commands commit];
        [commands waitUntilCompleted];
        if (commands.status != MTLCommandBufferStatusCompleted) fail(commands.error.localizedDescription);
        const Tiles expected{{{1, 0, 0, 1, 0}, {0, 1, 0, 1, 0}, {0, 0, 1, 1, 1}, {1, 1, 1, 1, 0}}};
        if (*static_cast<const Tiles*>(initial.contents) != Tiles{} || *static_cast<const Tiles*>(result.contents) != expected)
            fail(@"A known per-sample color, depth or stencil change was missed or attributed to the wrong tile");
        std::puts("{\"focus_passed\":true,\"samples\":4,\"modified_sample\":3,\"tile_counts\":[[1,0,0,1,0],[0,1,0,1,0],[0,0,1,1,1],[1,1,1,1,0]]}");
    }
}
