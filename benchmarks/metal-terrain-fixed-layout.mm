#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <cstdint>
#include <cstdio>

int main(int argc, char** argv) {
    @autoreleasepool {
        if (argc != 2) return 2;
        NSError* error = nil;
        NSString* original = [NSString stringWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]
                                                      encoding:NSUTF8StringEncoding error:&error];
        if (!original) return 3;
        NSString* code = [original stringByAppendingString:@"\nkernel void audit_layout(device uint4* out [[buffer(0)]]) {"
                              "out[0] = uint4(sizeof(wmgl_FixedFunction), __builtin_offsetof(wmgl_FixedFunction, wmgl_Fog),"
                              " sizeof(wmgl_FogParameters), __builtin_offsetof(wmgl_FixedFunction, wmgl_AlphaTest)); }"];
        auto device = MTLCreateSystemDefaultDevice();
        auto library = [device newLibraryWithSource:code options:nil error:&error];
        auto compiled = library ? [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"audit_layout"]
                                                                      error:&error] : nil;
        if (!compiled) {
            std::fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
            return 4;
        }
        auto buffer = [device newBufferWithLength:16 options:MTLResourceStorageModeShared];
        auto commands = [[device newCommandQueue] commandBuffer];
        auto encoder = [commands computeCommandEncoder];
        [encoder setComputePipelineState:compiled];
        [encoder setBuffer:buffer offset:0 atIndex:0];
        [encoder dispatchThreads:MTLSizeMake(1, 1, 1) threadsPerThreadgroup:MTLSizeMake(1, 1, 1)];
        [encoder endEncoding];
        [commands commit];
        [commands waitUntilCompleted];
        if (commands.status != MTLCommandBufferStatusCompleted) return 5;
        const auto* values = static_cast<const uint32_t*>(buffer.contents);
        std::printf("{\"block_bytes\":%u,\"fog_offset\":%u,\"fog_bytes\":%u,\"alpha_offset\":%u}\n",
                    values[0],values[1],values[2],values[3]);
    }
}
