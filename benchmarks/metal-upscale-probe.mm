/* Measure MetalFX spatial upscaling to native 5K on real resolved raid outputs. Non-native diagnostic. */
#import <Foundation/Foundation.h>
#import <ImageIO/ImageIO.h>
#import <Metal/Metal.h>
#import <MetalFX/MetalFX.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

constexpr NSUInteger Width = 5120, Height = 2880;
constexpr size_t ImageBytes = Width * Height * 4;

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static const char* kernels = R"MSL(
#include <metal_stdlib>
using namespace metal;

// Exact area average of the native image over each lower-resolution pixel footprint.
kernel void area_down(texture2d<float, access::read> source [[texture(0)]],
                      texture2d<float, access::write> target [[texture(1)]],
                      uint2 pixel [[thread_position_in_grid]]) {
    const uint w = target.get_width(), h = target.get_height();
    if (pixel.x >= w || pixel.y >= h) return;
    const float sx = float(source.get_width()) / float(w), sy = float(source.get_height()) / float(h);
    const float x0 = pixel.x * sx, x1 = x0 + sx, y0 = pixel.y * sy, y1 = y0 + sy;
    float4 sum = 0.0f;
    for (uint y = uint(floor(y0)); float(y) < y1; ++y) {
        const float wy = min(y1, float(y + 1)) - max(y0, float(y));
        for (uint x = uint(floor(x0)); float(x) < x1; ++x) {
            const float wx = min(x1, float(x + 1)) - max(x0, float(x));
            sum += wx * wy * source.read(uint2(x, y));
        }
    }
    target.write(sum / (sx * sy), pixel);
}

kernel void bilinear_up(texture2d<float> source [[texture(0)]], texture2d<float, access::write> target [[texture(1)]],
                        sampler linear [[sampler(0)]], uint2 pixel [[thread_position_in_grid]]) {
    if (pixel.x >= target.get_width() || pixel.y >= target.get_height()) return;
    const float2 uv = (float2(pixel) + 0.5f) / float2(target.get_width(), target.get_height());
    target.write(source.sample(linear, uv, level(0)), pixel);
}
)MSL";

static NSData* readFile(const char* path) {
    NSError* error = nil;
    NSData* data = [NSData dataWithContentsOfFile:[NSString stringWithUTF8String:path] options:NSDataReadingMappedIfSafe error:&error];
    if (data.length != ImageBytes) fail("Expected a 5120 x 2880 RGBA8 resolved output", error);
    return data;
}

static id<MTLTexture> texture(id<MTLDevice> device, NSUInteger w, NSUInteger h, MTLTextureUsage usage,
                              MTLStorageMode mode = MTLStorageModePrivate) {
    auto descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm width:w height:h mipmapped:NO];
    descriptor.usage = usage;
    descriptor.storageMode = mode;
    auto result = [device newTextureWithDescriptor:descriptor];
    if (!result) fail("Unable to allocate an upscale texture");
    return result;
}

struct Quality {
    double psnr = 0, meanAbs = 0, over16 = 0, over48 = 0, gradientRatio = 0;
};

static Quality quality(const uint8_t* candidate, const uint8_t* native) {
    double squared = 0, absolute = 0, gradCandidate = 0, gradNative = 0;
    size_t over16 = 0, over48 = 0;
    for (size_t y = 0; y < Height; ++y) {
        for (size_t x = 0; x < Width; ++x) {
            const size_t at = (y * Width + x) * 4;
            int worst = 0;
            for (unsigned c = 0; c < 3; ++c) {
                const int delta = int(candidate[at + c]) - int(native[at + c]);
                squared += double(delta) * delta;
                absolute += std::abs(delta);
                worst = std::max(worst, std::abs(delta));
                if (x + 1 < Width) {
                    gradCandidate += std::abs(int(candidate[at + 4 + c]) - int(candidate[at + c]));
                    gradNative += std::abs(int(native[at + 4 + c]) - int(native[at + c]));
                }
            }
            over16 += worst > 16;
            over48 += worst > 48;
        }
    }
    const double values = double(Width) * Height * 3;
    Quality q;
    const double mse = squared / values;
    q.psnr = mse > 0 ? 10.0 * std::log10(255.0 * 255.0 / mse) : 999.0;
    q.meanAbs = absolute / values;
    q.over16 = double(over16) / (double(Width) * Height);
    q.over48 = double(over48) / (double(Width) * Height);
    q.gradientRatio = gradNative > 0 ? gradCandidate / gradNative : 0;
    return q;
}

