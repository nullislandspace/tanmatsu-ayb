// Replays the delta-encoded op stream into an absolute draw state.
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "ayb_compositor.h"
#include "ayb_resource.h"

typedef struct {
    uint16_t asset;
    bool     live;
    int32_t  matrix[6];   // 16.16, asset pixels -> movie pixels
    uint8_t  mult[4];
    uint8_t  add[4];
} ayb_slot_t;

typedef struct {
    const ayb_resource_t* res;
    ayb_slot_t            slots[AYB_MAX_SLOTS];
    uint8_t               order[AYB_MAX_SLOTS];
    uint8_t               order_len;
    uint32_t              frame;        // next frame to apply
    size_t                cursor;       // byte offset into the timeline section
} ayb_timeline_t;

void ayb_timeline_reset(ayb_timeline_t* tl, const ayb_resource_t* res);

// Apply exactly one frame's ops.  Returns false if the stream is exhausted.
bool ayb_timeline_step(ayb_timeline_t* tl);

// Draw the current state.
void ayb_timeline_render(const ayb_timeline_t* tl, const ayb_target_t* target,
                         const ayb_assets_t* assets);
