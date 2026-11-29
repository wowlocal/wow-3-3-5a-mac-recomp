/* Attribute native 5K blended coverage before depth to the original filtered materials. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstdint>
#include <cstring>
#include <vector>

constexpr NSUInteger Width = 5120, Height = 2880, Samples = 4;
constexpr NSUInteger SupportRowHeight = 32, SupportRows = Height / SupportRowHeight;

static const char* source = R"MSL(
#include <metal_stdlib>
using namespace metal;

kernel void decode_material(texture2d<float, access::sample> material [[texture(0)]],
                            device uchar4* rgba [[buffer(0)]], constant uint4& info [[buffer(1)]],
                            device uchar* alphaDefined [[buffer(2)]], uint2 pos [[thread_position_in_grid]]) {
    constexpr sampler nearest(coord::normalized, filter::nearest, mip_filter::nearest, address::clamp_to_edge);
    if (any(pos >= info.xy)) return;
    const float2 uv = (float2(pos) + 0.5f) / float2(info.xy);
    const float4 sampled = material.sample(nearest, uv, level(float(info.z)));
    const uint index = info.w + pos.y * info.x + pos.x;
    rgba[index] = uchar4(rint(saturate(sampled) * 255.0f));
    alphaDefined[index] = sampled.w == 0.0f ? 0 : 1;
}

struct Vertex {
    float4 clip;
    float2 lookup;
    float2 alpha;
    float4 material;
    float4 color;
};

struct Stage {
    float4 clip [[position]];
    float2 lookup;
    float2 material;
    float4 color;
};

vertex Stage effect_vertex(uint id [[vertex_id]], const device Vertex* vertices [[buffer(0)]]) {
    const auto v = vertices[id];
    return {v.clip, v.lookup, v.material.xy, v.color};
}

static bool complete_zero_quad(bool zero, uint lane) {
    const bool helper = simd_is_helper_thread();
    const auto mask = (simd_vote::vote_t)simd_ballot(!helper && zero);
    return !helper && ((mask >> (lane & ~3u)) & 15u) == 15u;
}

fragment float4 effect_coverage(Stage in [[stage_in]],
                                 texture2d<float> lookup [[texture(0)]], texture2d<float> material [[texture(1)]],
                                 texture2d<float> proxy [[texture(2)]], uint lane [[thread_index_in_simdgroup]],
                                 sampler lookupSampler [[sampler(0)]], sampler materialSampler [[sampler(1)]],
                                 constant float2& mode [[buffer(0)]]) {
    const float lookupAlpha = lookup.sample(lookupSampler, in.lookup).w;
    const float materialAlpha = material.sample(materialSampler, in.material).w;
    const float alpha = (in.color.w * lookupAlpha) * materialAlpha;
    if (mode.x == 0)
        return float4(1.0f, materialAlpha == 0.0f, alpha < (1.0f / 255.0f), lookupAlpha == 0.0f);
    if (mode.x == 2) {
        const float alphaOnly = proxy.sample(materialSampler, in.material).x;
        return float4(1.0f, as_type<uint>(alphaOnly) != as_type<uint>(materialAlpha),
                      alphaOnly == 0.0f && materialAlpha != 0.0f, complete_zero_quad(alphaOnly == 0.0f, lane));
    }
    const float lod = material.calculate_clamped_lod(materialSampler, in.material);
    const bool tail = lod >= mode.y;
    return float4(1.0f, tail, tail && materialAlpha != 0.0f,
                  materialAlpha == 0.0f && lookupAlpha != 0.0f);
}

static float4 sampled_color(Stage in, texture2d<float> lookup, texture2d<float> material,
                            sampler lookupSampler, sampler materialSampler) {
    return (in.color * lookup.sample(lookupSampler, in.lookup)) * material.sample(materialSampler, in.material);
}

static float4 original_color(Stage in, texture2d<float> lookup, texture2d<float> material,
                             sampler lookupSampler, sampler materialSampler) {
    const float4 color = sampled_color(in, lookup, material, lookupSampler, materialSampler);
    if (color.w < 1.0f / 255.0f) discard_fragment();
    return color;
}

fragment void effect_support(Stage in [[stage_in]],
                             texture2d<float> lookup [[texture(0)]], texture2d<float> material [[texture(1)]],
                             sampler lookupSampler [[sampler(0)]], sampler materialSampler [[sampler(1)]],
                             device atomic_uint* bounds [[buffer(0)]], device atomic_uint* drawn [[buffer(1)]],
                             constant uint4& layout [[buffer(2)]]) {
    const uint2 pixel = uint2(in.clip.xy);
    if (any(pixel >= layout.yz)) return;
    if (!atomic_load_explicit(drawn + layout.x, memory_order_relaxed))
        atomic_store_explicit(drawn + layout.x, 1, memory_order_relaxed);
    const float4 color = sampled_color(in, lookup, material, lookupSampler, materialSampler);
    if (color.w < 1.0f / 255.0f) return;
    const uint row = (layout.x * (layout.z / layout.w) + pixel.y / layout.w) * 2;
    atomic_fetch_min_explicit(bounds + row, pixel.x, memory_order_relaxed);
    atomic_fetch_max_explicit(bounds + row + 1, pixel.x + 1, memory_order_relaxed);
}

kernel void compare_samples(texture2d_ms<float, access::read> reference [[texture(0)]],
                            texture2d_ms<float, access::read> candidate [[texture(1)]],
                            device atomic_uint* changed [[buffer(0)]], uint2 pixel [[thread_position_in_grid]]) {
    if (any(pixel >= uint2(reference.get_width(), reference.get_height()))) return;
    uint count = 0;
    for (uint sample = 0; sample < 4; ++sample)
        count += any(reference.read(pixel, sample) != candidate.read(pixel, sample));
    if (count) atomic_fetch_add_explicit(changed, count, memory_order_relaxed);
}

fragment float4 effect_color_reference(Stage in [[stage_in]],
                                        texture2d<float> lookup [[texture(0)]], texture2d<float> material [[texture(1)]],
                                        sampler lookupSampler [[sampler(0)]], sampler materialSampler [[sampler(1)]]) {
    return original_color(in, lookup, material, lookupSampler, materialSampler);
}

fragment float4 effect_color_proxy(Stage in [[stage_in]],
                                    texture2d<float> lookup [[texture(0)]], texture2d<float> material [[texture(1)]],
                                    texture2d<float> proxy [[texture(2)]], uint lane [[thread_index_in_simdgroup]],
                                    sampler lookupSampler [[sampler(0)]], sampler materialSampler [[sampler(1)]],
                                    constant uint& wrong [[buffer(0)]]) {
    const float alphaOnly = proxy.sample(materialSampler, in.material).x;
    if (complete_zero_quad(wrong || alphaOnly == 0.0f, lane)) discard_fragment();
    return original_color(in, lookup, material, lookupSampler, materialSampler);
}
)MSL";

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static NSData* readFile(NSString* path) {
    NSError* error = nil;
    NSData* data = [NSData dataWithContentsOfFile:path options:NSDataReadingMappedIfSafe error:&error];
    if (!data.length) fail("Missing private capture input", error);
    return data;
}

struct Material {
    id<MTLTexture> texture, proxy;
    float firstZeroTail;
};

static id<MTLTexture> loadPlane(id<MTLDevice> device, id<MTLCommandQueue> queue, NSString* path,
                                 NSUInteger width, NSUInteger height, NSUInteger count,
                                 MTLPixelFormat format, NSUInteger block) {
    NSData* raw = readFile(path);
    auto upload = [device newBufferWithBytes:raw.bytes length:raw.length options:MTLResourceStorageModeShared];
    auto desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format
                                                                    width:width height:height mipmapped:count > 1];
    desc.mipmapLevelCount = count;
    desc.storageMode = MTLStorageModePrivate;
    desc.usage = MTLTextureUsageShaderRead;
    auto texture = [device newTextureWithDescriptor:desc];
    if (!texture || !upload) fail("Unable to import the original material");
    auto commands = [queue commandBuffer];
    auto blit = [commands blitCommandEncoder];
    NSUInteger offset = 0;
    for (NSUInteger i = 0; i < count; i++) {
        const NSUInteger w = std::max<NSUInteger>(1, width >> i), h = std::max<NSUInteger>(1, height >> i);
        const NSUInteger row = ((w + 3) / 4) * block, bytes = row * ((h + 3) / 4);
        if (offset + bytes > raw.length) fail("The original material mip is truncated");
        [blit copyFromBuffer:upload sourceOffset:offset sourceBytesPerRow:row sourceBytesPerImage:bytes
                  sourceSize:MTLSizeMake(w, h, 1) toTexture:texture destinationSlice:0 destinationLevel:i
           destinationOrigin:MTLOriginMake(0, 0, 0)];
        offset += bytes;
    }
    [blit endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted || offset != raw.length)
        fail("The original material could not be uploaded", commands.error);
    return texture;
}

static void encodeDecode(id<MTLDevice> device, id<MTLCommandQueue> queue, id<MTLTexture> material,
                         NSString* rgbaFile, NSString* supportFile) {
    NSError* error = nil;
    auto library = [device newLibraryWithSource:[NSString stringWithUTF8String:source] options:nil error:&error];
    if (!library) fail("Unable to compile native texel decoding", error);
    auto pipeline = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"decode_material"] error:&error];
    if (!pipeline) fail("Unable to open native texel decoding", error);
    uint32_t pixels = 0;
    std::vector<std::array<uint32_t, 4>> levels;
    for (uint32_t level = 0; level < material.mipmapLevelCount; ++level) {
        const uint32_t w = std::max<NSUInteger>(1, material.width >> level);
        const uint32_t h = std::max<NSUInteger>(1, material.height >> level);
        levels.push_back({w, h, level, pixels});
        pixels += w * h;
    }
    auto rgba = [device newBufferWithLength:pixels * 4 options:MTLResourceStorageModeShared];
    auto support = [device newBufferWithLength:pixels options:MTLResourceStorageModeShared];
    if (!rgba || !support) fail("Unable to allocate a material readback");
    auto commands = [queue commandBuffer];
    auto encoder = [commands computeCommandEncoder];
    [encoder setComputePipelineState:pipeline];
    [encoder setTexture:material atIndex:0];
    [encoder setBuffer:rgba offset:0 atIndex:0];
    [encoder setBuffer:support offset:0 atIndex:2];
    for (const auto& mip : levels) {
        [encoder setBytes:mip.data() length:sizeof(mip) atIndex:1];
        [encoder dispatchThreads:MTLSizeMake(mip[0], mip[1], 1) threadsPerThreadgroup:MTLSizeMake(8, 8, 1)];
    }
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted) fail("Metal could not decode every original material mip", commands.error);
    NSData* image = [NSData dataWithBytesNoCopy:rgba.contents length:pixels * 4 freeWhenDone:NO];
    if (![image writeToFile:rgbaFile options:NSDataWritingAtomic error:&error])
        fail("Unable to save the original decoded colors", error);
    NSData* alpha = [NSData dataWithBytesNoCopy:support.contents length:pixels freeWhenDone:NO];
    if (![alpha writeToFile:supportFile options:NSDataWritingAtomic error:&error])
        fail("Unable to save exact texel alpha support", error);
}

static void decodeMaterial(char** argv) {
    const bool bc1 = std::strcmp(argv[2], "BC1") == 0;
    if (!bc1 && std::strcmp(argv[2], "BC3") != 0) fail("Invalid original compressed texture format");
    const NSUInteger width = std::strtoul(argv[3], nullptr, 10), height = std::strtoul(argv[4], nullptr, 10);
    const NSUInteger count = std::strtoul(argv[5], nullptr, 10);
    if (!width || !height || width > 256 || height > 256 || !count || count > 9 ||
        (width & (width - 1)) || (height & (height - 1)) || (std::max(width, height) >> (count - 1)) == 0)
        fail("Unexpected original texture dimensions or levels");
    auto device = MTLCreateSystemDefaultDevice();
    auto queue = [device newCommandQueue];
    if (!queue) fail("Unable to open Metal texel decoding");
    auto material = loadPlane(device, queue, [NSString stringWithUTF8String:argv[6]], width, height, count,
                              bc1 ? MTLPixelFormatBC1_RGBA : MTLPixelFormatBC3_RGBA, bc1 ? 8 : 16);
    encodeDecode(device, queue, material, [NSString stringWithUTF8String:argv[7]], [NSString stringWithUTF8String:argv[8]]);
}

static Material loadMaterial(id<MTLDevice> device, id<MTLCommandQueue> queue, NSDictionary* info, NSString* folder) {
    const NSUInteger width = [info[@"width"] unsignedIntegerValue], height = [info[@"height"] unsignedIntegerValue];
    NSArray* levels = info[@"levels"];
    const bool bc1 = [info[@"fmt"] isEqualToString:@"BC1"];
    if ((!bc1 && ![info[@"fmt"] isEqualToString:@"BC3"]) || !width || !height || !levels.count)
        fail("Unexpected material format");
    float firstZeroTail = 1000.f;
    for (NSUInteger i = levels.count; i > 0; --i) {
        NSDictionary* level = levels[i - 1];
        if (![level[@"texels"] unsignedIntegerValue] ||
            [level[@"alpha_zero"] unsignedIntegerValue] != [level[@"texels"] unsignedIntegerValue])
            break;
        firstZeroTail = float(i - 1);
    }
    auto texture = loadPlane(device, queue, [folder stringByAppendingPathComponent:info[@"source"]], width, height,
                             levels.count, bc1 ? MTLPixelFormatBC1_RGBA : MTLPixelFormatBC3_RGBA, bc1 ? 8 : 16);
    auto proxy = loadPlane(device, queue, [folder stringByAppendingPathComponent:info[@"proxy"]], width, height,
                           levels.count, MTLPixelFormatBC4_RUnorm, 8);
    return {texture, proxy, firstZeroTail};
}

struct Draw {
    id<MTLBuffer> vertices, indices;
    NSUInteger count;
    MTLWinding winding;
    MTLCullMode cull;
    Material material;
    bool additive;
};

static id<MTLTexture> attachment(id<MTLDevice> device, NSUInteger samples,
                                 MTLPixelFormat format = MTLPixelFormatRGBA16Float, bool shaderRead = false) {
    auto desc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:format
                                                                    width:Width height:Height mipmapped:NO];
    desc.textureType = samples == 1 ? MTLTextureType2D : MTLTextureType2DMultisample;
    desc.sampleCount = samples;
    desc.storageMode = samples == 1 ? MTLStorageModeShared : MTLStorageModePrivate;
    desc.usage = shaderRead ? MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead : MTLTextureUsageRenderTarget;
    return [device newTextureWithDescriptor:desc];
}

static void encodeGeometry(id<MTLRenderCommandEncoder> encoder, const Draw& draw) {
    [encoder setFrontFacingWinding:draw.winding];
    [encoder setCullMode:draw.cull];
    [encoder setVertexBuffer:draw.vertices offset:0 atIndex:0];
    [encoder setFragmentTexture:draw.material.texture atIndex:1];
    [encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:draw.count indexType:MTLIndexTypeUInt32
                         indexBuffer:draw.indices indexBufferOffset:0];
}

struct ScissorSupport {
    std::vector<MTLScissorRect> rectangles;
    uint64_t bboxArea = 0;
    uint64_t rowArea = 0;
    size_t emptyDraws = 0;
    size_t drawsWithoutCoverage = 0;
    double generationGpuMs = 0;
};

static ScissorSupport readScissorSupport(id<MTLDevice> device, id<MTLCommandQueue> queue, id<MTLLibrary> library,
                                          const std::vector<Draw>& draws, id<MTLTexture> lookup,
                                          id<MTLSamplerState> lookupSampler, id<MTLSamplerState> materialSampler) {
    auto descriptor = [MTLRenderPipelineDescriptor new];
    descriptor.vertexFunction = [library newFunctionWithName:@"effect_vertex"];
    descriptor.fragmentFunction = [library newFunctionWithName:@"effect_support"];
    descriptor.rasterSampleCount = Samples;
    descriptor.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
    descriptor.colorAttachments[0].writeMask = MTLColorWriteMaskNone;
    NSError* error = nil;
    auto pipeline = [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
    auto color = attachment(device, Samples, MTLPixelFormatRGBA8Unorm);
    std::vector<std::array<uint32_t, 2>> rows(draws.size() * SupportRows, {UINT32_MAX, 0});
    auto bounds = [device newBufferWithBytes:rows.data() length:rows.size() * sizeof(rows[0])
                                    options:MTLResourceStorageModeShared];
    std::vector<uint32_t> zeros(draws.size(), 0);
    auto drawn = [device newBufferWithBytes:zeros.data() length:zeros.size() * sizeof(zeros[0])
                                   options:MTLResourceStorageModeShared];
    if (!pipeline || !color || !bounds || !drawn) fail("Unable to allocate the scissor support pass", error);
    auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture = color;
    pass.colorAttachments[0].loadAction = MTLLoadActionDontCare;
    pass.colorAttachments[0].storeAction = MTLStoreActionDontCare;
    auto commands = [queue commandBuffer];
    auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
    [encoder setRenderPipelineState:pipeline];
    [encoder setFragmentTexture:lookup atIndex:0];
    [encoder setFragmentSamplerState:lookupSampler atIndex:0];
    [encoder setFragmentSamplerState:materialSampler atIndex:1];
    [encoder setFragmentBuffer:bounds offset:0 atIndex:0];
    [encoder setFragmentBuffer:drawn offset:0 atIndex:1];
    for (uint32_t i = 0; i < draws.size(); ++i) {
        const std::array<uint32_t, 4> layout{i, Width, Height, SupportRowHeight};
        [encoder setFragmentBytes:layout.data() length:sizeof(layout) atIndex:2];
        encodeGeometry(encoder, draws[i]);
    }
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted || commands.GPUEndTime <= commands.GPUStartTime)
        fail("The scissor support pass failed", commands.error);

    ScissorSupport result;
    result.generationGpuMs = 1000.0 * (commands.GPUEndTime - commands.GPUStartTime);
    const auto* values = static_cast<const std::array<uint32_t, 2>*>(bounds.contents);
    const auto* coverage = static_cast<const uint32_t*>(drawn.contents);
    for (size_t i = 0; i < draws.size(); ++i) {
        NSUInteger left = Width, right = 0, top = Height, bottom = 0;
        for (NSUInteger row = 0; row < SupportRows; ++row) {
            const auto [rowLeft, rowRight] = values[i * SupportRows + row];
            if (rowLeft == UINT32_MAX && rowRight == 0) continue;
            if (rowLeft >= rowRight || rowRight > Width) fail("The GPU recorded invalid scissor bounds");
            // Align to shading quad edges to leave the original gradients available at the scissor edges.
            const NSUInteger lo = rowLeft & ~1u, hi = (rowRight + 1u) & ~1u;
            left = std::min(left, lo);
            right = std::max(right, hi);
            top = std::min(top, row * SupportRowHeight);
            bottom = (row + 1) * SupportRowHeight;
            result.rowArea += (hi - lo) * SupportRowHeight;
        }
        if (left == Width) {
            ++result.emptyDraws;
            result.drawsWithoutCoverage += !coverage[i];
            result.rectangles.push_back({0, 0, 0, 0});
        } else {
            if (!coverage[i]) fail("The alpha support lies outside the draw coverage");
            result.bboxArea += (right - left) * (bottom - top);
            result.rectangles.push_back({left, top, right - left, bottom - top});
        }
    }
    return result;
}

static uint32_t countChangedSamples(id<MTLDevice> device, id<MTLCommandQueue> queue, id<MTLLibrary> library,
                                     id<MTLTexture> reference, id<MTLTexture> actual) {
    NSError* error = nil;
    auto pipeline = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"compare_samples"]
                                                          error:&error];
    const uint32_t zero = 0;
    auto count = [device newBufferWithBytes:&zero length:sizeof(zero) options:MTLResourceStorageModeShared];
    if (!pipeline || !count) fail("Unable to compare original MSAA samples", error);
    auto commands = [queue commandBuffer];
    auto encoder = [commands computeCommandEncoder];
    [encoder setComputePipelineState:pipeline];
    [encoder setTexture:reference atIndex:0];
    [encoder setTexture:actual atIndex:1];
    [encoder setBuffer:count offset:0 atIndex:0];
    [encoder dispatchThreads:MTLSizeMake(Width, Height, 1) threadsPerThreadgroup:MTLSizeMake(16, 8, 1)];
    [encoder endEncoding];
    [commands commit];
    [commands waitUntilCompleted];
    if (commands.status != MTLCommandBufferStatusCompleted) fail("The MSAA sample comparison failed", commands.error);
    return *static_cast<const uint32_t*>(count.contents);
}

static std::array<uint64_t, 4> countCoverage(id<MTLTexture> resolved) {
    using Pixel = std::array<__fp16, 4>;
    static_assert(sizeof(Pixel) == 8);
    std::vector<Pixel> pixels(Width * Height);
    [resolved getBytes:pixels.data() bytesPerRow:Width * sizeof(Pixel) fromRegion:MTLRegionMake2D(0, 0, Width, Height)
             mipmapLevel:0];
    std::array<uint64_t, 4> sums{};
    for (const auto& pixel : pixels) {
        for (unsigned i = 0; i < sums.size(); i++) {
            const float weighted = float(pixel[i]) * Samples;
            if (!std::isfinite(weighted) || weighted < 0 || weighted > 2048 || weighted != std::nearbyint(weighted) ||
                (i && weighted > float(pixel[0]) * Samples))
                fail("The additive exact coverage counters exceeded their storage or sample range");
            sums[i] += static_cast<uint64_t>(weighted);
        }
    }
    return sums;
}

int main(int argc, char** argv) {
    @autoreleasepool {
        if (argc == 9 && std::strcmp(argv[1], "decode") == 0) {
            decodeMaterial(argv);
            return 0;
        }
        const bool scissor = argc == 4 && std::strcmp(argv[3], "--scissor-oracle") == 0;
        // The candidate arm changes only the material sampler's anisotropy and LOD bias.
        const bool samplerPolicy = argc == 6 && std::strcmp(argv[3], "--sampler") == 0;
        // Separately labeled tradeoff: the candidate arm renders the same draws with two samples.
        const bool twoSamples = argc == 4 && std::strcmp(argv[3], "--msaa2") == 0;
        const float candidateAnisotropy = samplerPolicy ? std::strtof(argv[4], nullptr) : 16;
        const float candidateBias = samplerPolicy ? std::strtof(argv[5], nullptr) : 0;
        if ((argc != 3 && !scissor && !samplerPolicy && !twoSamples) || candidateAnisotropy < 1 || candidateAnisotropy > 16)
            fail("usage: metal-effect-material-coverage MANIFEST MATERIALS_DIRECTORY [--scissor-oracle | --sampler ANISOTROPY LOD_BIAS] or decode FORMAT WIDTH HEIGHT LEVELS BLOCKS RGBA SUPPORT");
        NSError* error = nil;
        NSDictionary* manifest = [NSJSONSerialization JSONObjectWithData:readFile([NSString stringWithUTF8String:argv[1]])
                                                                  options:0 error:&error];
        if (!manifest) fail("Invalid replay manifest", error);
        auto device = MTLCreateSystemDefaultDevice();
        auto queue = [device newCommandQueue];
        if (!queue || ![device supportsTextureSampleCount:Samples]) fail("Native 4x MSAA is unavailable");
        NSString* folder = [NSString stringWithUTF8String:argv[2]];
        NSDictionary* materials = manifest[@"materials"];
        if (materials.count != 5 || [manifest[@"draws"] count] != 131) fail("Unexpected native material group");
        NSMutableDictionary* ids = [NSMutableDictionary new];
        std::vector<Material> loaded;
        for (NSString* key in materials) {
            ids[key] = @(loaded.size());
            loaded.push_back(loadMaterial(device, queue, materials[key], folder));
        }
        std::vector<Draw> draws;
        for (NSDictionary* row in manifest[@"draws"]) {
            NSData* vertex = readFile(row[@"vertex"]);
            NSData* indices = readFile(row[@"indices"]);
            const NSUInteger count = [row[@"count"] unsignedIntegerValue];
            NSNumber* material = ids[row[@"material"]];
            NSString* winding = row[@"winding"];
            NSString* cull = row[@"cull"];
            if (!material || !count || count % 3 || vertex.length % 64 || indices.length != count * 4 ||
                (![winding isEqualToString:@"Clockwise"] && ![winding isEqualToString:@"CounterClockwise"]) ||
                (![cull isEqualToString:@"Back"] && ![cull isEqualToString:@"Front"] && ![cull isEqualToString:@"None"]))
                fail("Unexpected captured draw");
            const auto* data = static_cast<const uint32_t*>(indices.bytes);
            if (*std::max_element(data, data + count) >= vertex.length / 64) fail("A replay index escaped its input buffer");
            auto vb = [device newBufferWithBytes:vertex.bytes length:vertex.length options:MTLResourceStorageModeShared];
            auto ib = [device newBufferWithBytes:indices.bytes length:indices.length options:MTLResourceStorageModeShared];
            if (!vb || !ib) fail("Unable to import captured draw buffers");
            draws.push_back({vb, ib, count, [winding isEqualToString:@"Clockwise"] ? MTLWindingClockwise : MTLWindingCounterClockwise,
                             [cull isEqualToString:@"Back"] ? MTLCullModeBack :
                             [cull isEqualToString:@"Front"] ? MTLCullModeFront : MTLCullModeNone,
                             loaded[material.unsignedIntegerValue], bool([row[@"additive"] boolValue])});
        }

        NSData* rawLookup = readFile(manifest[@"lookup"]);
        auto lookupDesc = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
                                                                             width:64 height:8 mipmapped:NO];
        lookupDesc.storageMode = MTLStorageModeShared;
        lookupDesc.usage = MTLTextureUsageShaderRead;
        auto lookup = [device newTextureWithDescriptor:lookupDesc];
        if (!lookup || rawLookup.length != 64 * 8 * 4) fail("The original alpha lookup differs");
        [lookup replaceRegion:MTLRegionMake2D(0, 0, 64, 8) mipmapLevel:0 withBytes:rawLookup.bytes bytesPerRow:64 * 4];
        auto sampler = [MTLSamplerDescriptor new];
        sampler.normalizedCoordinates = YES;
        sampler.minFilter = sampler.magFilter = MTLSamplerMinMagFilterLinear;
        sampler.sAddressMode = sampler.tAddressMode = MTLSamplerAddressModeClampToEdge;
        sampler.lodMaxClamp = 1000;
        auto lookupSampler = [device newSamplerStateWithDescriptor:sampler];
        sampler.mipFilter = MTLSamplerMipFilterLinear;
        sampler.maxAnisotropy = 16;
        auto materialSampler = [device newSamplerStateWithDescriptor:sampler];
        sampler.maxAnisotropy = static_cast<NSUInteger>(candidateAnisotropy);
        if (@available(macOS 26.0, *)) sampler.lodBias = candidateBias;
        else if (candidateBias != 0) fail("Sampler LOD bias needs macOS 26");
        auto candidateSampler = [device newSamplerStateWithDescriptor:sampler];
        auto library = [device newLibraryWithSource:[NSString stringWithUTF8String:source] options:nil error:&error];
        if (!library || !lookupSampler || !materialSampler) fail("Unable to build the diagnostic shader or original samplers", error);
        const auto support = scissor ? readScissorSupport(device, queue, library, draws, lookup, lookupSampler,
                                                          materialSampler) : ScissorSupport{};
        auto state = [MTLRenderPipelineDescriptor new];
        state.vertexFunction = [library newFunctionWithName:@"effect_vertex"];
        state.fragmentFunction = [library newFunctionWithName:@"effect_coverage"];
        state.rasterSampleCount = Samples;
        state.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA16Float;
        state.colorAttachments[0].blendingEnabled = YES;
        state.colorAttachments[0].sourceRGBBlendFactor = state.colorAttachments[0].destinationRGBBlendFactor = MTLBlendFactorOne;
        state.colorAttachments[0].sourceAlphaBlendFactor = state.colorAttachments[0].destinationAlphaBlendFactor = MTLBlendFactorOne;
        auto pipeline = [device newRenderPipelineStateWithDescriptor:state error:&error];
        auto color = attachment(device, Samples), resolved = attachment(device, 1);
        if (!pipeline || !color || !resolved) fail("Unable to open the native 5K four-sample counter target", error);

        std::array<std::array<uint64_t, 4>, 4> output{};
        const unsigned coverageModes = scissor ? 4 : 3;
        for (unsigned iteration = 0; iteration < coverageModes * 2; ++iteration) {
            const auto mode = iteration % coverageModes;
            const bool clipped = mode == 3;
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            pass.colorAttachments[0].texture = color;
            pass.colorAttachments[0].resolveTexture = resolved;
            pass.colorAttachments[0].loadAction = MTLLoadActionClear;
            pass.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 0);
            pass.colorAttachments[0].storeAction = MTLStoreActionMultisampleResolve;
            auto commands = [queue commandBuffer];
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            [encoder setRenderPipelineState:pipeline];
            [encoder setFragmentTexture:lookup atIndex:0];
            [encoder setFragmentSamplerState:lookupSampler atIndex:0];
            [encoder setFragmentSamplerState:materialSampler atIndex:1];
            for (size_t i = 0; i < draws.size(); ++i) {
                const auto& draw = draws[i];
                if (clipped) {
                    const auto rect = support.rectangles[i];
                    if (!rect.width) continue;
                    [encoder setScissorRect:rect];
                }
                const std::array<float, 2> options{float(clipped ? 0 : mode), draw.material.firstZeroTail};
                [encoder setFragmentBytes:options.data() length:sizeof(options) atIndex:0];
                [encoder setFragmentTexture:draw.material.proxy atIndex:2];
                encodeGeometry(encoder, draw);
            }
            [encoder endEncoding];
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted)
                fail("The native four-sample coverage count failed", commands.error);
            const auto sums = countCoverage(resolved);
            if (iteration < coverageModes) output[mode] = sums;
            else if (output[mode] != sums) fail("Independent renders produced different coverage counts");
        }
        if (!output[0][0] || output[0][0] != output[1][0] || output[0][2] < output[0][1] || output[0][2] < output[0][3])
            fail("The four-sample replay counters are inconsistent");
        if (output[2][0] != output[0][0]) fail("Proxy classification changed geometric coverage");
        if (scissor && (output[3][0] > output[0][0] || output[3][2] > output[3][0]))
            fail("The clipped coverage counters are inconsistent");

        const auto colorPipeline = [&](NSString* fragment, bool additive, NSUInteger samples = Samples) {
            auto colored = [MTLRenderPipelineDescriptor new];
            colored.vertexFunction = state.vertexFunction;
            colored.fragmentFunction = [library newFunctionWithName:fragment];
            colored.rasterSampleCount = samples;
            auto target = colored.colorAttachments[0];
            target.pixelFormat = MTLPixelFormatRGBA8Unorm;
            target.blendingEnabled = YES;
            target.sourceRGBBlendFactor = target.sourceAlphaBlendFactor = MTLBlendFactorSourceAlpha;
            target.destinationRGBBlendFactor = target.destinationAlphaBlendFactor =
                additive ? MTLBlendFactorOne : MTLBlendFactorOneMinusSourceAlpha;
            NSError* compileError = nil;
            auto compiled = [device newRenderPipelineStateWithDescriptor:colored error:&compileError];
            if (!compiled) fail("Unable to compile the original blending state", compileError);
            return compiled;
        };
        id<MTLRenderPipelineState> colorPipelines[2][2] = {
            {colorPipeline(@"effect_color_reference", false), colorPipeline(@"effect_color_reference", true)},
            {colorPipeline(@"effect_color_proxy", false), colorPipeline(@"effect_color_proxy", true)},
        };
        id<MTLRenderPipelineState> twoSamplePipelines[2] = {
            twoSamples ? colorPipeline(@"effect_color_reference", false, 2) : nil,
            twoSamples ? colorPipeline(@"effect_color_reference", true, 2) : nil,
        };
        auto twoSampleTarget = twoSamples ? attachment(device, 2, MTLPixelFormatRGBA8Unorm) : nil;
        auto colorTarget = attachment(device, Samples, MTLPixelFormatRGBA8Unorm, scissor);
        auto colorOutput = attachment(device, 1, MTLPixelFormatRGBA8Unorm);
        auto referenceSamples = scissor ? attachment(device, Samples, MTLPixelFormatRGBA8Unorm, true) : nil;
        if (!colorTarget || !colorOutput || (scissor && !referenceSamples))
            fail("Unable to allocate reference color targets");
        const auto encodeColor = [&](id<MTLCommandBuffer> commands, unsigned mode, bool wrong,
                                     id<MTLCounterSampleBuffer> counters, NSUInteger offset,
                                     id<MTLTexture> storeTarget = nil, bool alternateSeed = false) {
            auto pass = [MTLRenderPassDescriptor renderPassDescriptor];
            pass.colorAttachments[0].texture = storeTarget ?: twoSamples && mode == 1 ? twoSampleTarget : colorTarget;
            pass.colorAttachments[0].resolveTexture = colorOutput;
            pass.colorAttachments[0].loadAction = MTLLoadActionClear;
            pass.colorAttachments[0].clearColor = alternateSeed ? MTLClearColorMake(0.52, 0.03, 0.37, 0.25)
                                                                : MTLClearColorMake(0.11, 0.17, 0.23, 0.75);
            pass.colorAttachments[0].storeAction = storeTarget ? MTLStoreActionStoreAndMultisampleResolve
                                                               : MTLStoreActionMultisampleResolve;
            if (counters) {
                auto samples = pass.sampleBufferAttachments[0];
                samples.sampleBuffer = counters;
                samples.startOfVertexSampleIndex = offset;
                samples.endOfVertexSampleIndex = offset + 1;
                samples.startOfFragmentSampleIndex = offset + 2;
                samples.endOfFragmentSampleIndex = offset + 3;
            }
            auto encoder = [commands renderCommandEncoderWithDescriptor:pass];
            [encoder setFragmentTexture:lookup atIndex:0];
            [encoder setFragmentSamplerState:lookupSampler atIndex:0];
            [encoder setFragmentSamplerState:samplerPolicy && mode == 1 ? candidateSampler : materialSampler atIndex:1];
            const uint32_t check = wrong;
            const unsigned colorMode = scissor || samplerPolicy || twoSamples ? 0 : mode;
            if (colorMode) [encoder setFragmentBytes:&check length:sizeof(check) atIndex:0];
            id<MTLRenderPipelineState> bound = nil;
            for (size_t i = 0; i < draws.size(); ++i) {
                const auto& draw = draws[i];
                if (scissor && mode) {
                    auto rect = support.rectangles[i];
                    if (!rect.width || (wrong && rect.x >= Width / 2)) continue;
                    if (wrong) rect.width = std::min(rect.width, Width / 2 - rect.x);
                    [encoder setScissorRect:rect];
                }
                auto chosen = twoSamples && mode == 1 ? twoSamplePipelines[draw.additive] : colorPipelines[colorMode][draw.additive];
                if (bound != chosen) {
                    [encoder setRenderPipelineState:chosen];
                    bound = chosen;
                }
                if (colorMode) [encoder setFragmentTexture:draw.material.proxy atIndex:2];
                encodeGeometry(encoder, draw);
            }
            [encoder endEncoding];
        };
        const auto drawColor = [&](unsigned mode, bool wrong, id<MTLTexture> storeTarget, bool alternateSeed) {
            auto commands = [queue commandBuffer];
            encodeColor(commands, mode, wrong, nil, 0, storeTarget, alternateSeed);
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted || commands.GPUEndTime <= commands.GPUStartTime)
                fail("The native scene pass failed", commands.error);
            return 1000.0 * (commands.GPUEndTime - commands.GPUStartTime);
        };
        const auto image = [&] {
            std::vector<uint8_t> data(Width * Height * 4);
            [colorOutput getBytes:data.data() bytesPerRow:Width * 4 fromRegion:MTLRegionMake2D(0, 0, Width, Height)
                   mipmapLevel:0];
            return data;
        };
        size_t changed = 0;
        uint32_t changedSamples = 0;
        double squaredError = 0;
        std::vector<uint8_t> reference;
        const unsigned comparedSeeds = scissor ? 2 : 1;
        for (unsigned i = 0; i < comparedSeeds; ++i) {
            drawColor(0, false, referenceSamples, i != 0);
            reference = image();
            drawColor(1, false, scissor ? colorTarget : nil, i != 0);
            const auto actual = image();
            for (size_t at = 0; at < reference.size(); at += 4) {
                changed += !std::equal(reference.begin() + at, reference.begin() + at + 4, actual.begin() + at);
                for (unsigned c = 0; c < 3; ++c) {
                    const double delta = double(actual[at + c]) - double(reference[at + c]);
                    squaredError += delta * delta;
                }
            }
            if (scissor) changedSamples += countChangedSamples(device, queue, library, referenceSamples, colorTarget);
        }
        if (!samplerPolicy && !twoSamples) {
            drawColor(1, true, scissor ? colorTarget : nil, scissor);
            if (reference == image()) fail("The intentionally wrong candidate did not change the output");
        }
        const uint32_t negativeSamples = scissor ? countChangedSamples(device, queue, library, referenceSamples,
                                                                     colorTarget) : 0;
        if (scissor && !negativeSamples) fail("The intentionally wrong scissor did not change any samples");
        if (![device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary])
            fail("The GPU does not support stage-bounded counter sampling");
        id<MTLCounterSet> timestamps = nil;
        for (id<MTLCounterSet> set in device.counterSets)
            if ([set.name isEqualToString:MTLCommonCounterSetTimestamp]) timestamps = set;
        if (!timestamps) fail("The Metal device did not expose timestamp counters");
        constexpr NSUInteger passesPerBatch = 4;
        auto description = [MTLCounterSampleBufferDescriptor new];
        description.counterSet = timestamps;
        description.storageMode = MTLStorageModeShared;
        description.sampleCount = passesPerBatch * 4;
        auto counters = [device newCounterSampleBufferWithDescriptor:description error:&error];
        if (!counters) fail("Unable to allocate timestamp counters", error);
        constexpr std::array<unsigned, passesPerBatch> referenceFirst{0, 1, 1, 0};
        constexpr std::array<unsigned, passesPerBatch> candidateFirst{1, 0, 0, 1};
        for (unsigned warmup = 0; warmup < 16; ++warmup) {
            @autoreleasepool {
                auto commands = [queue commandBuffer];
                for (unsigned mode : referenceFirst) encodeColor(commands, mode, false, nil, 0);
                [commands commit];
                [commands waitUntilCompleted];
                if (commands.status != MTLCommandBufferStatusCompleted) fail("Scene warmup failed", commands.error);
            }
        }
        constexpr unsigned batches = 48;
        std::array<std::array<std::array<double, 2>, passesPerBatch>, batches> stageMs{};
        for (unsigned batch = 0; batch < batches; ++batch) {
            @autoreleasepool {
                const auto& order = batch % 2 ? candidateFirst : referenceFirst;
                auto commands = [queue commandBuffer];
                for (unsigned i = 0; i < order.size(); ++i) encodeColor(commands, order[i], false, counters, i * 4);
                MTLTimestamp cpuBefore, gpuBefore, cpuAfter, gpuAfter;
                [device sampleTimestamps:&cpuBefore gpuTimestamp:&gpuBefore];
                [commands commit];
                [commands waitUntilCompleted];
                [device sampleTimestamps:&cpuAfter gpuTimestamp:&gpuAfter];
                if (commands.status != MTLCommandBufferStatusCompleted || gpuAfter <= gpuBefore || cpuAfter <= cpuBefore)
                    fail("The measured scene packet or its calibrated clock failed", commands.error);
                NSData* decoded = [counters resolveCounterRange:NSMakeRange(0, description.sampleCount)];
                if (decoded.length != description.sampleCount * sizeof(MTLCounterResultTimestamp))
                    fail("The GPU did not return every expected pipeline timestamp");
                const auto* values = static_cast<const MTLCounterResultTimestamp*>(decoded.bytes);
                const double msPerTick = (double(cpuAfter - cpuBefore) / double(gpuAfter - gpuBefore)) / 1e6;
                for (unsigned i = 0; i < order.size(); ++i) {
                    for (unsigned stage = 0; stage < 2; ++stage) {
                        const auto start = values[4 * i + 2 * stage].timestamp;
                        const auto end = values[4 * i + 2 * stage + 1].timestamp;
                        if (start < gpuBefore || end > gpuAfter || end <= start)
                            fail("A sampled pipeline phase escaped the measured packet");
                        stageMs[batch][i][stage] = (end - start) * msPerTick;
                    }
                }
            }
        }
        std::printf("{\"viewport\":[%lu,%lu],\"msaa\":%lu,\"draws\":%zu,\"repeat_checks\":3,"
                    "\"coverage_samples\":%llu,\"material_zero_samples\":%llu,\"composite_below_alpha_test_samples\":%llu,"
                    "\"lookup_zero_samples\":%llu,\"zero_mip_lod_predicted_samples\":%llu,\"nonzero_in_predicted_mips\":%llu,"
                    "\"material_zero_with_nonzero_lookup\":%llu,\"proxy_float_sample_difference\":%llu,"
                    "\"proxy_false_zero\":%llu,\"qualified_quad_samples\":%llu,\"different_resolved_pixels\":%zu,"
                    "\"negative_control_changed_pixels\":true,",
                    Width, Height, Samples, draws.size(), output[0][0], output[0][1], output[0][2], output[0][3],
                    output[1][1], output[1][2], output[1][3], output[2][1], output[2][2], output[2][3], changed);
        if (scissor) {
            std::printf("\"scissor_oracle\":{\"row_height\":%lu,\"bbox_area_across_draws\":%llu,"
                        "\"row_bbox_area_across_draws\":%llu,\"empty_draws\":%zu,\"draws_without_coverage\":%zu,"
                        "\"remaining_coverage_samples\":%llu,\"remaining_rejected_samples\":%llu,"
                        "\"different_msaa_samples\":%u,\"negative_control_changed_samples\":%u,"
                        "\"compared_clear_colors\":%u,\"support_gpu_span_ms\":%.6f},",
                        SupportRowHeight, support.bboxArea, support.rowArea, support.emptyDraws, support.drawsWithoutCoverage,
                        output[3][0], output[3][2], changedSamples, negativeSamples, comparedSeeds, support.generationGpuMs);
        }
        if (samplerPolicy || twoSamples)
            std::printf("\"%s\":{\"anisotropy\":%.0f,\"lod_bias\":%.3f,\"psnr_db\":%.3f},",
                        twoSamples ? "two_sample_tradeoff" : "sampler_policy", candidateAnisotropy, candidateBias,
                        squaredError > 0 ? 10.0 * std::log10(255.0 * 255.0 * Width * Height * 3 / squaredError) : 999.0);
        std::printf("\"stage_batches\":[");
        for (unsigned batch = 0; batch < batches; ++batch) {
            const auto& order = batch % 2 ? candidateFirst : referenceFirst;
            std::printf("%s[", batch ? "," : "");
            for (unsigned i = 0; i < order.size(); ++i)
                std::printf("%s[%u,%.6f,%.6f]", i ? "," : "", order[i], stageMs[batch][i][0], stageMs[batch][i][1]);
            std::printf("]");
        }
        std::printf("]}\n");
    }
}
