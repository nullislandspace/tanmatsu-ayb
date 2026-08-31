#include "ayb_compositor.h"

#include <string.h>

#define FP_SHIFT 16
#define FP_ONE   (1 << FP_SHIFT)

static inline uint16_t pack565(uint32_t r, uint32_t g, uint32_t b) {
    return (uint16_t)(((r & 0xF8u) << 8) | ((g & 0xFCu) << 3) | (b >> 3));
}

static inline uint16_t maybe_swap(const ayb_target_t* t, uint16_t v) {
    return t->swap_bytes ? (uint16_t)((v >> 8) | (v << 8)) : v;
}

void ayb_matrix_mul(int32_t r[6], const int32_t a[6], const int32_t b[6]) {
    int64_t t0 = (int64_t)a[0] * b[0] + (int64_t)a[2] * b[1];
    int64_t t1 = (int64_t)a[1] * b[0] + (int64_t)a[3] * b[1];
    int64_t t2 = (int64_t)a[0] * b[2] + (int64_t)a[2] * b[3];
    int64_t t3 = (int64_t)a[1] * b[2] + (int64_t)a[3] * b[3];
    int64_t t4 = (int64_t)a[0] * b[4] + (int64_t)a[2] * b[5];
    int64_t t5 = (int64_t)a[1] * b[4] + (int64_t)a[3] * b[5];
    r[0] = (int32_t)(t0 >> 16);
    r[1] = (int32_t)(t1 >> 16);
    r[2] = (int32_t)(t2 >> 16);
    r[3] = (int32_t)(t3 >> 16);
    r[4] = (int32_t)(t4 >> 16) + a[4];
    r[5] = (int32_t)(t5 >> 16) + a[5];
}

static inline void unpack565(const ayb_target_t* t, uint16_t v, uint32_t* r, uint32_t* g,
                             uint32_t* b) {
    if (t->swap_bytes) v = (uint16_t)((v >> 8) | (v << 8));
    *r = ((v >> 11) & 0x1Fu) * 255u / 31u;
    *g = ((v >> 5) & 0x3Fu) * 255u / 63u;
    *b = (v & 0x1Fu) * 255u / 31u;
}

static inline uint8_t tint(uint32_t c, uint8_t mult, uint8_t add) {
    uint32_t v = (c * mult) / 255u + add;
    return (uint8_t)(v > 255u ? 255u : v);
}

void ayb_clear(const ayb_target_t* t, uint8_t r, uint8_t g, uint8_t b) {
    uint16_t v = maybe_swap(t, pack565(r, g, b));
    for (int y = t->clip_y0; y < t->clip_y1; y++) {
        uint16_t* row = t->pixels + (size_t)y * t->stride;
        for (int x = t->clip_x0; x < t->clip_x1; x++) {
            row[x] = v;
        }
    }
}

// Solid 1x1 assets are stretched over large areas (the mattes and the fades),
// so they get a rect fill instead of a per-pixel texture fetch.
static void blit_solid(const ayb_target_t* t, const ayb_asset_t* a, const int32_t m[6],
                       const uint8_t mult[4], const uint8_t add[4], int x0, int y0, int x1,
                       int y1) {
    (void)m;
    const uint8_t* px = a->pixels;
    uint32_t alpha = (uint32_t)px[3] * mult[3] / 255u;
    if (alpha == 0) return;
    uint8_t sr = tint(px[0], mult[0], add[0]);
    uint8_t sg = tint(px[1], mult[1], add[1]);
    uint8_t sb = tint(px[2], mult[2], add[2]);

    if (alpha >= 255) {
        uint16_t v = maybe_swap(t, pack565(sr, sg, sb));
        for (int y = y0; y < y1; y++) {
            uint16_t* row = t->pixels + (size_t)y * t->stride;
            for (int x = x0; x < x1; x++) row[x] = v;
        }
        return;
    }
    uint32_t ia = 255u - alpha;
    for (int y = y0; y < y1; y++) {
        uint16_t* row = t->pixels + (size_t)y * t->stride;
        for (int x = x0; x < x1; x++) {
            uint32_t dr, dg, db;
            unpack565(t, row[x], &dr, &dg, &db);
            row[x] = maybe_swap(t, pack565((sr * alpha + dr * ia) / 255u,
                                           (sg * alpha + dg * ia) / 255u,
                                           (sb * alpha + db * ia) / 255u));
        }
    }
}

