/* Evaluate the captured vertex shader's clip position and mask coordinates. */
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <cstdio>
#include <cstdlib>
#include <regex>
#include <string>

[[noreturn]] static void fail(const char* message, NSError* error = nil) {
    std::fprintf(stderr, "%s%s%s\n", message, error ? " — " : "", error ? error.localizedDescription.UTF8String : "");
    std::exit(1);
}

static std::string appendProbe(const std::string& original, bool lookupAlpha, bool materialAlpha, bool terrainLighting) {
    const std::string entry = "\nvertex main0_out main0(";
    const size_t position = original.find(entry);
    if (position == std::string::npos || original.find(entry, position + entry.size()) != std::string::npos)
        fail("Unexpected terrain vertex entry");
    const size_t implementation = original.find('{', position);
    if (implementation == std::string::npos) fail("Missing terrain vertex body");
    std::string signature = original.substr(position + entry.size(), implementation - position - entry.size());
    static const std::regex attrs(R"(\s*\[\[(buffer\([01]\)|stage_in)\]\])");
    signature = std::regex_replace(signature, attrs, "");
    if (signature.find("[[") != std::string::npos || signature.find("wmgl_DefaultUniforms") == std::string::npos)
        fail("Unmodeled terrain vertex arguments");
    return std::string(lookupAlpha ? "#define WMGL_LOOKUP_ALPHA 1\n" : "") +
           (materialAlpha ? "#define WMGL_MATERIAL_ALPHA 1\n" : "") +
           (terrainLighting ? "#define WMGL_TERRAIN_LIGHTING 1\n" : "") +
           original.substr(0, position) + "\nstatic inline main0_out originalTerrainVertex(" + signature +
           original.substr(implementation) + R"(
struct TerrainProbeInput {
#ifdef WMGL_LOOKUP_ALPHA
    packed_float3 position;
    uchar4 color;
#else
    packed_float3 position, normal;
#endif
};
struct TerrainProbeOutput {
    float4 clip;
    float2 maskUV;
    float2 reserved;
#ifdef WMGL_MATERIAL_ALPHA
    float4 material;
    float4 color;
#endif
#ifdef WMGL_TERRAIN_LIGHTING
    float4 coordinate01;
    float4 coordinate23;
    float4 coordinate4AndFog;
    float4 primary;
    float4 secondary;
#endif
};
vertex void terrain_probe(uint index [[vertex_id]],
                            constant wmgl_DefaultUniforms& env [[buffer(0)]],
                            constant wmgl_DriverUniforms& driver [[buffer(1)]],
                            constant uint& layerCount [[buffer(2)]],
                            device const TerrainProbeInput* input [[buffer(20)]],
                            device TerrainProbeOutput* output [[buffer(21)]]) {
    main0_in in = {};
    in.wmgl_Vertex = float4(float3(input[index].position), 1.0);
#ifdef WMGL_LOOKUP_ALPHA
    in.arb_attrib4 = float4(input[index].color) / 255.0;
    const auto projected = originalTerrainVertex(driver, in, env);
#ifdef WMGL_MATERIAL_ALPHA
    output[index] = {projected.gl_Position, projected.ff_tc1.xy, float2(projected.ff_front.w, 0.0),
                     projected.ff_tc0, projected.ff_front};
#else
    output[index] = {projected.gl_Position, projected.ff_tc1.xy, float2(projected.ff_front.w, 0.0)};
#endif
#else
    in.arb_attrib3 = float4(float3(input[index].normal), 1.0);
    const auto projected = originalTerrainVertex(driver, in, env);
    const float2 uv = layerCount == 1 ? projected.ff_tc2.xy :
                     layerCount == 2 ? projected.ff_tc3.xy : projected.ff_tc4.xy;
#ifdef WMGL_TERRAIN_LIGHTING
    output[index] = {projected.gl_Position, uv, float2(0.0),
                     float4(projected.ff_tc0.xy, projected.ff_tc1.xy),
                     float4(projected.ff_tc2.xy, projected.ff_tc3.xy),
                     float4(projected.ff_tc4.xy, projected.ff_fogCoord, 0.0),
                     projected.ff_front, projected.ff_frontSecondary};
#else
    output[index] = {projected.gl_Position, uv, float2(0.0)};
#endif
#endif
}
)";
}

static NSData* readFile(NSString* directory, NSString* relative) {
    if (![relative isKindOfClass:[NSString class]] || ![relative.lastPathComponent isEqualToString:relative])
        fail("Invalid captured geometry file name");
    NSError* error = nil;
    NSData* data = [NSData dataWithContentsOfFile:[directory stringByAppendingPathComponent:relative]
                                         options:NSDataReadingMappedIfSafe error:&error];
    if (!data) fail("Unable to load the captured geometry", error);
    return data;
}

static id<MTLBuffer> loadBuffer(id<MTLDevice> device, NSString* directory, NSDictionary* manifest) {
    NSData* bytes = readFile(directory, manifest[@"path"]);
    if (!bytes.length || bytes.length != [manifest[@"bytes"] unsignedLongLongValue])
        fail("The captured buffer differs from its declared size");
    auto buffer = [device newBufferWithBytes:bytes.bytes length:bytes.length options:MTLResourceStorageModeShared];
    if (!buffer) fail("Unable to import the captured native buffer");
    return buffer;
}

