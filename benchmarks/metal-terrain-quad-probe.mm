#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <cstdio>
#include <cstdint>

int main() {
    @autoreleasepool {
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        if (!device || ![device supportsTextureSampleCount:4]) return 1;
        NSString* source = [NSString stringWithUTF8String:R"MSL(
#include <metal_stdlib>
using namespace metal;
vertex float4 cover(uint index [[vertex_id]]) {
    constexpr float2 xy[] = {float2(-1,-1),float2(3,-1),float2(-1,3)};
    return float4(xy[index],0,1);
}
fragment half4 characterize(float4 position [[position]], uint lane [[thread_index_in_simdgroup]]) {
    const bool helper = simd_is_helper_thread();
    const uint base = lane & ~3u;
    const bool weighted = (uint(position.x) / 16) & 1u;
    const auto active = (simd_vote::vote_t)simd_ballot(!helper);
    const auto nonzero = (simd_vote::vote_t)simd_ballot(weighted);
    const uint lane1 = quad_shuffle_xor(lane, 1u), lane2 = quad_shuffle_xor(lane, 2u);
    const bool complete = !helper && ((active >> base) & 15) == 15;
    const bool skip = complete && ((nonzero >> base) & 15) == 0;
    const bool misgrouped = complete && (lane1 != (lane ^ 1u) || lane2 != (lane ^ 2u));
    return half4(skip, complete, misgrouped, 1);
}
)MSL"];
        NSError* error = nil;
        MTLCompileOptions* compile = [MTLCompileOptions new];
        compile.languageVersion = MTLLanguageVersion3_1;
        id<MTLLibrary> library = [device newLibraryWithSource:source options:compile error:&error];
        if (!library) { std::fprintf(stderr, "%s\n", error.localizedDescription.UTF8String); return 2; }
        MTLRenderPipelineDescriptor* desc = [MTLRenderPipelineDescriptor new];
        desc.vertexFunction = [library newFunctionWithName:@"cover"];
        desc.fragmentFunction = [library newFunctionWithName:@"characterize"];
        desc.rasterSampleCount = 4;
        desc.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
        id<MTLRenderPipelineState> state = [device newRenderPipelineStateWithDescriptor:desc error:&error];
        if (!state) return 3;
        const NSUInteger width = 256, height = 128;
        MTLTextureDescriptor* texture = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
            width:width height:height mipmapped:NO];
        texture.storageMode = MTLStorageModeShared;
        texture.usage = MTLTextureUsageRenderTarget;
        id<MTLTexture> resolved = [device newTextureWithDescriptor:texture];
        texture.storageMode = MTLStorageModePrivate;
        texture.textureType = MTLTextureType2DMultisample;
        texture.sampleCount = 4;
        id<MTLTexture> multisampled = [device newTextureWithDescriptor:texture];
        if (!resolved || !multisampled) return 4;
        MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
        pass.colorAttachments[0].texture = multisampled;
        pass.colorAttachments[0].resolveTexture = resolved;
        pass.colorAttachments[0].loadAction = MTLLoadActionClear;
        pass.colorAttachments[0].storeAction = MTLStoreActionMultisampleResolve;
        id<MTLCommandQueue> queue = [device newCommandQueue];
        id<MTLCommandBuffer> buffer = [queue commandBuffer];
        id<MTLRenderCommandEncoder> encoder = [buffer renderCommandEncoderWithDescriptor:pass];
        [encoder setRenderPipelineState:state];
        [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
        [encoder endEncoding];
        [buffer commit];
        [buffer waitUntilCompleted];
        if (buffer.status != MTLCommandBufferStatusCompleted) return 5;
        uint8_t pixels[256*128*4];
        [resolved getBytes:pixels bytesPerRow:width*4 fromRegion:MTLRegionMake2D(0,0,width,height) mipmapLevel:0];
        unsigned skipped=0, complete=0, mismatch=0;
        for (size_t i=0; i < width*height; ++i) {
            skipped += pixels[4*i] == 255;
            complete += pixels[4*i+1] == 255;
            mismatch += pixels[4*i+2] != 0;
        }
        std::printf("%s, samples=4, pixels=%lu, complete=%u, skipped=%u, inconsistent=%u\n",
                    device.name.UTF8String, width*height, complete, skipped, mismatch);
        return mismatch || complete != width*height || skipped != width*height/2;
    }
}
