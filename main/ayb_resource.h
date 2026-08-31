// Access to the embedded ayb.bin resource blob.
#pragma once

#include <stddef.h>
#include <stdint.h>

#include "ayb_format.h"
#include "esp_err.h"

typedef struct {
    const ayb_header_t*     header;
    const ayb_asset_desc_t* assets;      // asset_count descriptors
    const uint8_t*          asset_blob;  // payloads, offsets are relative to this
    const uint8_t*          timeline;
    size_t                  timeline_len;
    const uint32_t*         samples;     // cumulative source samples per frame
    const uint8_t*          audio;
    size_t                  audio_len;
} ayb_resource_t;

// Load the resource into PSRAM and validate its header.
esp_err_t ayb_resource_open(ayb_resource_t* out);
void      ayb_resource_close(ayb_resource_t* res);