int main(int argc, char** argv) {
    @autoreleasepool {
        const bool materialAlpha = argc == 4 && std::string(argv[3]) == "--material-alpha";
        const bool lookupAlpha = materialAlpha || (argc == 4 && std::string(argv[3]) == "--lookup-alpha");
        const bool terrainLighting = argc == 4 && std::string(argv[3]) == "--terrain-lighting";
        if (argc != (lookupAlpha || terrainLighting ? 4 : 3))
            fail("usage: terrain-vertex-probe INPUTS OUTPUT [--lookup-alpha|--material-alpha|--terrain-lighting]");
        NSString* input = [NSString stringWithUTF8String:argv[1]];
        NSString* output = [NSString stringWithUTF8String:argv[2]];
        NSError* error = nil;
        if (![[NSFileManager defaultManager] createDirectoryAtPath:output withIntermediateDirectories:YES attributes:nil error:&error])
            fail("Unable to create the replay output directory", error);
        NSData* json = readFile(input, @"geometry.json");
        NSDictionary* manifest = [NSJSONSerialization JSONObjectWithData:json options:0 error:&error];
        NSArray* draws = manifest[@"draws"];
        if (!draws.count || draws.count > 131) fail("Missing captured terrain draws", error);
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        auto queue = [device newCommandQueue];
        if (!queue) fail("Unable to create the native replay queue");

        NSMutableDictionary<NSString*, id<MTLRenderPipelineState>>* programs = [NSMutableDictionary new];
        NSMutableArray<id<MTLBuffer>>* results = [NSMutableArray new];
        NSUInteger vertices = 0;
        id<MTLCommandBuffer> commands = [queue commandBuffer];
        auto descriptor = [MTLRenderPassDescriptor renderPassDescriptor];
        descriptor.renderTargetWidth = 1;
        descriptor.renderTargetHeight = 1;
        descriptor.defaultRasterSampleCount = 1;
        auto encoder = [commands renderCommandEncoderWithDescriptor:descriptor];
        if (!encoder) fail("Unable to open the no-raster vertex replay");
        for (NSDictionary* draw in draws) {
            NSString* key = draw[@"vertex_program"];
            id<MTLRenderPipelineState> pipeline = programs[key];
            if (!pipeline) {
                NSData* nativeMSL = readFile(input, [key stringByAppendingString:@".metal"]);
                std::string transformed =
                    appendProbe(std::string(static_cast<const char*>(nativeMSL.bytes), nativeMSL.length),
                                lookupAlpha, materialAlpha, terrainLighting);
                auto options = [MTLCompileOptions new];
                options.languageVersion = MTLLanguageVersion3_1;
                options.mathMode = MTLMathModeRelaxed;
                options.preserveInvariance = YES;
                auto library = [device newLibraryWithSource:[NSString stringWithUTF8String:transformed.c_str()]
                                                     options:options error:&error];
                if (!library) fail("Unable to compile the captured terrain vertex code", error);
                auto pipe = [MTLRenderPipelineDescriptor new];
                pipe.vertexFunction = [library newFunctionWithName:@"terrain_probe"];
                pipe.rasterizationEnabled = NO;
                pipeline = [device newRenderPipelineStateWithDescriptor:pipe error:&error];
                if (!pipeline) fail("Unable to build the original vertex replay pipeline", error);
                programs[key] = pipeline;
            }
            auto ubo = loadBuffer(device, input, draw[@"uniforms"]);
            auto driver = loadBuffer(device, input, draw[@"driver"]);
            auto positions = loadBuffer(device, input, draw[@"vertices"]);
            const NSUInteger count = [draw[@"unique_vertices"] unsignedLongLongValue];
            uint32_t layers = [draw[@"layers"] unsignedIntValue];
            if (!count || count > 1048576 || positions.length != count * (lookupAlpha ? 16 : 24) ||
                driver.length != 16 || layers < 1 || layers > 3)
                fail("Unexpected native input layout");
            const size_t resultStride = terrainLighting ? 112 : materialAlpha ? 64 : 32;
            auto captured = [device newBufferWithLength:count * resultStride
                                               options:MTLResourceStorageModeShared];
            if (!captured) fail("Unable to allocate the vertex replay result");
            [results addObject:captured];
            [encoder setRenderPipelineState:pipeline];
            [encoder setVertexBuffer:ubo offset:0 atIndex:0];
            [encoder setVertexBuffer:driver offset:0 atIndex:1];
            [encoder setVertexBytes:&layers length:sizeof(layers) atIndex:2];
            [encoder setVertexBuffer:positions offset:0 atIndex:20];
            [encoder setVertexBuffer:captured offset:0 atIndex:21];
            [encoder drawPrimitives:MTLPrimitiveTypePoint vertexStart:0 vertexCount:count];
            vertices += count;
        }
        [encoder endEncoding];
        [commands commit];
        [commands waitUntilCompleted];
        if (commands.status != MTLCommandBufferStatusCompleted)
            fail("Native vertex replay failed", commands.error);
        for (NSUInteger i = 0; i < draws.count; ++i) {
            auto index = [draws[i][@"draw"] unsignedIntValue];
            NSString* path = [output stringByAppendingPathComponent:[NSString stringWithFormat:@"draw-%03u-clip.bin", index]];
            id<MTLBuffer> result = results[i];
            NSData* bytes = [NSData dataWithBytesNoCopy:result.contents length:result.length freeWhenDone:NO];
            if (![bytes writeToFile:path options:NSDataWritingAtomic error:&error]) fail("Unable to save captured outputs", error);
        }
        std::printf("{\"draws\":%lu,\"programs\":%lu,\"replayed_vertices\":%lu}\n",
                    draws.count, programs.count, vertices);
    }
}
