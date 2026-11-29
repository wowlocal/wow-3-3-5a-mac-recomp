#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include "metal-native-msaa-border.h"

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

constexpr NSUInteger Width = 5120, Height = 2880, Samples = 4, Pixels = Width * Height;
constexpr NSUInteger TileWidth = 32, TileHeight = 16;
constexpr auto Format = MTLPixelFormatRGBA8Unorm;

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static NSData* bytes(NSString* path, NSUInteger count = 0) {
    NSError* error = nil;
    auto data = [NSData dataWithContentsOfFile:path options:NSDataReadingMappedIfSafe error:&error];
    if (!data.length || (count && data.length != count)) fail("Invalid captured glow input", error);
    return data;
}

static id<MTLLibrary> library(id<MTLDevice> device, NSString* source, bool original) {
    NSError* error = nil;
    auto options = [MTLCompileOptions new];
    if (original) {
        options.languageVersion = MTLLanguageVersion3_1;
        options.preserveInvariance = YES;
        options.mathMode = MTLMathModeRelaxed;
    }
    auto lib = [device newLibraryWithSource:source options:options error:&error];
    if (!lib) fail("Unable to compile a Metal glow program", error);
    return lib;
}

static id<MTLTexture> texture(id<MTLDevice> device, NSUInteger width, NSUInteger height, NSUInteger samples,
                              MTLStorageMode storage, MTLTextureUsage usage) {
    auto descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:Format width:width height:height mipmapped:NO];
    descriptor.sampleCount = samples;
    descriptor.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
    descriptor.storageMode = storage;
    descriptor.usage = usage;
    auto result = [device newTextureWithDescriptor:descriptor];
    if (!result) fail("Unable to allocate a native glow attachment");
    return result;
}

struct Output {
    id<MTLTexture> color;
    id<MTLTexture> resolve;
};

struct Glow {
    id<MTLRenderPipelineState> pipeline;
    id<MTLBuffer> vertices, fixed, driver, indices;
    id<MTLTexture> scene, blur;
    NSData* archiveSamples;
    NSUInteger sequence;
};

