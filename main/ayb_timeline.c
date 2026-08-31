#include "ayb_timeline.h"

#include <inttypes.h>
#include <string.h>

#include "esp_log.h"

static const char TAG[] = "ayb_tl";

static inline uint16_t rd16(const uint8_t* p) {
    return (uint16_t)(p[0] | (p[1] << 8));
}

static inline int32_t rd32(const uint8_t* p) {
    return (int32_t)((uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
                     ((uint32_t)p[3] << 24));
}

void ayb_timeline_reset(ayb_timeline_t* tl, const ayb_resource_t* res) {
    memset(tl, 0, sizeof(*tl));
    tl->res = res;
}

bool ayb_timeline_step(ayb_timeline_t* tl) {
    if (tl->frame >= tl->res->header->frame_count) return false;

    const uint8_t* base = tl->res->timeline;
    size_t         end = tl->res->timeline_len;
    size_t         p = tl->cursor;
    if (p >= end) return false;

    uint8_t count = base[p++];
    for (uint8_t i = 0; i < count; i++) {
        if (p >= end) {
            ESP_LOGE(TAG, "timeline truncated at frame %" PRIu32, tl->frame);
            return false;
        }
        uint8_t flags = base[p++];
        uint8_t kind = flags & 3u;

        if (kind == AYB_OP_ORDER) {
            uint8_t n = base[p++];
            if (n > AYB_MAX_SLOTS) {
                ESP_LOGE(TAG, "order list of %u exceeds %u slots", n, AYB_MAX_SLOTS);
                return false;
            }
            memcpy(tl->order, base + p, n);
            tl->order_len = n;
            p += n;
            continue;
        }

        uint8_t slot = base[p++];
        if (slot >= AYB_MAX_SLOTS) {
            ESP_LOGE(TAG, "slot %u out of range", slot);
            return false;
        }
        ayb_slot_t* s = &tl->slots[slot];

        if (kind == AYB_OP_REMOVE) {
            s->live = false;
            continue;
        }
        if (kind == AYB_OP_PLACE) {
            s->asset = rd16(base + p);
            p += 2;
            s->live = true;
            s->matrix[0] = 1 << 16;
            s->matrix[1] = 0;
            s->matrix[2] = 0;
            s->matrix[3] = 1 << 16;
            s->matrix[4] = 0;
            s->matrix[5] = 0;
            s->mult[0] = s->mult[1] = s->mult[2] = s->mult[3] = 255;
            s->add[0] = s->add[1] = s->add[2] = s->add[3] = 0;
        }
        if (flags & AYB_OPF_MATRIX) {
            for (int k = 0; k < 6; k++) s->matrix[k] = rd32(base + p + k * 4);
            p += 24;
        }
        if (flags & AYB_OPF_MULT) {
            memcpy(s->mult, base + p, 4);
            p += 4;
        }
        if (flags & AYB_OPF_ADD) {
            memcpy(s->add, base + p, 4);
            p += 4;
        }
    }

    tl->cursor = p;
    tl->frame++;
    return true;
}

void ayb_timeline_render(const ayb_timeline_t* tl, const ayb_target_t* target,
                         const ayb_assets_t* assets) {
    ayb_clear(target, 0, 0, 0);
    for (uint8_t i = 0; i < tl->order_len; i++) {
        uint8_t           slot = tl->order[i];
        const ayb_slot_t* s = &tl->slots[slot];
        if (!s->live || s->asset >= assets->count) continue;
        // Fold the display transform in here, so the blit only ever walks
        // axis-aligned spans in the framebuffer's own coordinate system.
        int32_t m[6];
        ayb_matrix_mul(m, target->to_fb, s->matrix);
        ayb_blit(target, &assets->items[s->asset], m, s->mult, s->add);
    }
}