void ayb_blit(const ayb_target_t* t, const ayb_asset_t* a, const int32_t m[6],
              const uint8_t mult[4], const uint8_t add[4]) {
    if (!a->pixels || a->width == 0 || a->height == 0) return;

    const float fa = m[0] / 65536.0f, fb = m[1] / 65536.0f;
    const float fc = m[2] / 65536.0f, fd = m[3] / 65536.0f;
    const float ftx = m[4] / 65536.0f, fty = m[5] / 65536.0f;
    const float det = fa * fd - fb * fc;
    if (det > -1e-9f && det < 1e-9f) return;

    // Bounding box of the transformed asset rectangle, clipped to the movie.
    const float w = (float)a->width, h = (float)a->height;
    float cx[4] = {ftx, fa * w + ftx, fc * h + ftx, fa * w + fc * h + ftx};
    float cy[4] = {fty, fb * w + fty, fd * h + fty, fb * w + fd * h + fty};
    float minx = cx[0], maxx = cx[0], miny = cy[0], maxy = cy[0];
    for (int i = 1; i < 4; i++) {
        if (cx[i] < minx) minx = cx[i];
        if (cx[i] > maxx) maxx = cx[i];
        if (cy[i] < miny) miny = cy[i];
        if (cy[i] > maxy) maxy = cy[i];
    }
    int x0 = (int)minx, x1 = (int)maxx + 1;
    int y0 = (int)miny, y1 = (int)maxy + 1;
    if (x0 < t->clip_x0) x0 = t->clip_x0;
    if (y0 < t->clip_y0) y0 = t->clip_y0;
    if (x1 > t->clip_x1) x1 = t->clip_x1;
    if (y1 > t->clip_y1) y1 = t->clip_y1;
    if (x0 >= x1 || y0 >= y1) return;

    if (a->width == 1 && a->height == 1) {
        blit_solid(t, a, m, mult, add, x0, y0, x1, y1);
        return;
    }

    // Inverse matrix, stepped across the span in 16.16 fixed point.
    const float ia = fd / det, ib = -fb / det;
    const float ic = -fc / det, id = fa / det;
    const float itx = -(ia * ftx + ic * fty);
    const float ity = -(ib * ftx + id * fty);
    const int32_t dudx = (int32_t)(ia * FP_ONE);
    const int32_t dvdx = (int32_t)(ib * FP_ONE);

    const uint32_t aw = a->width, ah = a->height;

    for (int y = y0; y < y1; y++) {
        const float px = x0 + 0.5f, py = y + 0.5f;
        int32_t u = (int32_t)((ia * px + ic * py + itx) * FP_ONE);
        int32_t v = (int32_t)((ib * px + id * py + ity) * FP_ONE);
        uint16_t* row = t->pixels + (size_t)y * t->stride;

        for (int x = x0; x < x1; x++, u += dudx, v += dvdx) {
            int32_t su = u >> FP_SHIFT;
            int32_t sv = v >> FP_SHIFT;
            if (su < 0 || sv < 0 || (uint32_t)su >= aw || (uint32_t)sv >= ah) continue;

            const uint8_t* s = a->pixels + (((size_t)sv * aw) + su) * 4u;
            uint32_t alpha = (uint32_t)s[3] * mult[3] / 255u;
            if (alpha == 0) continue;

            uint8_t sr = tint(s[0], mult[0], add[0]);
            uint8_t sg = tint(s[1], mult[1], add[1]);
            uint8_t sb = tint(s[2], mult[2], add[2]);

            if (alpha >= 255) {
                row[x] = maybe_swap(t, pack565(sr, sg, sb));
            } else {
                uint32_t dr, dg, db, inv = 255u - alpha;
                unpack565(t, row[x], &dr, &dg, &db);
                row[x] = maybe_swap(t, pack565((sr * alpha + dr * inv) / 255u,
                                               (sg * alpha + dg * inv) / 255u,
                                               (sb * alpha + db * inv) / 255u));
            }
        }
    }
}
