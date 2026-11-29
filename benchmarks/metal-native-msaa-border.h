#pragma once

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#include <array>
#include <cstdint>

static NSString* const NativeMSAABorderShader = @R"MSL(
#include <metal_stdlib>
using namespace metal;
vertex float4 border_cover(uint i [[vertex_id]]) {
    const float2 corners[] = {float2(-1, -1), float2(3, -1), float2(-1, 3)};
    return float4(corners[i], 0, 1);
}
fragment void save_fragment_border(float4 position [[position]], uint sample [[sample_id]],
                                   float4 current [[color(0), raster_order_group(0)]],
                                   device uint* border [[buffer(0)]], constant uint2& size [[buffer(1)]]) {
    uint2 pixel = uint2(position.xy);
    uint w = size.x, h = size.y;
    uint i = pixel.y == 0 ? pixel.x : pixel.y == h-1 ? w + pixel.x :
             pixel.x == 0 ? 2*w + pixel.y : 2*w + h + pixel.y;
    border[i*4+sample] = pack_float_to_unorm4x8(current);
}
)MSL";

static inline void drawNativeBorderStrips(id<MTLRenderCommandEncoder> encoder, NSUInteger width, NSUInteger height) {
    const std::array<MTLScissorRect, 4> border{{{0,0,width,1}, {0,height-1,width,1},
                                               {0,1,1,height-2}, {width-1,1,1,height-2}}};
    for (const auto& edge : border) {
        [encoder setScissorRect:edge];
        [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    }
}
