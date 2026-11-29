/* Compare the original native terrain prefix with a full-precision material cache. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unistd.h>
#include <string>
#include <time.h>
#include <vector>

constexpr NSUInteger Width = 5120, Height = 2880, Samples = 4;
constexpr size_t ImageBytes = Width * Height * 4;

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static NSData* readFile(NSString* path) {
    NSError* error = nil;
    NSData* data = [NSData dataWithContentsOfFile:path options:NSDataReadingMappedIfSafe error:&error];
    if (!data.length) fail("Missing private terrain capture input", error);
    return data;
}

static id<MTLFunction> compile(id<MTLDevice> device, NSString* source, NSString* name) {
    NSError* error = nil;
    auto options = [MTLCompileOptions new];
    options.languageVersion = MTLLanguageVersion3_1;
    options.mathMode = MTLMathModeRelaxed;
    options.preserveInvariance = YES;
    auto library = [device newLibraryWithSource:source options:options error:&error];
    auto function = [library newFunctionWithName:name];
    if (!function) fail("Unable to compile the original captured program", error);
    return function;
}

static NSString* readSource(NSString* path) {
    NSData* bytes = readFile(path);
    return [[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
}

static id<MTLTexture> target(id<MTLDevice> device, MTLPixelFormat format, NSUInteger samples,
                            MTLStorageMode mode, MTLTextureUsage usage) {
    auto descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format width:Width height:Height mipmapped:NO];
    descriptor.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
    descriptor.sampleCount = samples;
    descriptor.storageMode = mode;
    descriptor.usage = usage;
    auto texture = [device newTextureWithDescriptor:descriptor];
    if (!texture) fail("Unable to allocate a native 5K target");
    return texture;
}

static id<MTLTexture> loadMaterial(id<MTLDevice> device, id<MTLCommandQueue> queue, NSDictionary* info, NSString* folder) {
    const NSUInteger width = [info[@"width"] unsignedIntegerValue], height = [info[@"height"] unsignedIntegerValue];
    const NSUInteger levels = [info[@"levels"] unsignedIntegerValue];
    const bool rgba = [info[@"format"] isEqualToString:@"RGBA8"];
    if ((!rgba && ![info[@"format"] isEqualToString:@"BC2"]) || !width || !height || width > 256 || height > 256 ||
        levels != (rgba ? 1 : 9))
        fail("Unexpected material type or dimensions");
    auto raw = readFile([folder stringByAppendingPathComponent:info[@"file"]]);
    auto upload = [device newBufferWithBytes:raw.bytes length:raw.length options:MTLResourceStorageModeShared];
    auto desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:rgba ? MTLPixelFormatRGBA8Unorm : MTLPixelFormatBC2_RGBA
                                                                    width:width height:height mipmapped:levels > 1];
    desc.mipmapLevelCount = levels;
    desc.storageMode = MTLStorageModePrivate;
    desc.usage = MTLTextureUsageShaderRead;
    auto texture = [device newTextureWithDescriptor:desc];
    if (!upload || !texture) fail("Unable to import archived material storage");
    auto commands = [queue commandBuffer];
    auto blit = [commands blitCommandEncoder];
    NSUInteger offset = 0;
    for (NSUInteger mip = 0; mip < levels; ++mip) {
        const auto w = std::max<NSUInteger>(1, width >> mip), h = std::max<NSUInteger>(1, height >> mip);
        const auto row = rgba ? w * 4 : ((w + 3) / 4) * 16;
        const auto size = row * (rgba ? h : ((h + 3) / 4));
        if (offset + size > raw.length) fail("Missing original mip bytes");
        [blit copyFromBuffer:upload sourceOffset:offset sourceBytesPerRow:row sourceBytesPerImage:size
                  sourceSize:MTLSizeMake(w, h, 1) toTexture:texture destinationSlice:0 destinationLevel:mip
           destinationOrigin:MTLOriginMake(0, 0, 0)];
        offset += size;
    }
    [blit endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted || offset != raw.length)
        fail("The original terrain texture could not be uploaded", commands.error);
    return texture;
}

struct Draw {
    std::array<id<MTLRenderPipelineState>, 3> pipelines;
    id<MTLBuffer> vertices, indices, vertexUniforms, fragmentUniforms, driver, fixed;
    std::array<id<MTLTexture>, 5> textures{};
    std::array<id<MTLSamplerState>, 5> samplers{};
    NSUInteger count, textured;
    uint32_t primitiveBase;
    uint32_t program;
};

static id<MTLBuffer> uploadFile(id<MTLDevice> device, NSString* path) {
    NSData* raw = readFile(path);
    auto buffer = [device newBufferWithBytes:raw.bytes length:raw.length options:MTLResourceStorageModeShared];
    if (!buffer) fail("Unable to import original draw inputs");
    return buffer;
}

static const char* debugExport = R"MSL(
#include <metal_stdlib>
using namespace metal;

kernel void replay_export(texture2d_ms<float> samples [[texture(0)]], device uchar4* bytes [[buffer(0)]],
                          constant uint4& laneOrder [[buffer(1)]], uint2 pixel [[thread_position_in_grid]]) {
    if (pixel.x >= samples.get_width() || pixel.y >= samples.get_height()) return;
    const float4 value = samples.read(uint2(pixel.x / 4, pixel.y), laneOrder[pixel.x % 4]);
    bytes[pixel.y * samples.get_width() + pixel.x] = uchar4(rint(saturate(value) * 255.0f));
}

kernel void diff_samples(texture2d_ms<float> before [[texture(0)]], texture2d_ms<float> after [[texture(1)]],
                        depth2d_ms<float> beforeZ [[texture(2)]], depth2d_ms<float> afterZ [[texture(3)]],
                        device uchar2* different [[buffer(0)]], uint2 pixel [[thread_position_in_grid]]) {
    if (pixel.x >= before.get_width() || pixel.y >= before.get_height()) return;
    uint color = 0, depth = 0;
    for (uint i = 0; i < 4; ++i) {
        color += any(before.read(pixel,i) != after.read(pixel,i));
        depth += as_type<uint>(beforeZ.read(pixel,i)) != as_type<uint>(afterZ.read(pixel,i));
    }
    different[pixel.y * before.get_width() + pixel.x] = uchar2(color,depth);
}
kernel void diff_colors(texture2d_ms<float> before [[texture(0)]], texture2d_ms<float> after [[texture(1)]],
                       device uchar2* different [[buffer(0)]], uint2 pixel [[thread_position_in_grid]]) {
    if (pixel.x >= before.get_width() || pixel.y >= before.get_height()) return;
    uint count = 0;
    for (uint sample = 0; sample < 4; ++sample)
        count += any(before.read(pixel, sample) != after.read(pixel, sample));
    different[pixel.y * before.get_width() + pixel.x] = uchar2(count, 0);
}
)MSL";

static std::vector<uint8_t> readColor(id<MTLTexture> color) {
    std::vector<uint8_t> bytes(ImageBytes);
    [color getBytes:bytes.data() bytesPerRow:Width * 4 fromRegion:MTLRegionMake2D(0, 0, Width, Height) mipmapLevel:0];
    return bytes;
}

struct Difference {
    size_t pixels = 0;
    size_t large = 0;
    unsigned maxDelta = 0;
};

static Difference compare(const std::vector<uint8_t>& rendered, NSData* reference) {
    if (reference.length != ImageBytes || rendered.size() != ImageBytes) fail("Unexpected framebuffer shape");
    const auto* b = static_cast<const uint8_t*>(reference.bytes);
    Difference result;
    for (size_t at = 0; at < ImageBytes; at += 4) {
        unsigned delta = 0;
        for (unsigned c = 0; c < 4; ++c) delta = std::max(delta, unsigned(std::abs(int(rendered[at+c]) - int(b[at+c]))));
        result.pixels += delta > 0;
        result.large += delta > 1;
        result.maxDelta = std::max(result.maxDelta, delta);
    }
    return result;
}

int main(int argc, char** argv) {
    @autoreleasepool {
        bool checkOnly = false, depthLifetime = false, producerCost = false;
        for (int i = 3; i < argc; ++i) {
            if (std::strcmp(argv[i], "--check-only") == 0) checkOnly = true;
            else if (std::strcmp(argv[i], "--depth-lifetime") == 0) depthLifetime = true;
            else if (std::strcmp(argv[i], "--producer-cost") == 0) producerCost = true;
            else fail("Unrecognized native terrain probe argument");
        }
        if (argc < 3 || (producerCost && (checkOnly || depthLifetime)))
            fail("usage: metal-native-terrain-cache MANIFEST OUTPUT [--check-only] [--depth-lifetime | --producer-cost]");
        NSError* error = nil;
        NSDictionary* manifest = [NSJSONSerialization JSONObjectWithData:readFile([NSString stringWithUTF8String:argv[1]])
                                                                 options:0 error:&error];
        if (!manifest || [manifest[@"frames"] count] != 4) fail("Expected four audited terrain input sets", error);
        auto device = MTLCreateSystemDefaultDevice();
        auto queue = [device newCommandQueue];
        if (!queue || ![device supportsTextureSampleCount:Samples]) fail("Native 4x MSAA is unavailable");
        NSString* output = [NSString stringWithUTF8String:argv[2]];
        if (![[NSFileManager defaultManager] createDirectoryAtPath:output withIntermediateDirectories:YES attributes:nil error:&error])
            fail("Unable to create private framebuffer output", error);
        NSString* assets = manifest[@"materials"];
        NSDictionary* package = [NSJSONSerialization JSONObjectWithData:readFile([assets stringByAppendingPathComponent:@"materials.json"])
                                                                options:0 error:&error];
        NSDictionary* original = package[@"materials"];
        if (original.count != 140) fail("Unexpected count of bound native terrain textures");
        NSMutableDictionary<NSString*, id<MTLTexture>>* textures = [NSMutableDictionary new];
        for (NSString* key in original) textures[key] = loadMaterial(device, queue, original[key], assets);
        auto sampler = [MTLSamplerDescriptor new];
        sampler.normalizedCoordinates = YES;
        sampler.minFilter = sampler.magFilter = MTLSamplerMinMagFilterLinear;
        sampler.sAddressMode = sampler.tAddressMode = MTLSamplerAddressModeClampToEdge;
        sampler.lodMaxClamp = 1000;
        auto weights = [device newSamplerStateWithDescriptor:sampler];
        sampler.mipFilter = MTLSamplerMipFilterLinear;
        sampler.sAddressMode = sampler.tAddressMode = MTLSamplerAddressModeRepeat;
        sampler.maxAnisotropy = 16;
        auto material = [device newSamplerStateWithDescriptor:sampler];
        auto attributes = [MTLVertexDescriptor new];
        attributes.attributes[3].format = attributes.attributes[16].format = MTLVertexFormatFloat3;
        attributes.attributes[3].bufferIndex = attributes.attributes[16].bufferIndex = 20;
        attributes.attributes[3].offset = 12;
        attributes.layouts[20].stride = 24;

        NSMutableDictionary<NSString*, id<MTLFunction>>* vertexCode = [NSMutableDictionary new], *fragmentCode = [NSMutableDictionary new];
        NSMutableDictionary<NSString*, id<MTLRenderPipelineState>>* pipelines = [NSMutableDictionary new];
        auto depthDesc = [MTLDepthStencilDescriptor new];
        depthDesc.depthCompareFunction = MTLCompareFunctionLessEqual;
        depthDesc.depthWriteEnabled = YES;
        auto depthState = [device newDepthStencilStateWithDescriptor:depthDesc];
        auto multisample = target(device, MTLPixelFormatRGBA8Unorm, Samples, MTLStorageModePrivate,
                                  MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        auto resolved = target(device, MTLPixelFormatRGBA8Unorm, 1, MTLStorageModeShared, MTLTextureUsageRenderTarget);
        auto depth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModePrivate,
                            MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        auto baselineDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModePrivate,
                                    MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        auto baselineSamples = target(device, MTLPixelFormatRGBA8Unorm, Samples, MTLStorageModePrivate,
                                      MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        id<MTLTexture> transientDepth = nil, cacheBlend = nil, cacheKeys = nil, cacheDepth = nil;
        if (depthLifetime) {
            transientDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModeMemoryless,
                                    MTLTextureUsageRenderTarget);
        } else {
            cacheBlend = target(device, MTLPixelFormatRGBA32Float, 1, MTLStorageModePrivate,
                                MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
            cacheKeys = target(device, MTLPixelFormatRG32Uint, 1, MTLStorageModePrivate,
                               MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
            cacheDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, 1, MTLStorageModePrivate,
                                MTLTextureUsageRenderTarget);
        }
        const auto render = [&](id<MTLCommandBuffer> commands, const std::vector<Draw>& draws, unsigned mode,
                                uint32_t policy, bool captureSamples, id<MTLCounterSampleBuffer> counterBuffer = nil,
                                NSUInteger counterOffset = 0, NSString* label = nil) {
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            const bool build = !depthLifetime && mode == 1;
            const bool read = !depthLifetime && mode == 2;
            pass.colorAttachments[0].texture = build ? cacheBlend :
                                                 mode == 0 && captureSamples ? baselineSamples : multisample;
            pass.colorAttachments[0].loadAction = MTLLoadActionClear;
            pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
            if (build) {
                pass.colorAttachments[0].storeAction = MTLStoreActionStore;
                pass.colorAttachments[1].texture = cacheKeys;
                pass.colorAttachments[1].loadAction = MTLLoadActionClear;
                pass.colorAttachments[1].clearColor = MTLClearColorMake(0, 0, 0, 0);
                pass.colorAttachments[1].storeAction = MTLStoreActionStore;
            } else {
                pass.colorAttachments[0].resolveTexture = resolved;
                pass.colorAttachments[0].storeAction = captureSamples ? MTLStoreActionStoreAndMultisampleResolve :
                                                                       MTLStoreActionMultisampleResolve;
            }
            auto boundDepth = depth;
            if (depthLifetime) {
                if (mode == 2) boundDepth = transientDepth;
            } else if (build) {
                boundDepth = cacheDepth;
            } else if (mode == 0 && captureSamples) {
                boundDepth = baselineDepth;
            }
            pass.depthAttachment.texture = pass.stencilAttachment.texture = boundDepth;
            pass.depthAttachment.loadAction = pass.stencilAttachment.loadAction = MTLLoadActionClear;
            const bool storeDepth = depthLifetime ? mode == 0 : captureSamples;
            pass.depthAttachment.storeAction = storeDepth ? MTLStoreActionStore : MTLStoreActionDontCare;
            pass.stencilAttachment.storeAction = depthLifetime && mode == 0 ? MTLStoreActionStore : MTLStoreActionDontCare;
            if (counterBuffer) {
                auto counter = pass.sampleBufferAttachments[0];
                counter.sampleBuffer = counterBuffer;
                counter.startOfVertexSampleIndex = counterOffset;
                counter.endOfVertexSampleIndex = counterOffset + 1;
                counter.startOfFragmentSampleIndex = counterOffset + 2;
                counter.endOfFragmentSampleIndex = counterOffset + 3;
            }
            pass.depthAttachment.clearDepth = 1.0;
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            if (label) encoder.label = label;
            [encoder setDepthStencilState:depthState];
            [encoder setFrontFacingWinding:MTLWindingClockwise];
            [encoder setCullMode:MTLCullModeBack];
            if (read) {
                [encoder setFragmentTexture:cacheBlend atIndex:5];
                [encoder setFragmentTexture:cacheKeys atIndex:6];
            }
            for (const auto& draw : draws) {
                [encoder setRenderPipelineState:draw.pipelines[depthLifetime ? 0 : mode]];
                [encoder setVertexBuffer:draw.vertexUniforms offset:0 atIndex:0];
                [encoder setVertexBuffer:draw.driver offset:0 atIndex:1];
                [encoder setVertexBuffer:draw.vertices offset:0 atIndex:20];
                [encoder setFragmentBuffer:draw.fragmentUniforms offset:0 atIndex:0];
                [encoder setFragmentBuffer:draw.fixed offset:0 atIndex:2];
                if (!depthLifetime && mode) {
                    const std::array<uint32_t, 2> options{draw.primitiveBase, policy};
                    [encoder setFragmentBytes:options.data() length:sizeof(options) atIndex:3];
                }
                for (NSUInteger i = 0; i < draw.textured; ++i) {
                    [encoder setFragmentTexture:draw.textures[i] atIndex:i];
                    [encoder setFragmentSamplerState:draw.samplers[i] atIndex:i];
                }
                [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:draw.count indexType:MTLIndexTypeUInt32
                                     indexBuffer:draw.indices indexBufferOffset:0];
            }
            [encoder endEncoding];
        };
        const auto renderOne = [&](const std::vector<Draw>& draws, unsigned mode, unsigned policy, bool keepSamples) {
            auto commands = [queue commandBuffer];
            render(commands, draws, mode, policy, keepSamples);
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted)
                fail("The native terrain draw list failed", commands.error);
            return commands.GPUEndTime-commands.GPUStartTime;
        };
        auto exportFunction = compile(device,[NSString stringWithUTF8String:debugExport],@"replay_export");
        auto exportPipeline = [device newComputePipelineStateWithFunction:exportFunction error:&error];
        auto exportBuffer = [device newBufferWithLength:ImageBytes options:MTLResourceStorageModeShared];
        if (!exportPipeline || !exportBuffer) fail("Unable to compare the original debugger sample view", error);
        auto compareFunction = compile(device, [NSString stringWithUTF8String:debugExport],
                                       depthLifetime ? @"diff_colors" : @"diff_samples");
        auto comparePipeline = [device newComputePipelineStateWithFunction:compareFunction error:&error];
        auto mismatchBuffer = [device newBufferWithLength:Width * Height * 2 options:MTLResourceStorageModeShared];
        if (!comparePipeline || !mismatchBuffer) fail("Unable to compare native multisample color and depth", error);
        const auto mismatchedSamples = [&] {
            auto commands = [queue commandBuffer];
            auto encoder = [commands computeCommandEncoder];
            [encoder setComputePipelineState:comparePipeline];
            [encoder setTexture:baselineSamples atIndex:0];
            [encoder setTexture:multisample atIndex:1];
            if (!depthLifetime) {
                [encoder setTexture:baselineDepth atIndex:2];
                [encoder setTexture:depth atIndex:3];
            }
            [encoder setBuffer:mismatchBuffer offset:0 atIndex:0];
            [encoder dispatchThreads:MTLSizeMake(Width,Height,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
            [encoder endEncoding];
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted)
                fail("Unable to read per-sample pixel and depth matches", commands.error);
            std::array<uint64_t, 2> different{};
            const auto* values = static_cast<const uint8_t*>(mismatchBuffer.contents);
            for (size_t i = 0; i < Width*Height; ++i) {
                different[0] += values[2*i];
                different[1] += values[2*i+1];
            }
            return different;
        };
        std::printf("{\"viewport\":[%lu,%lu],\"msaa\":%lu,\"frames\":[",Width,Height,Samples);
        unsigned counter = 0;
        uint64_t mismatch = 0, forcedFallbackMismatch = 0;
        size_t hitPixels = 0, poisonedPixels = 0;
        double buildMs = 0;
        std::vector<std::vector<Draw>> scenes;
        for (NSDictionary* frame in manifest[@"frames"]) {
            std::vector<Draw> draws;
            for (NSDictionary* row in frame[@"draws"]) {
                NSString* vertex = row[@"vertex_source"];
                NSString* program = [row[@"program"] stringValue];
                Draw draw{};
                draw.program = [row[@"program"] unsignedIntValue];
                if (!vertexCode[vertex]) vertexCode[vertex] = compile(device, readSource(vertex), @"main0");
                NSArray<NSString*>* stages = @[@"fragment_sources", @"writer_sources", @"reader_sources"];
                const unsigned programsNeeded = depthLifetime || producerCost ? 1 : 3;
                for (unsigned mode = 0; mode < programsNeeded; ++mode) {
                    NSString* key = [NSString stringWithFormat:@"%@-%@-%u", vertex.lastPathComponent, program, mode];
                    auto pipeline = pipelines[key];
                    if (!pipeline) {
                        NSString* fragmentKey = [NSString stringWithFormat:@"%@-%u", program, mode];
                        if (!fragmentCode[fragmentKey])
                            fragmentCode[fragmentKey] = compile(device, readSource(manifest[stages[mode]][program]), @"main0");
                        auto descriptor = [MTLRenderPipelineDescriptor new];
                        descriptor.vertexFunction = vertexCode[vertex];
                        descriptor.fragmentFunction = fragmentCode[fragmentKey];
                        descriptor.vertexDescriptor = attributes;
                        descriptor.rasterSampleCount = mode == 1 ? 1 : Samples;
                        descriptor.colorAttachments[0].pixelFormat = mode == 1 ? MTLPixelFormatRGBA32Float : MTLPixelFormatRGBA8Unorm;
                        if (mode == 1) descriptor.colorAttachments[1].pixelFormat = MTLPixelFormatRG32Uint;
                        descriptor.depthAttachmentPixelFormat = descriptor.stencilAttachmentPixelFormat = MTLPixelFormatDepth32Float_Stencil8;
                        pipeline = [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
                        if (!pipeline) fail("Unable to build the original or cached terrain render pipeline", error);
                        pipelines[key] = pipeline;
                    }
                    draw.pipelines[mode] = pipeline;
                }
                draw.vertices = uploadFile(device, row[@"original_vertices"]);
                draw.indices = uploadFile(device, row[@"indices"]);
                draw.vertexUniforms = uploadFile(device, row[@"vertex_uniforms"]);
                draw.fragmentUniforms = uploadFile(device, row[@"default_uniforms"]);
                draw.driver = uploadFile(device, row[@"driver"]);
                draw.fixed = uploadFile(device, row[@"fixed_uniforms"]);
                draw.count = [row[@"index_count"] unsignedIntegerValue];
                draw.textured = [row[@"slots"] count];
                draw.primitiveBase = [row[@"base_primitive"] unsignedIntValue];
                if (draw.count % 3 || draw.count * 4 != draw.indices.length || draw.vertices.length % 24 ||
                    draw.textured < 3 || draw.textured > 5 || draw.driver.length != 16 || draw.fixed.length != 6384)
                    fail("The original terrain draw has a different input layout");
                for (NSUInteger i = 0; i < draw.textured; ++i) {
                    const auto name = [row[@"slots"][i] stringValue];
                    draw.textures[i] = textures[name];
                    const bool weight = [row[@"samplers"][i] isEqualToString:@"@sam3"];
                    if (!draw.textures[i] || weight != (draw.textures[i].pixelFormat == MTLPixelFormatRGBA8Unorm))
                        fail("The original texture or sampler route was rejected");
                    draw.samplers[i] = weight ? weights : material;
                }
                draws.push_back(draw);
            }
            if (draws.size() != 131) fail("The original terrain prefix is incomplete");
            if (!counter && !depthLifetime && !producerCost) buildMs = renderOne(draws, 1, 0, false) * 1000.0;
            renderOne(draws, 0, 0, true);
            const auto colors = readColor(resolved);
            const auto originalImage = readFile(frame[@"resolved_reference"]);
            auto validation = [queue commandBuffer];
            auto compute = [validation computeCommandEncoder];
            [compute setComputePipelineState:exportPipeline];
            [compute setTexture:baselineSamples atIndex:0];
            [compute setBuffer:exportBuffer offset:0 atIndex:0];
            const std::array<uint32_t,4> lanes{0,1,2,3};
            [compute setBytes:lanes.data() length:sizeof(lanes) atIndex:1];
            [compute dispatchThreads:MTLSizeMake(Width,Height,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
            [compute endEncoding];
            [validation commit];
            [validation waitUntilCompleted];
            if (validation.status != MTLCommandBufferStatusCompleted)
                fail("The native multisample witness could not be read", validation.error);
            const auto* capturedSamples = static_cast<const uint8_t*>(exportBuffer.contents);
            std::vector<uint8_t> packed(capturedSamples,capturedSamples+ImageBytes);
            const Difference comparison = compare(packed, originalImage);
            const auto sequence = [frame[@"sequence"] unsignedIntegerValue];
            NSData* witness = [NSData dataWithBytesNoCopy:packed.data() length:packed.size() freeWhenDone:NO];
            NSString* packedPath = [output stringByAppendingPathComponent:[NSString stringWithFormat:@"packed-%lu.rgba",sequence]];
            if (![witness writeToFile:packedPath options:NSDataWritingAtomic error:&error]) fail("Unable to save exact sample data",error);
            NSString* file = [output stringByAppendingPathComponent:[NSString stringWithFormat:@"ref-%lu.rgba", sequence]];
            NSData* captured = [NSData dataWithBytesNoCopy:const_cast<uint8_t*>(colors.data()) length:colors.size() freeWhenDone:NO];
            if (![captured writeToFile:file options:NSDataWritingAtomic error:&error]) fail("Unable to save exact replay readback",error);
            if (producerCost) {
                if (comparison.pixels) fail("The measured original terrain did not match the archived samples");
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu}",
                            counter++ ? "," : "", sequence, comparison.pixels);
                scenes.push_back(std::move(draws));
                continue;
            }
            if (depthLifetime) {
                std::array<uint64_t, 2> sampleDiff{};
                std::array<size_t, 2> pixels{};
                for (unsigned policy : {1u, 2u}) {
                    renderOne(draws, policy, 0, true);
                    pixels[policy - 1] = compare(readColor(resolved), captured).pixels;
                    sampleDiff[policy - 1] = mismatchedSamples()[0];
                    if (pixels[policy - 1] || sampleDiff[policy - 1])
                        fail("Attachment storage changed the original native per-sample color");
                }
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"pixel_diff\":[%zu,%zu],"
                            "\"sample_diff\":[%llu,%llu]}", counter++ ? "," : "", sequence, comparison.pixels,
                            pixels[0], pixels[1], sampleDiff[0], sampleDiff[1]);
                scenes.push_back(std::move(draws));
                continue;
            }
            renderOne(draws, 2, 0, true);
            const auto replay = readColor(resolved);
            const Difference optimized = compare(replay,captured);
            mismatch += optimized.pixels;
            const auto optimizedSamples = mismatchedSamples();
            renderOne(draws, 2, 1, true);
            const Difference forced = compare(readColor(resolved),captured);
            forcedFallbackMismatch += forced.pixels;
            const auto fallbackSamples = mismatchedSamples();
            if (!counter) {
                renderOne(draws, 2, 2, false);
                const auto hints = readColor(resolved);
                for (size_t offset = 1; offset < hints.size(); offset += 4) hitPixels += hints[offset] != 0;
                renderOne(draws, 2, 3, false);
                poisonedPixels = compare(readColor(resolved),captured).pixels;
            }
            if (optimized.pixels || forced.pixels) {
                NSData* output = [NSData dataWithBytes:replay.data() length:replay.size()];
                NSString* location = [file stringByAppendingString:@".optimized"];
                if (![output writeToFile:location options:NSDataWritingAtomic error:&error])
                    fail("Unable to save the nonmatching cache image", error);
            }
            std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"optimized_mismatch\":%zu,"
                        "\"optimized_above_one\":%zu,\"optimized_max_delta\":%u,\"forced_fallback_mismatch\":%zu,"
                        "\"optimized_sample_mismatch\":[%llu,%llu],\"forced_sample_mismatch\":[%llu,%llu]}",
                        counter++ ? "," : "", sequence, comparison.pixels, optimized.pixels, optimized.large,
                        optimized.maxDelta, forced.pixels, optimizedSamples[0], optimizedSamples[1], fallbackSamples[0],
                        fallbackSamples[1]);
            scenes.push_back(std::move(draws));
        }
        if (depthLifetime) {
            std::printf("],\"private_depth_allocated_bytes\":%lu,\"memoryless_allocated_bytes\":%lu",
                        depth.allocatedSize, transientDepth.allocatedSize);
        } else if (producerCost) {
            std::printf("]");
        } else {
            std::printf("],\"cache_construction_ms\":%.6f,\"hit_pixels\":%zu,\"poisoned_pixels\":%zu,"
                        "\"optimized_mismatches\":%llu,\"forced_fallback_mismatches\":%llu",
                        buildMs, hitPixels, poisonedPixels, mismatch, forcedFallbackMismatch);
        }
        if (checkOnly) {
            std::printf("}\n");
            return 0;
        }
        if (producerCost) {
            struct Cost { uint64_t through_encode, through_commit, wall_through_commit; };
            constexpr unsigned warm = 32, count = 128;
            std::array<Cost, count> samples{};
            for (unsigned i = 0; i < warm + count; ++i) {
                @autoreleasepool {
                    const auto& draws = scenes[i % scenes.size()];
                    const uint64_t before = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
                    const uint64_t wall = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
                    auto commands = [queue commandBuffer];
                    render(commands, draws, 0, 0, false);
                    const uint64_t encoded = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
                    [commands commit];
                    const uint64_t wallAfter = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
                    const uint64_t committed = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
                    [commands waitUntilCompleted];
                    if (commands.status != MTLCommandBufferStatusCompleted || encoded <= before || committed < encoded)
                        fail("The measured original terrain producer did not complete", commands.error);
                    if (i >= warm) samples[i - warm] = {encoded - before, committed - before, wallAfter - wall};
                }
            }
            std::printf(",\"original_producer_cost_ns\":[");
            for (unsigned i = 0; i < count; ++i) {
                const auto& row = samples[i];
                std::printf("%s[%llu,%llu,%llu]", i ? "," : "", row.through_encode, row.through_commit,
                            row.wall_through_commit);
            }
            std::printf("]}\n");
            return 0;
        }
        if (![device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary])
            fail("The GPU does not support stage-bounded timestamp sampling");
        id<MTLCounterSet> timestamps = nil;
        for (id<MTLCounterSet> set in device.counterSets)
            if ([set.name isEqualToString:MTLCommonCounterSetTimestamp]) timestamps = set;
        if (!timestamps) fail("The GPU did not expose timestamp counters");
        auto description = [MTLCounterSampleBufferDescriptor new];
        description.counterSet = timestamps;
        description.storageMode = MTLStorageModeShared;
        description.sampleCount = 16;
        auto counters = [device newCounterSampleBufferWithDescriptor:description error:&error];
        if (!counters) fail("Unable to create native stage counters",error);
        const auto orderOf = [depthLifetime](unsigned batch) {
            const unsigned reference = depthLifetime && batch >= 48 ? 1 : 0;
            const unsigned optimized = depthLifetime ? reference + 1 : 2;
            return batch % 2 ? std::array<unsigned, 4>{optimized, reference, reference, optimized}
                             : std::array<unsigned, 4>{reference, optimized, optimized, reference};
        };
        for (unsigned warm = 0; warm < 12; ++warm) {
            @autoreleasepool {
                auto commands = [queue commandBuffer];
                for (unsigned mode : orderOf(warm)) render(commands, scenes[warm % scenes.size()], mode, 0, false);
                [commands commit];
                [commands waitUntilCompleted];
                if (commands.status != MTLCommandBufferStatusCompleted) fail("Native paired warmup failed",commands.error);
            }
        }
        const char* tracePath = std::getenv("TERRAIN_CACHE_TRACE_DIR");
        if (tracePath) {
            NSString* folder = [NSString stringWithUTF8String:tracePath];
            NSString* ready = [folder stringByAppendingPathComponent:@"ready"];
            NSString* go = [folder stringByAppendingPathComponent:@"go"];
            if (![[NSFileManager defaultManager] createFileAtPath:ready contents:[NSData data] attributes:nil])
                fail("The profiler rendezvous could not be created");
            for (unsigned attempt = 0; attempt < 300 && ::access(go.fileSystemRepresentation, F_OK) != 0; ++attempt)
                ::usleep(100000);
            if (::access(go.fileSystemRepresentation, F_OK) != 0)
                fail("The Metal System Trace recorder did not become ready");
        }
        const unsigned batches = depthLifetime ? 96 : 48;
        std::vector<std::array<std::array<double, 2>, 4>> stages(batches);
        for (unsigned batch = 0; batch < batches; ++batch) {
            @autoreleasepool {
                const auto order = orderOf(batch);
                const auto& frame = scenes[(batch/2)%scenes.size()];
                auto commands = [queue commandBuffer];
                for (unsigned i = 0; i < order.size(); ++i) {
                    NSString* label = tracePath ? [NSString stringWithFormat:@"%@ %u %u %u", depthLifetime ? @"terrain-depth" : @"terrain-cache",
                                                                               batch, i, order[i]] : nil;
                    render(commands,frame,order[i],0,false,counters,i*4,label);
                }
                MTLTimestamp cpuBefore, gpuBefore, cpuAfter, gpuAfter;
                [device sampleTimestamps:&cpuBefore gpuTimestamp:&gpuBefore];
                [commands commit];
                [commands waitUntilCompleted];
                [device sampleTimestamps:&cpuAfter gpuTimestamp:&gpuAfter];
                if (commands.status != MTLCommandBufferStatusCompleted || gpuAfter <= gpuBefore || cpuAfter <= cpuBefore)
                    fail("The native stage packet or its clock failed", commands.error);
                NSData* decoded = [counters resolveCounterRange:NSMakeRange(0, description.sampleCount)];
                if (decoded.length != description.sampleCount * sizeof(MTLCounterResultTimestamp))
                    fail("Incomplete paired Metal counter data");
                const auto* values = static_cast<const MTLCounterResultTimestamp*>(decoded.bytes);
                const double msPerTick = (double(cpuAfter - cpuBefore) / double(gpuAfter - gpuBefore)) / 1e6;
                for (unsigned pass = 0; pass < order.size(); ++pass) {
                    for (unsigned stage = 0; stage < 2; ++stage) {
                        const auto start = values[pass*4+stage*2].timestamp;
                        const auto end = values[pass*4+stage*2+1].timestamp;
                        if (start < gpuBefore || end > gpuAfter || end <= start)
                            fail("A stage timestamp escaped its isolated calibrated packet");
                        stages[batch][pass][stage] = (end-start)*msPerTick;
                    }
                }
            }
        }
        std::printf(",\"stage_batches_ms\":[");
        for (unsigned batch = 0; batch < batches; ++batch) {
            const auto order = orderOf(batch);
            std::printf("%s[",batch ? "," : "");
            for (unsigned i = 0; i < order.size(); ++i)
                std::printf("%s[%u,%.6f,%.6f]",i ? "," : "",order[i],stages[batch][i][0],stages[batch][i][1]);
            std::printf("]");
        }
        if (tracePath) ::sleep(8);
        std::printf("]}\n");
    }
}
