// Startup decode of every asset in the resource into RGBA8888 PSRAM buffers.
#pragma once

#include <stdint.h>

#include "ayb_resource.h"
#include "esp_err.h"

typedef struct {
    uint16_t  width;
    uint16_t  height;
    uint8_t*  pixels;   // width * height * 4, RGBA8888
} ayb_asset_t;

typedef struct {
    ayb_asset_t* items;
    uint16_t     count;
    size_t       bytes;      // total PSRAM held by decoded pixels
} ayb_assets_t;

esp_err_t ayb_assets_decode(const ayb_resource_t* res, ayb_assets_t* out);
void      ayb_assets_free(ayb_assets_t* assets);