static void writeCrop(NSString* folder, NSString* name, const uint8_t* rgba, NSUInteger x0, NSUInteger y0,
                      NSUInteger w, NSUInteger h) {
    std::vector<uint8_t> crop(w * h * 4);
    for (NSUInteger y = 0; y < h; ++y)
        std::memcpy(crop.data() + y * w * 4, rgba + ((y0 + y) * Width + x0) * 4, w * 4);
    auto space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    auto provider = CGDataProviderCreateWithData(nullptr, crop.data(), crop.size(), nullptr);
    auto image = CGImageCreate(w, h, 8, 32, w * 4, space, kCGImageAlphaNoneSkipLast | kCGBitmapByteOrderDefault,
                               provider, nullptr, false, kCGRenderingIntentDefault);
    NSURL* url = [NSURL fileURLWithPath:[folder stringByAppendingPathComponent:name]];
    auto destination = CGImageDestinationCreateWithURL((__bridge CFURLRef)url, (__bridge CFStringRef)UTTypePNG.identifier, 1, nullptr);
    if (!destination) fail("Unable to save a private crop");
    CGImageDestinationAddImage(destination, image, nullptr);
    if (!CGImageDestinationFinalize(destination)) fail("Unable to finalize a private crop");
    CFRelease(destination);
    CGImageRelease(image);
    CGDataProviderRelease(provider);
    CGColorSpaceRelease(space);
}

