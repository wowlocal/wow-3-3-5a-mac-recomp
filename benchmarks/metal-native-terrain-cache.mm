/* Compare the original native terrain prefix with a full-precision material cache. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include "metal-native-msaa-border.h"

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
    id<MTLBuffer> visibleIndices;
    std::array<id<MTLTexture>, 5> textures{};
    std::array<id<MTLSamplerState>, 5> samplers{};
    NSUInteger count, textured, visibleCount = 0;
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
kernel void diff_visibility(texture2d_ms<float> before [[texture(0)]], texture2d_ms<float> after [[texture(1)]],
                           depth2d_ms<float> beforeZ [[texture(2)]], depth2d_ms<float> afterZ [[texture(3)]],
                           texture2d_ms<uint> beforeS [[texture(4)]], texture2d_ms<uint> afterS [[texture(5)]],
                           device uchar* different [[buffer(0)]], uint2 pixel [[thread_position_in_grid]]) {
    if (pixel.x >= before.get_width() || pixel.y >= before.get_height()) return;
    uint color = 0, depth = 0, stencil = 0;
    for (uint sample = 0; sample < 4; ++sample) {
        color += any(before.read(pixel,sample) != after.read(pixel,sample));
        depth += as_type<uint>(beforeZ.read(pixel,sample)) != as_type<uint>(afterZ.read(pixel,sample));
        stencil += beforeS.read(pixel,sample).r != afterS.read(pixel,sample).r;
    }
    const uint offset = 3 * (pixel.y * before.get_width() + pixel.x);
    different[offset] = uchar(color);
    different[offset + 1] = uchar(depth);
    different[offset + 2] = uchar(stencil);
}

kernel void diff_border_handoff(texture2d_ms<float> before [[texture(0)]],
                               depth2d_ms<float> beforeZ [[texture(2)]], depth2d_ms<float> afterZ [[texture(3)]],
                               texture2d_ms<uint> beforeS [[texture(4)]], texture2d_ms<uint> afterS [[texture(5)]],
                               device uchar* different [[buffer(0)]], const device uint* border [[buffer(1)]],
                               uint2 pixel [[thread_position_in_grid]]) {
    const uint w = before.get_width(), h = before.get_height();
    const bool edge = pixel.x == 0 || pixel.y == 0 || pixel.x+1 == w || pixel.y+1 == h;
    uint i = pixel.y == 0 ? pixel.x : pixel.y+1 == h ? w + pixel.x :
             pixel.x == 0 ? 2*w + pixel.y : 2*w + h + pixel.y;
    uint color = 0, depth = 0, stencil = 0;
    for (uint sample = 0; sample < 4; ++sample) {
        if (edge) color += pack_float_to_unorm4x8(before.read(pixel,sample)) != border[i*4+sample];
        depth += as_type<uint>(beforeZ.read(pixel,sample)) != as_type<uint>(afterZ.read(pixel,sample));
        stencil += beforeS.read(pixel,sample).r != afterS.read(pixel,sample).r;
    }
    const uint offset = 3 * (pixel.y*w + pixel.x);
    different[offset] = uchar(color);
    different[offset+1] = uchar(depth);
    different[offset+2] = uchar(stencil);
}

// Resample a rasterization-rate-mapped physical image back to the 5K screen.
vertex float4 rate_map_cover(uint i [[vertex_id]]) {
    const float2 corners[] = {float2(-1, -1), float2(3, -1), float2(-1, 3)};
    return float4(corners[i], 0, 1);
}
fragment float4 rate_map_unmap(float4 position [[position]], constant rasterization_rate_map_data& data [[buffer(0)]],
                               texture2d<float> physical [[texture(0)]], sampler linear [[sampler(0)]]) {
    rasterization_rate_map_decoder decoder(data);
    const float2 at = decoder.map_screen_to_physical_coordinates(position.xy);
    return physical.sample(linear, at / float2(physical.get_width(), physical.get_height()), level(0));
}

fragment uint visible_owner(uint primitive [[primitive_id]], constant uint& base [[buffer(0)]]) {
    return base + primitive + 1;
}

kernel void collect_owners(texture2d_ms<uint> owners [[texture(0)]], device atomic_uint* flags [[buffer(0)]],
                           constant uint& primitives [[buffer(1)]], uint2 pixel [[thread_position_in_grid]]) {
    for (uint sample = 0; sample < 4; ++sample) {
        uint owner = owners.read(pixel, sample).r;
        if (!owner) continue;
        if (owner > primitives) {
            atomic_store_explicit(flags + (primitives + 31) / 32, 1, memory_order_relaxed);
            continue;
        }
        uint index = owner - 1;
        uint bit = 1u << (index % 32);
        if ((atomic_load_explicit(flags + index / 32, memory_order_relaxed) & bit) == 0)
            atomic_fetch_or_explicit(flags + index / 32, bit, memory_order_relaxed);
    }
}
)MSL";

static id<MTLBuffer> collectOwners(id<MTLDevice> device, id<MTLCommandQueue> queue,
                                   id<MTLTexture> owners, uint32_t triangles) {
    auto function = compile(device, [NSString stringWithUTF8String:debugExport], @"collect_owners");
    NSError* error = nil;
    auto pipeline = [device newComputePipelineStateWithFunction:function error:&error];
    const auto words = (triangles + 31) / 32;
    auto flags = [device newBufferWithLength:(words + 1) * sizeof(uint32_t) options:MTLResourceStorageModeShared];
    if (!pipeline || !flags) fail("Unable to build the terrain visibility readback", error);
    std::memset(flags.contents, 0, flags.length);
    auto commands = [queue commandBuffer];
    auto encoder = [commands computeCommandEncoder];
    [encoder setComputePipelineState:pipeline];
    [encoder setTexture:owners atIndex:0];
    [encoder setBuffer:flags offset:0 atIndex:0];
    [encoder setBytes:&triangles length:sizeof(triangles) atIndex:1];
    [encoder dispatchThreads:MTLSizeMake(Width, Height, 1) threadsPerThreadgroup:MTLSizeMake(16, 8, 1)];
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted || static_cast<const uint32_t*>(flags.contents)[words])
        fail("The per-sample terrain owner lay outside the original index stream", commands.error);
    return flags;
}

struct VisibilityCounts {
    NSUInteger draws = 0;
    NSUInteger owners = 0;
    NSUInteger submitted = 0;
};

static VisibilityCounts retainVisibleTriangles(id<MTLDevice> device, std::vector<Draw>& draws,
                                                id<MTLBuffer> ownership, bool wholeDraws) {
    const auto* flags = static_cast<const uint32_t*>(ownership.contents);
    VisibilityCounts counts;
    for (auto& draw : draws) {
        const auto* full = static_cast<const uint32_t*>(draw.indices.contents);
        std::vector<uint32_t> filtered;
        for (NSUInteger triangle = 0; triangle < draw.count / 3; ++triangle) {
            const auto index = draw.primitiveBase + triangle;
            if ((index / 32 + 1) * sizeof(uint32_t) >= ownership.length)
                fail("A terrain draw exceeded the cached primitive range");
            if (flags[index / 32] & (1u << (index % 32)))
                filtered.insert(filtered.end(), full + triangle * 3, full + (triangle + 1) * 3);
        }
        if (filtered.empty()) continue;
        draw.visibleCount = wholeDraws ? draw.count : filtered.size();
        draw.visibleIndices = draw.visibleCount == draw.count ? draw.indices :
            [device newBufferWithBytes:filtered.data() length:filtered.size() * sizeof(uint32_t)
                               options:MTLResourceStorageModeShared];
        if (!draw.visibleIndices) fail("Unable to upload the retained terrain triangles");
        ++counts.draws;
        counts.owners += filtered.size() / 3;
        counts.submitted += draw.visibleCount / 3;
    }
    return counts;
}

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
        bool checkOnly = false, depthLifetime = false, producerCost = false, reuseDepth = false;
        bool pruneTriangles = false, pruneDraws = false, borderHandoff = false, samplerPolicy = false, rateMapPolicy = false;
        float candidateAnisotropy = 16, candidateBias = 0, peripheralRate = 0.5f;
        NSDictionary* altFragments = nil;
        for (int i = 3; i < argc; ++i) {
            if (std::strcmp(argv[i], "--check-only") == 0) checkOnly = true;
            else if (std::strcmp(argv[i], "--depth-lifetime") == 0) depthLifetime = true;
            else if (std::strcmp(argv[i], "--producer-cost") == 0) producerCost = true;
            else if (std::strcmp(argv[i], "--reuse-depth") == 0) reuseDepth = true;
            else if (std::strcmp(argv[i], "--prune-visibility") == 0) pruneTriangles = true;
            else if (std::strcmp(argv[i], "--prune-draws") == 0) pruneDraws = true;
            else if (std::strcmp(argv[i], "--border-handoff") == 0) borderHandoff = true;
            else if (std::strcmp(argv[i], "--sampler") == 0 && i + 2 < argc) {
                samplerPolicy = true;
                candidateAnisotropy = std::strtof(argv[++i], nullptr);
                candidateBias = std::strtof(argv[++i], nullptr);
            } else if (std::strcmp(argv[i], "--alt-fragments") == 0 && i + 1 < argc) {
                // Program number to replacement fragment source, used only by the candidate arm.
                NSError* altError = nil;
                altFragments = [NSJSONSerialization JSONObjectWithData:readFile([NSString stringWithUTF8String:argv[++i]])
                                                               options:0 error:&altError];
                if (![altFragments isKindOfClass:[NSDictionary class]]) fail("Invalid replacement fragment map", altError);
            } else if (std::strcmp(argv[i], "--rate-map") == 0 && i + 1 < argc) {
                rateMapPolicy = true;
                peripheralRate = std::strtof(argv[++i], nullptr);
            }
            else fail("Unrecognized native terrain probe argument");
        }
        const unsigned modes = depthLifetime + producerCost + reuseDepth + pruneTriangles + pruneDraws + borderHandoff +
                               samplerPolicy + rateMapPolicy + (altFragments != nil);
        if (argc < 3 || modes > 1 || (producerCost && checkOnly) || candidateAnisotropy < 1 || candidateAnisotropy > 16 ||
            peripheralRate <= 0 || peripheralRate > 1)
            fail("usage: metal-native-terrain-cache MANIFEST OUTPUT [--check-only] [--depth-lifetime | --reuse-depth | --prune-visibility | --prune-draws | --producer-cost | --border-handoff | --sampler ANISOTROPY LOD_BIAS | --rate-map PERIPHERAL_RATE]");
        const bool qualityPolicy = samplerPolicy || rateMapPolicy || altFragments;
        const bool materialCache = modes == 0;
        const bool pruneVisibility = pruneTriangles || pruneDraws;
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
        id<MTLSamplerState> candidateMaterial = nil;
        if (samplerPolicy) {
            // Only the 16x anisotropic material route changes; weight masks keep their original sampler.
            sampler.maxAnisotropy = static_cast<NSUInteger>(candidateAnisotropy);
            if (@available(macOS 26.0, *)) sampler.lodBias = candidateBias;
            else if (candidateBias != 0) fail("Sampler LOD bias needs macOS 26");
            candidateMaterial = [device newSamplerStateWithDescriptor:sampler];
            sampler.maxAnisotropy = 16;
            sampler.lodBias = 0;
        }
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
        id<MTLDepthStencilState> readOnlyDepth = nil;
        if (reuseDepth) {
            depthDesc.depthWriteEnabled = NO;
            readOnlyDepth = [device newDepthStencilStateWithDescriptor:depthDesc];
            if (!readOnlyDepth) fail("Unable to configure read-only Metal depth");
        }
        auto multisample = target(device, MTLPixelFormatRGBA8Unorm, Samples, MTLStorageModePrivate,
                                  MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        auto resolved = target(device, MTLPixelFormatRGBA8Unorm, 1, MTLStorageModeShared, MTLTextureUsageRenderTarget);
        MTLTextureUsage depthUsage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead;
        if (reuseDepth || pruneVisibility || borderHandoff) depthUsage |= MTLTextureUsagePixelFormatView;
        auto depth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModePrivate, depthUsage);
        auto baselineDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModePrivate, depthUsage);
        auto baselineSamples = target(device, MTLPixelFormatRGBA8Unorm, Samples, MTLStorageModePrivate,
                                      MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
        id<MTLTexture> transientDepth = nil, cacheBlend = nil, cacheKeys = nil, cacheDepth = nil, ownerTexture = nil;
        id<MTLFunction> ownerFragment = nil;
        id<MTLTexture> memorylessColor = nil;
        id<MTLRenderPipelineState> borderPipeline = nil;
        id<MTLDepthStencilState> borderDepthStencil = nil;
        id<MTLBuffer> border = nil;
        id<MTLRasterizationRateMap> rateMap = nil;
        id<MTLTexture> physicalColor = nil, physicalResolved = nil, physicalDepth = nil;
        id<MTLRenderPipelineState> unmapPipeline = nil;
        id<MTLBuffer> rateMapData = nil;
        id<MTLSamplerState> unmapSampler = nil;
        MTLSize physicalSize{};
        if (rateMapPolicy) {
            if (![device supportsRasterizationRateMapWithLayerCount:1]) fail("Rasterization rate maps are unavailable");
            // Five zones per axis: full rate in the middle three fifths, reduced rate in the outer zones.
            const std::array<float, 5> rates{peripheralRate, 1.0f, 1.0f, 1.0f, peripheralRate};
            auto layer = [[MTLRasterizationRateLayerDescriptor alloc] initWithSampleCount:MTLSizeMake(5, 5, 0)
                                                                              horizontal:rates.data() vertical:rates.data()];
            auto mapDesc = [MTLRasterizationRateMapDescriptor rasterizationRateMapDescriptorWithScreenSize:MTLSizeMake(Width, Height, 0)
                                                                                                     layer:layer];
            rateMap = [device newRasterizationRateMapWithDescriptor:mapDesc];
            if (!rateMap) fail("Unable to build the rasterization rate map");
            physicalSize = [rateMap physicalSizeForLayer:0];
            const auto sized = [&](MTLPixelFormat format, NSUInteger samples, MTLTextureUsage usage) {
                auto d = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format width:physicalSize.width
                                                                          height:physicalSize.height mipmapped:NO];
                d.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
                d.sampleCount = samples;
                d.storageMode = MTLStorageModePrivate;
                d.usage = usage;
                auto t = [device newTextureWithDescriptor:d];
                if (!t) fail("Unable to allocate rate-mapped physical storage");
                return t;
            };
            physicalColor = sized(MTLPixelFormatRGBA8Unorm, Samples, MTLTextureUsageRenderTarget);
            physicalResolved = sized(MTLPixelFormatRGBA8Unorm, 1, MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
            physicalDepth = sized(MTLPixelFormatDepth32Float_Stencil8, Samples, MTLTextureUsageRenderTarget);
            const auto sizeAndAlign = rateMap.parameterBufferSizeAndAlign;
            rateMapData = [device newBufferWithLength:sizeAndAlign.size options:MTLResourceStorageModeShared];
            [rateMap copyParameterDataToBuffer:rateMapData offset:0];
            auto descriptor = [MTLRenderPipelineDescriptor new];
            descriptor.vertexFunction = compile(device, [NSString stringWithUTF8String:debugExport], @"rate_map_cover");
            descriptor.fragmentFunction = compile(device, [NSString stringWithUTF8String:debugExport], @"rate_map_unmap");
            descriptor.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
            unmapPipeline = [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
            auto linear = [MTLSamplerDescriptor new];
            linear.minFilter = linear.magFilter = MTLSamplerMinMagFilterLinear;
            linear.sAddressMode = linear.tAddressMode = MTLSamplerAddressModeClampToEdge;
            unmapSampler = [device newSamplerStateWithDescriptor:linear];
            if (!unmapPipeline || !rateMapData || !unmapSampler) fail("Unable to build the rate-map resample pass", error);
        }
        if (depthLifetime) {
            transientDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModeMemoryless,
                                    MTLTextureUsageRenderTarget);
        } else if (reuseDepth) {
            cacheDepth = target(device, MTLPixelFormatDepth32Float_Stencil8, Samples, MTLStorageModePrivate, depthUsage);
        } else if (pruneVisibility) {
            ownerTexture = target(device, MTLPixelFormatR32Uint, Samples, MTLStorageModePrivate,
                                  MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead);
            ownerFragment = compile(device, [NSString stringWithUTF8String:debugExport], @"visible_owner");
        } else if (borderHandoff) {
            memorylessColor = target(device, MTLPixelFormatRGBA8Unorm, Samples, MTLStorageModeMemoryless,
                                     MTLTextureUsageRenderTarget);
            border = [device newBufferWithLength:(2*Width+2*Height) * Samples * sizeof(uint32_t)
                                         options:MTLResourceStorageModePrivate];
            auto descriptor = [MTLRenderPipelineDescriptor new];
            descriptor.vertexFunction = compile(device, NativeMSAABorderShader, @"border_cover");
            descriptor.fragmentFunction = compile(device, NativeMSAABorderShader, @"save_fragment_border");
            descriptor.rasterSampleCount = Samples;
            descriptor.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
            descriptor.colorAttachments[0].writeMask = MTLColorWriteMaskNone;
            descriptor.depthAttachmentPixelFormat = descriptor.stencilAttachmentPixelFormat = MTLPixelFormatDepth32Float_Stencil8;
            borderPipeline = [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
            auto borderDepth = [MTLDepthStencilDescriptor new];
            borderDepthStencil = [device newDepthStencilStateWithDescriptor:borderDepth];
            if (!borderPipeline || !borderDepthStencil || !border) fail("Unable to build native terrain border export", error);
        } else if (materialCache) {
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
            const bool build = materialCache && mode == 1;
            const bool read = materialCache && mode == 2;
            const bool loadPriorDepth = reuseDepth && mode == 2;
            const bool invalidSeed = reuseDepth && mode == 1 && policy == 1;
            const bool writeOwners = pruneVisibility && mode == 1, retained = pruneVisibility && mode == 2;
            const bool writeBorder = borderHandoff && mode == 2;
            const bool rateMapped = rateMapPolicy && mode == 2;
            pass.colorAttachments[0].texture = writeBorder ? memorylessColor : writeOwners ? ownerTexture : build ? cacheBlend :
                                                 mode == 0 && captureSamples ? baselineSamples : multisample;
            pass.colorAttachments[0].loadAction = MTLLoadActionClear;
            pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
            if (build) {
                pass.colorAttachments[0].storeAction = MTLStoreActionStore;
                pass.colorAttachments[1].texture = cacheKeys;
                pass.colorAttachments[1].loadAction = MTLLoadActionClear;
                pass.colorAttachments[1].clearColor = MTLClearColorMake(0, 0, 0, 0);
                pass.colorAttachments[1].storeAction = MTLStoreActionStore;
            } else if (writeOwners) {
                pass.colorAttachments[0].storeAction = MTLStoreActionStore;
            } else {
                pass.colorAttachments[0].resolveTexture = resolved;
                pass.colorAttachments[0].storeAction = !writeBorder && (captureSamples || borderHandoff) ?
                    MTLStoreActionStoreAndMultisampleResolve : MTLStoreActionMultisampleResolve;
            }
            auto boundDepth = depth;
            if (depthLifetime) {
                if (mode == 2) boundDepth = transientDepth;
            } else if (build || (reuseDepth && mode != 0)) {
                boundDepth = cacheDepth;
            } else if (mode == 0 && captureSamples) {
                boundDepth = baselineDepth;
            }
            pass.depthAttachment.texture = pass.stencilAttachment.texture = boundDepth;
            pass.depthAttachment.loadAction = pass.stencilAttachment.loadAction = loadPriorDepth ? MTLLoadActionLoad : MTLLoadActionClear;
            const bool storeDepth = reuseDepth || pruneVisibility || borderHandoff || (depthLifetime ? mode == 0 : captureSamples);
            pass.depthAttachment.storeAction = storeDepth ? MTLStoreActionStore : MTLStoreActionDontCare;
            pass.stencilAttachment.storeAction = reuseDepth || pruneVisibility || borderHandoff || (depthLifetime && mode == 0)
                                                  ? MTLStoreActionStore : MTLStoreActionDontCare;
            if (counterBuffer) {
                auto counter = pass.sampleBufferAttachments[0];
                counter.sampleBuffer = counterBuffer;
                counter.startOfVertexSampleIndex = counterOffset;
                counter.endOfVertexSampleIndex = counterOffset + 1;
                counter.startOfFragmentSampleIndex = counterOffset + 2;
                counter.endOfFragmentSampleIndex = counterOffset + 3;
            }
            pass.depthAttachment.clearDepth = invalidSeed ? 0.0 : 1.0;
            if (rateMapped) {
                pass.colorAttachments[0].texture = physicalColor;
                pass.colorAttachments[0].resolveTexture = physicalResolved;
                pass.colorAttachments[0].storeAction = MTLStoreActionMultisampleResolve;
                pass.depthAttachment.texture = pass.stencilAttachment.texture = physicalDepth;
                pass.depthAttachment.storeAction = pass.stencilAttachment.storeAction = MTLStoreActionDontCare;
                pass.rasterizationRateMap = rateMap;
            }
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            if (label) encoder.label = label;
            if (invalidSeed) {
                [encoder endEncoding];
                return;
            }
            [encoder setDepthStencilState:loadPriorDepth ? readOnlyDepth : depthState];
            if (rateMapped) [encoder setViewport:MTLViewport{0, 0, double(Width), double(Height), 0, 1}];
            [encoder setFrontFacingWinding:MTLWindingClockwise];
            [encoder setCullMode:MTLCullModeBack];
            if (read) {
                [encoder setFragmentTexture:cacheBlend atIndex:5];
                [encoder setFragmentTexture:cacheKeys atIndex:6];
            }
            for (const auto& draw : draws) {
                const NSUInteger count = retained ? draw.visibleCount : draw.count;
                if (!count) continue;
                [encoder setRenderPipelineState:draw.pipelines[altFragments && mode == 2 ? 1 : materialCache || writeOwners ? mode : 0]];
                [encoder setVertexBuffer:draw.vertexUniforms offset:0 atIndex:0];
                [encoder setVertexBuffer:draw.driver offset:0 atIndex:1];
                [encoder setVertexBuffer:draw.vertices offset:0 atIndex:20];
                if (writeOwners) {
                    [encoder setFragmentBytes:&draw.primitiveBase length:sizeof(draw.primitiveBase) atIndex:0];
                    [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:count indexType:MTLIndexTypeUInt32
                                         indexBuffer:draw.indices indexBufferOffset:0];
                    continue;
                }
                [encoder setFragmentBuffer:draw.fragmentUniforms offset:0 atIndex:0];
                [encoder setFragmentBuffer:draw.fixed offset:0 atIndex:2];
                if (materialCache && mode) {
                    const std::array<uint32_t, 2> options{draw.primitiveBase, policy};
                    [encoder setFragmentBytes:options.data() length:sizeof(options) atIndex:3];
                }
                for (NSUInteger i = 0; i < draw.textured; ++i) {
                    [encoder setFragmentTexture:draw.textures[i] atIndex:i];
                    const bool candidate = samplerPolicy && mode == 2 && draw.samplers[i] == material;
                    [encoder setFragmentSamplerState:candidate ? candidateMaterial : draw.samplers[i] atIndex:i];
                }
                [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:count indexType:MTLIndexTypeUInt32
                                     indexBuffer:retained ? draw.visibleIndices : draw.indices indexBufferOffset:0];
            }
            if (writeBorder) {
                const std::array<uint32_t,2> size{Width,Height};
                [encoder setRenderPipelineState:borderPipeline];
                [encoder setDepthStencilState:borderDepthStencil];
                [encoder setCullMode:MTLCullModeNone];
                [encoder setFragmentBuffer:border offset:0 atIndex:0];
                [encoder setFragmentBytes:size.data() length:sizeof(size) atIndex:1];
                drawNativeBorderStrips(encoder,Width,Height);
            }
            [encoder endEncoding];
            if (rateMapped) {
                auto unmap = [MTLRenderPassDescriptor renderPassDescriptor];
                unmap.colorAttachments[0].texture = resolved;
                unmap.colorAttachments[0].loadAction = MTLLoadActionDontCare;
                unmap.colorAttachments[0].storeAction = MTLStoreActionStore;
                if (counterBuffer) {
                    auto counter = unmap.sampleBufferAttachments[0];
                    counter.sampleBuffer = counterBuffer;
                    counter.startOfVertexSampleIndex = 16 + counterOffset;
                    counter.endOfVertexSampleIndex = 16 + counterOffset + 1;
                    counter.startOfFragmentSampleIndex = 16 + counterOffset + 2;
                    counter.endOfFragmentSampleIndex = 16 + counterOffset + 3;
                }
                auto resample = [commands renderCommandEncoderWithDescriptor:unmap];
                [resample setRenderPipelineState:unmapPipeline];
                [resample setFragmentBuffer:rateMapData offset:0 atIndex:0];
                [resample setFragmentTexture:physicalResolved atIndex:0];
                [resample setFragmentSamplerState:unmapSampler atIndex:0];
                [resample drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
                [resample endEncoding];
            }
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
        const bool fullSampleComparison = reuseDepth || pruneVisibility || borderHandoff;
        NSString* compareEntry = borderHandoff ? @"diff_border_handoff" :
            fullSampleComparison ? @"diff_visibility" : depthLifetime ? @"diff_colors" : @"diff_samples";
        auto compareFunction = compile(device, [NSString stringWithUTF8String:debugExport], compareEntry);
        auto comparePipeline = [device newComputePipelineStateWithFunction:compareFunction error:&error];
        const unsigned sampleChannels = fullSampleComparison ? 3 : 2;
        auto mismatchBuffer = [device newBufferWithLength:Width * Height * sampleChannels options:MTLResourceStorageModeShared];
        if (!comparePipeline || !mismatchBuffer) fail("Unable to compare native multisample color and depth", error);
        id<MTLTexture> stencilBefore = nil, stencilAfter = nil;
        if (fullSampleComparison) {
            stencilBefore = [baselineDepth newTextureViewWithPixelFormat:MTLPixelFormatX32_Stencil8];
            stencilAfter = [reuseDepth ? cacheDepth : depth newTextureViewWithPixelFormat:MTLPixelFormatX32_Stencil8];
            if (!stencilBefore || !stencilAfter) fail("Unable to read native multisample stencil");
        }
        const auto mismatchedSamples = [&] {
            auto commands = [queue commandBuffer];
            auto encoder = [commands computeCommandEncoder];
            [encoder setComputePipelineState:comparePipeline];
            [encoder setTexture:baselineSamples atIndex:0];
            if (borderHandoff) [encoder setBuffer:border offset:0 atIndex:1];
            else [encoder setTexture:multisample atIndex:1];
            if (!depthLifetime) {
                [encoder setTexture:baselineDepth atIndex:2];
                [encoder setTexture:reuseDepth ? cacheDepth : depth atIndex:3];
            }
            if (fullSampleComparison) {
                [encoder setTexture:stencilBefore atIndex:4];
                [encoder setTexture:stencilAfter atIndex:5];
            }
            [encoder setBuffer:mismatchBuffer offset:0 atIndex:0];
            [encoder dispatchThreads:MTLSizeMake(Width,Height,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
            [encoder endEncoding];
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted)
                fail("Unable to read per-sample pixel and depth matches", commands.error);
            std::array<uint64_t, 3> different{};
            const auto* values = static_cast<const uint8_t*>(mismatchBuffer.contents);
            for (size_t i = 0; i < Width*Height; ++i) {
                for (unsigned channel = 0; channel < sampleChannels; ++channel)
                    different[channel] += values[sampleChannels*i+channel];
            }
            return different;
        };
        std::printf("{\"viewport\":[%lu,%lu],\"msaa\":%lu,\"frames\":[",Width,Height,Samples);
        unsigned counter = 0;
        uint64_t mismatch = 0, forcedFallbackMismatch = 0, invalidDepthPixels = 0;
        size_t hitPixels = 0, poisonedPixels = 0;
        double buildMs = 0;
        id<MTLBuffer> ownership = nil;
        uint32_t terrainTriangles = 0;
        bool visibilityMatches = true;
        uint64_t ownershipDepthDiff = 0;
        std::vector<std::vector<Draw>> scenes;
        for (NSDictionary* frame in manifest[@"frames"]) {
            std::vector<Draw> draws;
            uint32_t nextPrimitive = 0;
            for (NSDictionary* row in frame[@"draws"]) {
                NSString* vertex = row[@"vertex_source"];
                NSString* program = [row[@"program"] stringValue];
                Draw draw{};
                draw.program = [row[@"program"] unsignedIntValue];
                if (!vertexCode[vertex]) vertexCode[vertex] = compile(device, readSource(vertex), @"main0");
                NSArray<NSString*>* stages = @[@"fragment_sources", @"writer_sources", @"reader_sources"];
                const unsigned programsNeeded = materialCache ? 3 : pruneVisibility || altFragments ? 2 : 1;
                for (unsigned mode = 0; mode < programsNeeded; ++mode) {
                    NSString* key = [NSString stringWithFormat:@"%@-%@-%u", vertex.lastPathComponent, program, mode];
                    auto pipeline = pipelines[key];
                    if (!pipeline) {
                        const bool writeOwners = pruneVisibility && mode == 1;
                        NSString* fragmentKey = [NSString stringWithFormat:@"%@-%u", program, mode];
                        if (!writeOwners && !fragmentCode[fragmentKey])
                            fragmentCode[fragmentKey] = compile(device, readSource(altFragments && mode == 1 ? altFragments[program] :
                                                                                       manifest[stages[mode]][program]), @"main0");
                        auto descriptor = [MTLRenderPipelineDescriptor new];
                        descriptor.vertexFunction = vertexCode[vertex];
                        descriptor.fragmentFunction = writeOwners ? ownerFragment : fragmentCode[fragmentKey];
                        descriptor.vertexDescriptor = attributes;
                        const bool cacheWriter = materialCache && mode == 1;
                        descriptor.rasterSampleCount = cacheWriter ? 1 : Samples;
                        descriptor.colorAttachments[0].pixelFormat = writeOwners ? MTLPixelFormatR32Uint :
                                                                    cacheWriter ? MTLPixelFormatRGBA32Float : MTLPixelFormatRGBA8Unorm;
                        if (cacheWriter) descriptor.colorAttachments[1].pixelFormat = MTLPixelFormatRG32Uint;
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
                if (pruneVisibility) {
                    if (draw.primitiveBase != nextPrimitive) fail("The terrain primitive IDs are not contiguous");
                    nextPrimitive += static_cast<uint32_t>(draw.count / 3);
                }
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
            if (!counter && materialCache) buildMs = renderOne(draws, 1, 0, false) * 1000.0;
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
            if (borderHandoff) {
                if (comparison.pixels) fail("The original terrain did not match the captured sample export");
                renderOne(draws, 2, 0, true);
                const auto pixels = compare(readColor(resolved), captured).pixels;
                const auto samples = mismatchedSamples();
                if (pixels || samples[0] || samples[1] || samples[2])
                    fail("The native resolve, retained border, depth or stencil changed");
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"resolved_pixel_diff\":%zu,"
                            "\"border_depth_stencil_sample_diff\":[%llu,%llu,%llu]}",
                            counter++ ? "," : "",sequence,comparison.pixels,pixels,samples[0],samples[1],samples[2]);
                scenes.push_back(std::move(draws));
                continue;
            }
            if (pruneVisibility) {
                if (comparison.pixels) fail("The original terrain did not match the captured sample export");
                if (!ownership) {
                    terrainTriangles = nextPrimitive;
                    buildMs = renderOne(draws, 1, 0, false) * 1000.0;
                    ownershipDepthDiff = mismatchedSamples()[1];
                    ownership = collectOwners(device, queue, ownerTexture, terrainTriangles);
                }
                if (nextPrimitive != terrainTriangles) fail("The replay changes the original terrain ownership range");
                const auto keep = retainVisibleTriangles(device, draws, ownership, pruneDraws);
                if (!keep.draws || !keep.owners) fail("The ownership pass captured no terrain");
                renderOne(draws, 2, 0, true);
                const auto pixels = compare(readColor(resolved), captured);
                const auto samples = mismatchedSamples();
                visibilityMatches &= !pixels.pixels && !samples[0] && !samples[1] && !samples[2] && !ownershipDepthDiff;
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"resolved_pixel_diff\":%zu,"
                            "\"resolved_max_channel_delta\":%u,\"sample_diff\":[%llu,%llu,%llu],"
                            "\"visible_draws\":%zu,\"visible_triangles\":%zu,\"submitted_triangles\":%zu}",
                            counter++ ? "," : "", sequence, comparison.pixels, pixels.pixels, pixels.maxDelta,
                            samples[0], samples[1], samples[2], keep.draws, keep.owners, keep.submitted);
                scenes.push_back(std::move(draws));
                continue;
            }
            if (reuseDepth) {
                if (comparison.pixels) fail("The original terrain did not match the captured sample export");
                if (!counter) buildMs = renderOne(draws, 1, 0, false) * 1000.0;
                renderOne(draws, 2, 0, true);
                const auto pixels = compare(readColor(resolved), captured).pixels;
                const auto samples = mismatchedSamples();
                if (pixels || samples[0] || samples[1] || samples[2])
                    fail("Retained depth did not match the original native color, depth and stencil samples");
                if (counter + 1 == [manifest[@"frames"] count]) {
                    renderOne(draws, 1, 1, false);
                    renderOne(draws, 2, 0, true);
                    invalidDepthPixels = compare(readColor(resolved), captured).pixels;
                    if (!invalidDepthPixels) fail("The invalid retained depth did not change the validation image");
                    renderOne(scenes.front(), 1, 0, false);
                }
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"resolved_pixel_diff\":%zu,"
                            "\"sample_diff\":[%llu,%llu,%llu]}", counter++ ? "," : "", sequence, comparison.pixels,
                            pixels, samples[0], samples[1], samples[2]);
                scenes.push_back(std::move(draws));
                continue;
            }
            if (qualityPolicy) {
                if (comparison.pixels) fail("The original terrain did not match the captured sample export");
                renderOne(draws, 2, 0, false);
                const auto candidate = readColor(resolved);
                const auto changed = compare(candidate, captured);
                const auto* original = static_cast<const uint8_t*>(captured.bytes);
                double squared = 0;
                std::array<double, 2> regionSquared{}, regionCount{};
                for (size_t at = 0, px = 0; at < ImageBytes; at += 4, ++px) {
                    const size_t x = px % Width, y = px / Width;
                    const bool center = x >= Width / 5 && x < 4 * Width / 5 && y >= Height / 5 && y < 4 * Height / 5;
                    for (unsigned c = 0; c < 3; ++c) {
                        const double delta = double(candidate[at + c]) - double(original[at + c]);
                        squared += delta * delta;
                        regionSquared[center] += delta * delta;
                    }
                    regionCount[center] += 3;
                }
                const auto psnr = [](double sum, double count) {
                    return sum > 0 ? 10.0 * std::log10(255.0 * 255.0 * count / sum) : 999.0;
                };
                NSData* bytes = [NSData dataWithBytes:candidate.data() length:candidate.size()];
                NSString* location = [file stringByAppendingString:samplerPolicy ? @".sampler" : rateMapPolicy ? @".ratemap" : @".alt"];
                if (![bytes writeToFile:location options:NSDataWritingAtomic error:&error]) fail("Unable to save the candidate image", error);
                std::printf("%s{\"sequence\":%lu,\"archive_export_mismatch\":%zu,\"changed_pixels\":%zu,"
                            "\"changed_above_one\":%zu,\"max_delta\":%u,\"psnr_db\":%.3f,\"center_psnr_db\":%.3f,"
                            "\"periphery_psnr_db\":%.3f}", counter++ ? "," : "", sequence, comparison.pixels, changed.pixels,
                            changed.large, changed.maxDelta, psnr(squared, double(Width) * Height * 3),
                            psnr(regionSquared[1], regionCount[1]), psnr(regionSquared[0], regionCount[0]));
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
        } else if (pruneVisibility) {
            std::printf("],\"prune_mode\":\"%s\",\"original_triangles\":%u,\"original_draws\":131,\"owner_pass_ms\":%.6f,"
                        "\"owner_depth_sample_diff\":%llu,\"eligibility_passed\":%s",
                        pruneDraws ? "draws" : "triangles", terrainTriangles, buildMs,
                        ownershipDepthDiff, visibilityMatches ? "true" : "false");
        } else if (borderHandoff) {
            std::printf("],\"memoryless_color_bytes\":%lu,\"stored_color_bytes\":%lu,\"border_bytes\":%lu",
                        memorylessColor.allocatedSize,multisample.allocatedSize,border.length);
        } else if (reuseDepth) {
            std::printf("],\"retained_depth_setup_ms\":%.6f,\"retained_depth_allocated_bytes\":%lu,"
                        "\"invalid_depth_pixel_diff\":%llu", buildMs, cacheDepth.allocatedSize, invalidDepthPixels);
        } else if (producerCost) {
            std::printf("]");
        } else if (samplerPolicy) {
            std::printf("],\"candidate_material_anisotropy\":%.0f,\"candidate_material_lod_bias\":%.3f",
                        candidateAnisotropy, candidateBias);
        } else if (rateMapPolicy) {
            std::printf("],\"peripheral_rate\":%.3f,\"physical_size\":[%lu,%lu],\"physical_pixel_fraction\":%.6f",
                        peripheralRate, physicalSize.width, physicalSize.height,
                        double(physicalSize.width * physicalSize.height) / double(Width * Height));
        } else if (altFragments) {
            std::printf("],\"alternate_fragment_programs\":%lu", altFragments.count);
        } else {
            std::printf("],\"cache_construction_ms\":%.6f,\"hit_pixels\":%zu,\"poisoned_pixels\":%zu,"
                        "\"optimized_mismatches\":%llu,\"forced_fallback_mismatches\":%llu",
                        buildMs, hitPixels, poisonedPixels, mismatch, forcedFallbackMismatch);
        }
        if (checkOnly || (pruneVisibility && !visibilityMatches)) {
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
        description.sampleCount = rateMapPolicy ? 32 : 16;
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
        if (const char* gputrace = std::getenv("TERRAIN_GPUTRACE")) {
            // One labeled reference and candidate pass for the GPU debugger's per-pipeline profile.
            auto capture = [MTLCaptureDescriptor new];
            capture.captureObject = queue;
            capture.destination = MTLCaptureDestinationGPUTraceDocument;
            capture.outputURL = [NSURL fileURLWithPath:[NSString stringWithUTF8String:gputrace]];
            if (![[MTLCaptureManager sharedCaptureManager] startCaptureWithDescriptor:capture error:&error])
                fail("Unable to start the GPU trace capture (set MTL_CAPTURE_ENABLED=1)", error);
            auto commands = [queue commandBuffer];
            render(commands, scenes.front(), 0, 0, false, nil, 0, @"terrain-reference");
            render(commands, scenes.front(), 2, 0, false, nil, 0, @"terrain-candidate");
            [commands commit];
            [commands waitUntilCompleted];
            [[MTLCaptureManager sharedCaptureManager] stopCapture];
            if (commands.status != MTLCommandBufferStatusCompleted) fail("The captured packet failed", commands.error);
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
        std::vector<std::array<std::array<double, 3>, 4>> stages(batches);
        for (unsigned batch = 0; batch < batches; ++batch) {
            @autoreleasepool {
                const auto order = orderOf(batch);
                const auto& frame = scenes[(batch/2)%scenes.size()];
                auto commands = [queue commandBuffer];
                for (unsigned i = 0; i < order.size(); ++i) {
                    NSString* label = tracePath ? [NSString stringWithFormat:@"%@ %u %u %u", depthLifetime || reuseDepth ? @"terrain-depth" : @"terrain-cache",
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
                    if (rateMapPolicy && order[pass] == 2) {
                        const auto start = values[16+pass*4+2].timestamp, end = values[16+pass*4+3].timestamp;
                        if (start < gpuBefore || end > gpuAfter || end <= start) fail("The resample timestamp escaped its packet");
                        stages[batch][pass][2] = (end-start)*msPerTick;
                    }
                }
            }
        }
        std::printf(",\"stage_batches_ms\":[");
        for (unsigned batch = 0; batch < batches; ++batch) {
            const auto order = orderOf(batch);
            std::printf("%s[",batch ? "," : "");
            for (unsigned i = 0; i < order.size(); ++i)
                if (rateMapPolicy)
                    std::printf("%s[%u,%.6f,%.6f,%.6f]",i ? "," : "",order[i],stages[batch][i][0],stages[batch][i][1],
                                stages[batch][i][2]);
                else
                    std::printf("%s[%u,%.6f,%.6f]",i ? "," : "",order[i],stages[batch][i][0],stages[batch][i][1]);
            std::printf("]");
        }
        if (tracePath) ::sleep(8);
        std::printf("]}\n");
    }
}