static id<MTLRenderPipelineState> pipeline(id<MTLDevice> device, id<MTLFunction> vertex, id<MTLFunction> fragment,
                                           MTLVertexDescriptor* layout = nil, bool writeColor = true) {
    auto descriptor = [MTLRenderPipelineDescriptor new];
    descriptor.vertexFunction = vertex;
    descriptor.fragmentFunction = fragment;
    descriptor.vertexDescriptor = layout;
    descriptor.rasterSampleCount = Samples;
    descriptor.colorAttachments[0].pixelFormat = Format;
    if (!writeColor) descriptor.colorAttachments[0].writeMask = MTLColorWriteMaskNone;
    NSError* error = nil;
    auto result = [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
    if (!result) fail("Unable to link the captured glow pipeline", error);
    return result;
}

static NSString* const Utility = @R"MSL(
#include <metal_stdlib>
using namespace metal;
vertex float4 cover(uint i [[vertex_id]]) {
    const float2 corners[] = {float2(-1, -1), float2(3, -1), float2(-1, 3)};
    return float4(corners[i], 0, 1);
}
fragment float4 seed_scene(float4 position [[position]], texture2d<float> source [[texture(0)]]) {
    return source.read(uint2(position.xy));
}
fragment float4 seed_control(uint sample [[sample_id]]) {
    return float4(sample % 2, 1, 0, 0);
}
fragment float4 seed_position_control(float4 position [[position]], uint sample [[sample_id]],
                                       texture2d<float> source [[texture(0)]]) {
    uint2 xy = uint2(position.xy);
    if (xy.x > 0 && xy.y > 0 && xy.x + 1 < source.get_width() && xy.y + 1 < source.get_height())
        return source.read(xy);
    return float4(xy.x % 256, xy.y % 256, sample * 53, (sample + 1) * 31) / 255.0f;
}
kernel void packed_export(texture2d_ms<float> source [[texture(0)]], device uchar4* destination [[buffer(0)]],
                          uint2 position [[thread_position_in_grid]]) {
    destination[position.y * source.get_width() + position.x] =
        uchar4(rint(source.read(uint2(position.x / 4, position.y), position.x % 4) * 255.0f));
}
kernel void compare_samples(texture2d_ms<float> first [[texture(0)]], texture2d_ms<float> next [[texture(1)]],
                            device atomic_uint* count [[buffer(0)]], uint2 position [[thread_position_in_grid]],
                            uint lane [[thread_index_in_simdgroup]]) {
    uint n = 0;
    for (uint sample = 0; sample < 4; ++sample)
        n += any(first.read(position,sample) != next.read(position,sample));
    uint sum = simd_sum(n);
    if (lane == 0 && sum) atomic_fetch_add_explicit(count, sum, memory_order_relaxed);
    bool interior = position.x > 0 && position.y > 0 &&
                    position.x + 1 < first.get_width() && position.y + 1 < first.get_height();
    uint inner = simd_sum(interior ? n : 0);
    if (lane == 0 && inner) atomic_fetch_add_explicit(count + 1, inner, memory_order_relaxed);
}
kernel void copy_border(texture2d_ms<float> source [[texture(0)]], device uint* border [[buffer(0)]],
                        uint i [[thread_position_in_grid]]) {
    uint w = source.get_width(), h = source.get_height();
    uint2 pixel;
    if (i < w) pixel = uint2(i,0);
    else if (i < 2*w) pixel = uint2(i-w,h-1);
    else if (i < 2*w+h) pixel = uint2(0,i-2*w);
    else pixel = uint2(w-1,i-2*w-h);
    for (uint sample = 0; sample < 4; ++sample)
        border[4*i+sample] = pack_float_to_unorm4x8(source.read(pixel,sample));
}
fragment float4 restore_border(float4 position [[position]], uint sample [[sample_id]],
                               const device uint* border [[buffer(0)]], constant uint2& size [[buffer(1)]]) {
    uint2 pixel = uint2(position.xy);
    uint w = size.x, h = size.y;
    uint i = pixel.y == 0 ? pixel.x : pixel.y == h-1 ? w + pixel.x :
             pixel.x == 0 ? 2*w + pixel.y : 2*w + h + pixel.y;
    return unpack_unorm4x8_to_float(border[i*4+sample]);
}
)MSL";

static NSString* const TileBorder = @R"MSL(
#include <metal_stdlib>
#include <metal_imageblocks>
using namespace metal;
struct TileColor {
    half4 color [[color(0)]];
};
void save_pixel(imageblock<TileColor> data, ushort2 xy, device uint* border) {
    for (ushort sample = 0; sample < 4; ++sample)
        border[sample] = pack_float_to_unorm4x8(float4(data.read(xy, sample, imageblock_data_rate::sample).color));
}
kernel void save_tile_border(imageblock<TileColor> data,
                              constant uint2& size [[buffer(1)]], device uint* border [[buffer(0)]],
                              uint2 tile [[threadgroup_position_in_grid]], uint2 tid [[thread_position_in_threadgroup]]) {
    uint lane = tid.x + 16*tid.y;
    uint x = tile.x * 32, y = tile.y * 16;
    if (y == 0) save_pixel(data, ushort2(lane,0), border + (x+lane)*4);
    if (y + 16 == size.y) save_pixel(data, ushort2(lane,15), border + (size.x+x+lane)*4);
    if (lane >= 16) return;
    if (x == 0) save_pixel(data, ushort2(0,lane), border + (2*size.x+y+lane)*4);
    if (x + 32 == size.x) save_pixel(data, ushort2(31,lane), border + (2*size.x+size.y+y+lane)*4);
}
)MSL";

static void wait(id<MTLCommandBuffer> commands) {
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted) fail("The Metal glow replay did not complete", commands.error);
}