int main(int argc, char** argv) {
    @autoreleasepool {
        if (argc < 3) fail("usage: metal-upscale-probe PRIVATE_OUTPUT RESOLVED_5K.rgba...");
        NSString* output = [NSString stringWithUTF8String:argv[1]];
        NSError* error = nil;
        if (![[NSFileManager defaultManager] createDirectoryAtPath:output withIntermediateDirectories:YES attributes:nil error:&error])
            fail("Unable to create the private output folder", error);
        auto device = MTLCreateSystemDefaultDevice();
        auto queue = [device newCommandQueue];
        std::printf("{\"label\":\"non-native upscaling diagnostic\",\"device\":\"%s\",\"apple9\":%s,\"metal4\":%s,"
                    "\"rasterization_rate_map_1_layer\":%s,\"rasterization_rate_map_2_layers\":%s,"
                    "\"metalfx_spatial\":%s,\"metalfx_temporal\":%s,\"metalfx_temporal_scale\":[%.3f,%.3f],"
                    "\"metalfx_frame_interpolator\":%s",
                    device.name.UTF8String, [device supportsFamily:MTLGPUFamilyApple9] ? "true" : "false",
                    [device supportsFamily:MTLGPUFamilyMetal4] ? "true" : "false",
                    [device supportsRasterizationRateMapWithLayerCount:1] ? "true" : "false",
                    [device supportsRasterizationRateMapWithLayerCount:2] ? "true" : "false",
                    [MTLFXSpatialScalerDescriptor supportsDevice:device] ? "true" : "false",
                    [MTLFXTemporalScalerDescriptor supportsDevice:device] ? "true" : "false",
                    [MTLFXTemporalScalerDescriptor supportedInputContentMinScaleForDevice:device],
                    [MTLFXTemporalScalerDescriptor supportedInputContentMaxScaleForDevice:device],
                    [MTLFXFrameInterpolatorDescriptor supportsDevice:device] ? "true" : "false");
        if (![MTLFXSpatialScalerDescriptor supportsDevice:device]) fail("MetalFX spatial scaling is unavailable");

        auto options = [MTLCompileOptions new];
        auto library = [device newLibraryWithSource:[NSString stringWithUTF8String:kernels] options:options error:&error];
        auto down = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"area_down"] error:&error];
        auto up = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"bilinear_up"] error:&error];
        if (!down || !up) fail("Unable to build resampling kernels", error);
        auto linearDesc = [MTLSamplerDescriptor new];
        linearDesc.minFilter = linearDesc.magFilter = MTLSamplerMinMagFilterLinear;
        linearDesc.sAddressMode = linearDesc.tAddressMode = MTLSamplerAddressModeClampToEdge;
        auto linear = [device newSamplerStateWithDescriptor:linearDesc];

        auto native = texture(device, Width, Height, MTLTextureUsageShaderRead, MTLStorageModeShared);
        auto upscaled = texture(device, Width, Height, MTLTextureUsageShaderWrite | MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead,
                                MTLStorageModeShared);
        const std::array<std::array<NSUInteger, 2>, 3> inputs{{{3840, 2160}, {3200, 1800}, {2560, 1440}}};
        const auto dispatch = [](id<MTLComputeCommandEncoder> encoder, id<MTLTexture> t) {
            [encoder dispatchThreads:MTLSizeMake(t.width, t.height, 1) threadsPerThreadgroup:MTLSizeMake(16, 8, 1)];
        };
        const auto finish = [](id<MTLCommandBuffer> commands) {
            [commands commit];
            [commands waitUntilCompleted];
            if (commands.status != MTLCommandBufferStatusCompleted) fail("A resampling command buffer failed", commands.error);
            return (commands.GPUEndTime - commands.GPUStartTime) * 1000.0;
        };
        std::printf(",\"scales\":[");
        for (unsigned s = 0; s < inputs.size(); ++s) {
            const NSUInteger iw = inputs[s][0], ih = inputs[s][1];
            auto low = texture(device, iw, ih, MTLTextureUsageShaderRead | MTLTextureUsageShaderWrite);
            auto descriptor = [MTLFXSpatialScalerDescriptor new];
            descriptor.inputWidth = iw;
            descriptor.inputHeight = ih;
            descriptor.outputWidth = Width;
            descriptor.outputHeight = Height;
            descriptor.colorTextureFormat = descriptor.outputTextureFormat = MTLPixelFormatRGBA8Unorm;
            descriptor.colorProcessingMode = MTLFXSpatialScalerColorProcessingModePerceptual;
            auto scaler = [descriptor newSpatialScalerWithDevice:device];
            if (!scaler) fail("Unable to create the MetalFX spatial scaler");
            if ((scaler.colorTextureUsage & ~low.usage) || (scaler.outputTextureUsage & ~upscaled.usage))
                fail("The MetalFX texture usage requirements are unmet");
            scaler.colorTexture = low;
            scaler.outputTexture = upscaled;
            scaler.inputContentWidth = iw;
            scaler.inputContentHeight = ih;
            std::printf("%s{\"input\":[%lu,%lu],\"pixel_fraction\":%.6f,\"frames\":[", s ? "," : "", iw, ih,
                        double(iw * ih) / double(Width * Height));
            for (int f = 2; f < argc; ++f) {
                NSData* reference = readFile(argv[f]);
                [native replaceRegion:MTLRegionMake2D(0, 0, Width, Height) mipmapLevel:0 withBytes:reference.bytes bytesPerRow:Width * 4];
                auto commands = [queue commandBuffer];
                auto encoder = [commands computeCommandEncoder];
                [encoder setComputePipelineState:down];
                [encoder setTexture:native atIndex:0];
                [encoder setTexture:low atIndex:1];
                dispatch(encoder, low);
                [encoder endEncoding];
                finish(commands);
                std::array<Quality, 2> result;
                std::array<std::vector<uint8_t>, 2> images{std::vector<uint8_t>(ImageBytes), std::vector<uint8_t>(ImageBytes)};
                for (unsigned method = 0; method < 2; ++method) {
                    commands = [queue commandBuffer];
                    if (method == 0) {
                        [scaler encodeToCommandBuffer:commands];
                    } else {
                        encoder = [commands computeCommandEncoder];
                        [encoder setComputePipelineState:up];
                        [encoder setTexture:low atIndex:0];
                        [encoder setTexture:upscaled atIndex:1];
                        [encoder setSamplerState:linear atIndex:0];
                        dispatch(encoder, upscaled);
                        [encoder endEncoding];
                    }
                    finish(commands);
                    [upscaled getBytes:images[method].data() bytesPerRow:Width * 4 fromRegion:MTLRegionMake2D(0, 0, Width, Height) mipmapLevel:0];
                    result[method] = quality(images[method].data(), static_cast<const uint8_t*>(reference.bytes));
                }
                if (f == 2) {
                    const auto* bytes = static_cast<const uint8_t*>(reference.bytes);
                    const NSUInteger cx = 2048, cy = 1152, bx = 2048, by = 2880 - 576;
                    if (s == 0) {
                        writeCrop(output, @"native-center.png", bytes, cx, cy, 1024, 576);
                        writeCrop(output, @"native-bottom.png", bytes, bx, by, 1024, 576);
                    }
                    writeCrop(output, [NSString stringWithFormat:@"metalfx-%lu-center.png", ih], images[0].data(), cx, cy, 1024, 576);
                    writeCrop(output, [NSString stringWithFormat:@"metalfx-%lu-bottom.png", ih], images[0].data(), bx, by, 1024, 576);
                    writeCrop(output, [NSString stringWithFormat:@"bilinear-%lu-center.png", ih], images[1].data(), cx, cy, 1024, 576);
                }
                std::printf("%s{\"source\":\"%s\"", f > 2 ? "," : "", [[NSString stringWithUTF8String:argv[f]] lastPathComponent].UTF8String);
                const char* names[] = {"metalfx_spatial", "bilinear"};
                for (unsigned method = 0; method < 2; ++method)
                    std::printf(",\"%s\":{\"psnr_db\":%.3f,\"mean_abs\":%.4f,\"pixels_over_16\":%.6f,"
                                "\"pixels_over_48\":%.6f,\"horizontal_gradient_ratio\":%.4f}",
                                names[method], result[method].psnr, result[method].meanAbs, result[method].over16,
                                result[method].over48, result[method].gradientRatio);
                std::printf("}");
            }
            // Paired GPU service: MetalFX scaler and the bilinear baseline in alternating order.
            constexpr unsigned warm = 12, pairs = 48;
            std::vector<std::array<double, 2>> timing;
            for (unsigned i = 0; i < warm + pairs; ++i) {
                @autoreleasepool {
                    std::array<double, 2> pair{};
                    const std::array<unsigned, 2> order = i % 2 ? std::array<unsigned, 2>{1, 0} : std::array<unsigned, 2>{0, 1};
                    for (unsigned method : order) {
                        auto commands = [queue commandBuffer];
                        if (method == 0) {
                            [scaler encodeToCommandBuffer:commands];
                        } else {
                            auto encoder = [commands computeCommandEncoder];
                            [encoder setComputePipelineState:up];
                            [encoder setTexture:low atIndex:0];
                            [encoder setTexture:upscaled atIndex:1];
                            [encoder setSamplerState:linear atIndex:0];
                            dispatch(encoder, upscaled);
                            [encoder endEncoding];
                        }
                        pair[method] = finish(commands);
                    }
                    if (i >= warm) timing.push_back(pair);
                }
            }
            std::printf("],\"gpu_ms\":[");
            for (size_t i = 0; i < timing.size(); ++i)
                std::printf("%s[%.6f,%.6f]", i ? "," : "", timing[i][0], timing[i][1]);
            std::printf("]}");
        }
        std::printf("]}\n");
    }
}
