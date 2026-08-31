// Affine sprite compositor writing RGB565 straight into the PAX framebuffer.
//
// The display transform (rotation, centering) is folded into each blit matrix
// rather than handled as a special case, so the inner loop only ever walks
// axis-aligned spans in the framebuffer's own coordinate system.
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "ayb_assets.h"

typedef struct {
    uint16_t* pixels;      // RGB565, framebuffer's native layout
    int       stride;      // pixels per row
    int       clip_x0, clip_y0, clip_x1, clip_y1;   // framebuffer coords
    bool      swap_bytes;
    int32_t   to_fb[6];    // 16.16: movie pixels -> framebuffer pixels
} ayb_target_t;

// result = a * b  (apply b first, then a), all 16.16 fixed point.
void ayb_matrix_mul(int32_t result[6], const int32_t a[6], const int32_t b[6]);

void ayb_clear(const ayb_target_t* t, uint8_t r, uint8_t g, uint8_t b);

// `m` maps asset pixels directly to framebuffer pixels.
void ayb_blit(const ayb_target_t* t, const ayb_asset_t* asset, const int32_t m[6],
              const uint8_t mult[4], const uint8_t add[4]);