int main(int argc, const char** argv) {
    @autoreleasepool {
        bool checkOnly = false, tileHandoff = false, fragmentHandoff = false;
        for (int i = 2; i < argc; ++i) {
            if (!std::strcmp(argv[i],"--check-only")) checkOnly = true;
            else if (!std::strcmp(argv[i],"--tile-handoff")) tileHandoff = true;
            else if (!std::strcmp(argv[i],"--fragment-handoff")) fragmentHandoff = true;
            else fail("usage: metal-native-glow-composite CAPTURE_MANIFEST [--check-only] [--tile-handoff | --fragment-handoff]");
        }
        if (argc < 2 || (tileHandoff && fragmentHandoff)) fail("A manifest and at most one handoff mode are required");
        auto device = MTLCreateSystemDefaultDevice();
        auto queue = [device newCommandQueue];
        if (!queue || ![device supportsTextureSampleCount:Samples]) fail("Native 4× MSAA is required");
        NSError* error = nil;
        NSDictionary* manifest = [NSJSONSerialization JSONObjectWithData:bytes([NSString stringWithUTF8String:argv[1]])
                                                                  options:0 error:&error];
        NSArray* frames = manifest[@"frames"];
        if (frames.count != 4) fail("Expected the four captured glow inputs", error);
        auto utilities = library(device, Utility, false);
        auto cover = [utilities newFunctionWithName:@"cover"];
        auto sceneSeed = pipeline(device, cover, [utilities newFunctionWithName:@"seed_scene"]);
        auto controlSeed = pipeline(device, cover, [utilities newFunctionWithName:@"seed_control"]);
        auto edgeFill = pipeline(device, cover, [utilities newFunctionWithName:@"restore_border"]);
        auto exportPipeline = [device newComputePipelineStateWithFunction:[utilities newFunctionWithName:@"packed_export"] error:&error];
        auto comparePipeline = [device newComputePipelineStateWithFunction:[utilities newFunctionWithName:@"compare_samples"] error:&error];
        auto packed = [device newBufferWithLength:Pixels * 4 options:MTLResourceStorageModeShared];
        auto different = [device newBufferWithLength:2 * sizeof(uint32_t) options:MTLResourceStorageModeShared];
        auto borderPipeline = [device newComputePipelineStateWithFunction:[utilities newFunctionWithName:@"copy_border"] error:&error];
        auto border = [device newBufferWithLength:(2 * Width + 2 * Height) * Samples * sizeof(uint32_t)
                                           options:MTLResourceStorageModePrivate];
        if (!exportPipeline || !comparePipeline || !packed || !different || !borderPipeline || !border)
            fail("Unable to observe and preserve native border samples", error);
        std::array<Output, 2> output;
        for (auto& target : output)
            target = {texture(device, Width, Height, Samples, MTLStorageModePrivate,
                              MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead),
                      texture(device, Width, Height, 1, MTLStorageModeShared, MTLTextureUsageRenderTarget)};
        auto layout = [MTLVertexDescriptor new];
        layout.attributes[16].format = MTLVertexFormatFloat3;
        layout.attributes[18].format = MTLVertexFormatUChar4Normalized;
        layout.attributes[21].format = layout.attributes[22].format = MTLVertexFormatFloat2;
        const std::array<NSUInteger, 4> slots{16,18,21,22}, offsets{0,12,16,24};
        for (unsigned i = 0; i < slots.size(); ++i) {
            layout.attributes[slots[i]].bufferIndex = 20;
            layout.attributes[slots[i]].offset = offsets[i];
        }
        layout.layouts[20].stride = 32;
        auto address = [MTLSamplerDescriptor new];
        address.normalizedCoordinates = NO;
        address.minFilter = address.magFilter = MTLSamplerMinMagFilterLinear;
        address.mipFilter = MTLSamplerMipFilterNotMipmapped;
        address.sAddressMode = address.tAddressMode = MTLSamplerAddressModeClampToEdge;
        auto sampler = [device newSamplerStateWithDescriptor:address];
        const std::array<uint32_t, 2> dimensions{Width,Height};
        const auto inputBuffer = [&](NSString* path, NSUInteger length = 0) {
            auto data = bytes(path, length);
            auto result = [device newBufferWithBytes:data.bytes length:data.length options:MTLResourceStorageModeShared];
            if (!result) fail("Unable to allocate original glow draw data");
            return result;
        };
        const auto inputTexture = [&](NSString* path, NSUInteger width, NSUInteger height) {
            auto data = bytes(path, width * height * 4);
            auto staging = [device newBufferWithBytes:data.bytes length:data.length options:MTLResourceStorageModeShared];
            auto result = texture(device, width, height, 1, MTLStorageModePrivate, MTLTextureUsageShaderRead);
            if (!staging) fail("Unable to allocate a texture upload");
            auto commands = [queue commandBuffer];
            auto upload = [commands blitCommandEncoder];
            [upload copyFromBuffer:staging sourceOffset:0 sourceBytesPerRow:width*4 sourceBytesPerImage:data.length
                         sourceSize:MTLSizeMake(width,height,1) toTexture:result destinationSlice:0 destinationLevel:0
                  destinationOrigin:MTLOriginMake(0,0,0)];
            [upload endEncoding];
            wait(commands);
            return result;
        };
        const auto seed = [&](id<MTLCommandBuffer> commands, const Glow& glow, const Output& target, bool alternate) {
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            pass.colorAttachments[0].texture = target.color;
            pass.colorAttachments[0].loadAction = MTLLoadActionDontCare;
            pass.colorAttachments[0].storeAction = MTLStoreActionStore;
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            [encoder setRenderPipelineState:alternate ? controlSeed : sceneSeed];
            if (!alternate) [encoder setFragmentTexture:glow.scene atIndex:0];
            [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
            [encoder endEncoding];
        };
        const auto copyBorder = [&](id<MTLCommandBuffer> commands, const Output& target,
                                    id<MTLCounterSampleBuffer> counters = nil, NSUInteger offset = 0) {
            auto pass = [MTLComputePassDescriptor computePassDescriptor];
            if (counters) {
                auto sample = pass.sampleBufferAttachments[0];
                sample.sampleBuffer = counters;
                sample.startOfEncoderSampleIndex = offset;
                sample.endOfEncoderSampleIndex = offset + 1;
            }
            auto encoder = [commands computeCommandEncoderWithDescriptor:pass];
            [encoder setComputePipelineState:borderPipeline];
            [encoder setTexture:target.color atIndex:0];
            [encoder setBuffer:border offset:0 atIndex:0];
            [encoder dispatchThreads:MTLSizeMake(2*Width+2*Height,1,1) threadsPerThreadgroup:MTLSizeMake(128,1,1)];
            [encoder endEncoding];
        };
        const auto compose = [&](id<MTLCommandBuffer> commands, const Glow& glow, const Output& target, bool discard,
                                 bool clipped, bool restore = false, id<MTLCounterSampleBuffer> counters = nil,
                                 NSUInteger offset = 0, id<MTLTexture> freshlyResolved = nil) {
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            auto color = pass.colorAttachments[0];
            color.texture = target.color;
            color.resolveTexture = target.resolve;
            color.loadAction = discard ? MTLLoadActionDontCare : MTLLoadActionLoad;
            color.storeAction = MTLStoreActionStoreAndMultisampleResolve;
            if (counters) {
                auto sample = pass.sampleBufferAttachments[0];
                sample.sampleBuffer = counters;
                sample.startOfVertexSampleIndex = offset;
                sample.endOfVertexSampleIndex = offset + 1;
                sample.startOfFragmentSampleIndex = offset + 2;
                sample.endOfFragmentSampleIndex = offset + 3;
            }
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            [encoder setViewport:MTLViewport{0,0,Width,Height,0,1}];
            if (restore) {
                [encoder setRenderPipelineState:edgeFill];
                [encoder setFragmentBuffer:border offset:0 atIndex:0];
                [encoder setFragmentBytes:dimensions.data() length:sizeof(dimensions) atIndex:1];
                drawNativeBorderStrips(encoder,Width,Height);
            }
            [encoder setScissorRect:MTLScissorRect{0,0,Width-(clipped ? 2 : 0),Height}];
            [encoder setRenderPipelineState:glow.pipeline];
            [encoder setFrontFacingWinding:MTLWindingClockwise];
            [encoder setVertexBuffer:glow.driver offset:0 atIndex:1];
            [encoder setVertexBuffer:glow.fixed offset:0 atIndex:2];
            [encoder setVertexBuffer:glow.vertices offset:0 atIndex:20];
            [encoder setFragmentBuffer:glow.fixed offset:0 atIndex:2];
            [encoder setFragmentTexture:freshlyResolved ?: glow.scene atIndex:0];
            [encoder setFragmentTexture:glow.blur atIndex:1];
            [encoder setFragmentSamplerState:sampler atIndex:0];
            [encoder setFragmentSamplerState:sampler atIndex:1];
            [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangleStrip indexCount:4 indexType:MTLIndexTypeUInt16
                               indexBuffer:glow.indices indexBufferOffset:0];
            [encoder endEncoding];
        };
        const auto readback = [&](id<MTLComputePipelineState> state, id<MTLTexture> first, id<MTLTexture> second,
                                  id<MTLBuffer> buffer) {
            auto commands = [queue commandBuffer];
            auto encoder = [commands computeCommandEncoder];
            [encoder setComputePipelineState:state];
            [encoder setTexture:first atIndex:0];
            if (second) [encoder setTexture:second atIndex:1];
            [encoder setBuffer:buffer offset:0 atIndex:0];
            [encoder dispatchThreads:MTLSizeMake(Width,Height,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
            [encoder endEncoding];
            wait(commands);
        };
        const auto compareSamples = [&] {
            std::memset(different.contents, 0, different.length);
            readback(comparePipeline, output[0].color, output[1].color, different);
            const auto* counts = static_cast<const uint32_t*>(different.contents);
            return std::array<uint32_t,2>{counts[0],counts[1]};
        };
        std::array<Glow, 4> inputs;
        std::printf("{\"viewport\":[%lu,%lu],\"msaa\":%lu,\"frames\":[", Width, Height, Samples);
        for (unsigned index = 0; index < inputs.size(); ++index) {
            NSDictionary* frame = frames[index];
            auto& input = inputs[index];
            auto vertex = library(device, [[NSString alloc] initWithData:bytes(frame[@"vertex_source"])
                                                                  encoding:NSUTF8StringEncoding], true);
            auto fragment = library(device, [[NSString alloc] initWithData:bytes(frame[@"fragment_source"])
                                                                    encoding:NSUTF8StringEncoding], true);
            input = {pipeline(device, [vertex newFunctionWithName:@"main0"], [fragment newFunctionWithName:@"main0"], layout),
                     inputBuffer(frame[@"vertices"]), inputBuffer(frame[@"fixed"], 6384), inputBuffer(frame[@"driver"], 16),
                     inputBuffer(frame[@"indices"], 8), inputTexture(frame[@"scene"], Width, Height),
                     inputTexture(frame[@"blur"],1280,720), bytes(frame[@"archive_samples"], Pixels * 4),
                     [frame[@"sequence"] unsignedIntegerValue]};

            auto commands = [queue commandBuffer];
            seed(commands, input, output[0], false);
            seed(commands, input, output[1], true);
            compose(commands, input, output[0], false, false);
            compose(commands, input, output[1], false, false);
            wait(commands);
            const auto loadDiff = compareSamples();
            readback(exportPipeline, output[0].color, nil, packed);
            NSUInteger archiveMismatch = 0, archiveInteriorMismatch = 0;
            const auto* reference = static_cast<const uint32_t*>(input.archiveSamples.bytes);
            const auto* reproduced = static_cast<const uint32_t*>(packed.contents);
            for (NSUInteger y = 0; y < Height; ++y) {
                for (NSUInteger x = 0; x < Width; ++x) {
                    const NSUInteger pixel = y * Width + x;
                    if (reference[pixel] == reproduced[pixel]) continue;
                    ++archiveMismatch;
                    archiveInteriorMismatch += y > 0 && y + 1 < Height && x >= Samples;
                }
            }
            commands = [queue commandBuffer];
            seed(commands, input, output[1], true);
            compose(commands, input, output[1], true, false);
            wait(commands);
            const auto discardDiff = compareSamples();
            std::array<uint32_t, 2> borderDiff{};
            for (bool alternate : {false, true}) {
                commands = [queue commandBuffer];
                seed(commands,input,output[0],alternate);
                seed(commands,input,output[1],alternate);
                compose(commands,input,output[0],false,false);
                copyBorder(commands,output[1]);
                compose(commands,input,output[1],true,false,true);
                wait(commands);
                borderDiff[alternate] = compareSamples()[0];
            }
            commands = [queue commandBuffer];
            seed(commands, input, output[0], false);
            seed(commands, input, output[1], true);
            compose(commands, input, output[0], false, true);
            compose(commands, input, output[1], false, true);
            wait(commands);
            const auto clipped = compareSamples();
            std::printf("%s{\"sequence\":%lu,\"archive_sample_diff\":%lu,\"archive_interior_sample_diff\":%lu,"
                        "\"different_seeds_sample_diff\":%u,\"different_seeds_interior_diff\":%u,"
                        "\"discard_sample_diff\":%u,\"preserved_border_sample_diff\":[%u,%u],"
                        "\"clipped_negative_control_interior_diff\":%u}",
                        index ? "," : "", input.sequence, archiveMismatch, archiveInteriorMismatch, loadDiff[0], loadDiff[1],
                        discardDiff[0], borderDiff[0], borderDiff[1], clipped[1]);
            if (archiveInteriorMismatch || !loadDiff[0] || loadDiff[1] || borderDiff[0] || borderDiff[1] || !clipped[1]) {
                std::printf("],\"eligible\":false}\n");
                return checkOnly ? 0 : 1;
            }
        }
        std::printf("],\"eligible\":true");
        if (tileHandoff || fragmentHandoff) {
            if (![device supportsFamily:MTLGPUFamilyApple7])
                fail("The native GPU lacks tile shaders and memoryless textures");
            auto alternate = pipeline(device, cover, [utilities newFunctionWithName:@"seed_position_control"]);
            id<MTLRenderPipelineState> tile = nil, fragment = nil;
            if (tileHandoff) {
                auto tileLibrary = library(device, TileBorder, false);
                auto tileDescriptor = [MTLTileRenderPipelineDescriptor new];
                tileDescriptor.tileFunction = [tileLibrary newFunctionWithName:@"save_tile_border"];
                tileDescriptor.rasterSampleCount = Samples;
                tileDescriptor.threadgroupSizeMatchesTileSize = NO;
                tileDescriptor.colorAttachments[0].pixelFormat = Format;
                tile = [device newRenderPipelineStateWithTileDescriptor:tileDescriptor
                                                                 options:MTLPipelineOptionNone reflection:nil error:&error];
                if (!tile) fail("The Metal per-sample tile function did not link", error);
            } else {
                auto fragments = library(device, NativeMSAABorderShader, false);
                fragment = pipeline(device, [fragments newFunctionWithName:@"border_cover"],
                                     [fragments newFunctionWithName:@"save_fragment_border"], nil, false);
            }
            auto memoryless = texture(device, Width, Height, Samples, MTLStorageModeMemoryless, MTLTextureUsageRenderTarget);
            std::array<id<MTLTexture>,2> intermediate;
            for (auto& target : intermediate)
                target = texture(device, Width, Height, 1, MTLStorageModeShared, MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
            const auto runHandoff = [&](const Glow& input, bool sparse, bool sampleControl, NSUInteger index) {
                auto commands = [queue commandBuffer];
                auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
                auto color = pass.colorAttachments[0];
                color.texture = sparse ? memoryless : output[index].color;
                color.resolveTexture = intermediate[index];
                color.loadAction = MTLLoadActionDontCare;
                color.storeAction = sparse ? MTLStoreActionMultisampleResolve : MTLStoreActionStoreAndMultisampleResolve;
                if (sparse && tileHandoff) {
                    pass.tileWidth = TileWidth;
                    pass.tileHeight = TileHeight;
                    pass.imageblockSampleLength = tile.imageblockSampleLength;
                }
                auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
                [encoder setRenderPipelineState:sampleControl ? alternate : sceneSeed];
                [encoder setFragmentTexture:input.scene atIndex:0];
                [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
                if (sparse && tileHandoff) {
                    [encoder setRenderPipelineState:tile];
                    [encoder setTileBuffer:border offset:0 atIndex:0];
                    [encoder setTileBytes:dimensions.data() length:sizeof(dimensions) atIndex:1];
                    [encoder dispatchThreadsPerTile:MTLSizeMake(16,2,1)];
                } else if (sparse) {
                    [encoder setRenderPipelineState:fragment];
                    [encoder setFragmentBuffer:border offset:0 atIndex:0];
                    [encoder setFragmentBytes:dimensions.data() length:sizeof(dimensions) atIndex:1];
                    drawNativeBorderStrips(encoder,Width,Height);
                }
                [encoder endEncoding];
                compose(commands,input,output[index],sparse,false,sparse,nil,0,intermediate[index]);
                wait(commands);
                if (commands.GPUEndTime <= commands.GPUStartTime) fail("The two-pass GPU handoff had no GPU timestamps");
                return (commands.GPUEndTime-commands.GPUStartTime)*1000.0;
            };
            const auto compareResolved = [&](id<MTLTexture> first, id<MTLTexture> second) {
                std::vector<uint32_t> a(Pixels), b(Pixels);
                for (unsigned i : {0u,1u})
                    [(i ? second : first) getBytes:(i ? b : a).data() bytesPerRow:Width*4
                                       fromRegion:MTLRegionMake2D(0,0,Width,Height) mipmapLevel:0];
                NSUInteger count = 0;
                for (NSUInteger pixel = 0; pixel < Pixels; ++pixel) count += a[pixel] != b[pixel];
                return count;
            };
            std::printf(",\"handoff_export_mode\":\"%s\",\"tile_handoff_validation\":[",
                        tileHandoff ? "tile" : "border_fragments");
            for (unsigned frame = 0; frame < inputs.size(); ++frame) {
                std::array<NSUInteger,2> scene{}, composite{}, samples{};
                for (bool vary : {false,true}) {
                    runHandoff(inputs[frame],false,vary,0);
                    runHandoff(inputs[frame],true,vary,1);
                    scene[vary] = compareResolved(intermediate[0],intermediate[1]);
                    composite[vary] = compareResolved(output[0].resolve,output[1].resolve);
                    samples[vary] = compareSamples()[0];
                }
                std::printf("%s{\"sequence\":%lu,\"scene_resolved_diff\":[%lu,%lu],"
                            "\"composite_resolved_diff\":[%lu,%lu],\"composite_sample_diff\":[%lu,%lu]}",
                            frame ? "," : "", inputs[frame].sequence, scene[0], scene[1],
                            composite[0], composite[1], samples[0], samples[1]);
                if (scene[0] || scene[1] || composite[0] || composite[1] || samples[0] || samples[1]) {
                    std::printf("],\"tile_handoff_eligible\":false}\n");
                    return checkOnly ? 0 : 1;
                }
            }
            std::printf("],\"tile_handoff_eligible\":true,\"memoryless_scene_bytes\":%lu",memoryless.allocatedSize);
            if (!checkOnly) {
                constexpr unsigned warm = 12, measures = 48;
                std::printf(",\"stage_batches_ms\":[");
                for (unsigned group = 0; group < warm + measures; ++group) {
                    @autoreleasepool {
                        const auto& input = inputs[(group/2)%inputs.size()];
                        const bool reverse = group % 2 != 0;
                        const std::array<bool,4> order{reverse,!reverse,!reverse,reverse};
                        std::array<double,4> gpu{};
                        for (unsigned i = 0; i < order.size(); ++i)
                            gpu[i] = runHandoff(input,order[i],false,0);
                        if (group < warm) continue;
                        std::printf("%s[",group == warm ? "" : ",");
                        for (unsigned i = 0; i < order.size(); ++i)
                            std::printf("%s[%u,%.6f]", i ? "," : "",order[i] ? 2 : 0,gpu[i]);
                        std::printf("]");
                    }
                }
                std::printf("]");
            }
            std::printf("}\n");
            return 0;
        }
        if (checkOnly) {
            std::printf("}\n");
            return 0;
        }

        if (![device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary])
            fail("The native GPU does not support stage timestamp sampling");
        id<MTLCounterSet> timestamps = nil;
        for (id<MTLCounterSet> set in device.counterSets)
            if ([set.name isEqualToString:MTLCommonCounterSetTimestamp]) timestamps = set;
        if (!timestamps) fail("The native Metal GPU has no timestamp set");
        auto descriptor = [MTLCounterSampleBufferDescriptor new];
        descriptor.counterSet = timestamps;
        descriptor.storageMode = MTLStorageModeShared;
        descriptor.sampleCount = 24;
        auto samples = [device newCounterSampleBufferWithDescriptor:descriptor error:&error];
        if (!samples) fail("Unable to allocate timestamp samples", error);
        constexpr unsigned warm = 12, measured = 48;
        std::printf(",\"stage_batches_ms\":[");
        for (unsigned batch = 0; batch < warm + measured; ++batch) {
            @autoreleasepool {
                const auto& input = inputs[(batch/2) % inputs.size()];
                const std::array<bool,4> discard{bool(batch%2), !bool(batch%2), !bool(batch%2), bool(batch%2)};
                auto commands = [queue commandBuffer];
                for (unsigned pass = 0; pass < discard.size(); ++pass) {
                    seed(commands,input,output[0],false);
                    if (discard[pass]) copyBorder(commands,output[0],samples,pass*6);
                    compose(commands,input,output[0],discard[pass],false,discard[pass],samples,pass*6+2);
                }
                MTLTimestamp cpu0, gpu0, cpu1, gpu1;
                [device sampleTimestamps:&cpu0 gpuTimestamp:&gpu0];
                wait(commands);
                [device sampleTimestamps:&cpu1 gpuTimestamp:&gpu1];
                if (gpu1 <= gpu0 || cpu1 <= cpu0) fail("The Metal timestamps were not ordered");
                NSData* results = [samples resolveCounterRange:NSMakeRange(0,descriptor.sampleCount)];
                if (results.length != descriptor.sampleCount*sizeof(MTLCounterResultTimestamp)) fail("Missing stage timestamps");
                if (batch < warm) continue;
                std::printf("%s[", batch == warm ? "" : ",");
                const auto* stamps = static_cast<const MTLCounterResultTimestamp*>(results.bytes);
                const double ms = double(cpu1-cpu0)/double(gpu1-gpu0)/1e6;
                for (unsigned pass = 0; pass < discard.size(); ++pass) {
                    const auto* packet = stamps + pass * 6;
                    const auto* stage = packet + 2;
                    for (unsigned j : {0u,2u})
                        if (stage[j].timestamp < gpu0 || stage[j+1].timestamp > gpu1 || stage[j+1].timestamp <= stage[j].timestamp)
                            fail("A glow stage fell outside its calibrated packet");
                    uint64_t begin = stage[0].timestamp, borderTicks = 0;
                    if (discard[pass]) {
                        if (packet[0].timestamp < gpu0 || packet[1].timestamp <= packet[0].timestamp || packet[1].timestamp > stage[3].timestamp)
                            fail("The native border read did not precede the final store");
                        begin = std::min(begin, packet[0].timestamp);
                        borderTicks = packet[1].timestamp - packet[0].timestamp;
                    }
                    std::printf("%s[%u,%.6f,%.6f,%.6f,%.6f]", pass ? "," : "", discard[pass] ? 2 : 0,
                                (stage[1].timestamp-stage[0].timestamp)*ms,(stage[3].timestamp-stage[2].timestamp)*ms,
                                (stage[3].timestamp-begin)*ms,borderTicks*ms);
                }
                std::printf("]");
            }
        }
        std::printf("],\"border_buffer_bytes\":%lu}\n", border.length);
    }
}
