#include "ayb_resource.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"

static const char TAG[] = "ayb_res";

// Where to look for ayb.bin, in order.  The first is where `make install`
// puts it; the SD card paths are a convenience for iterating on the resource
// without reinstalling the app.
static const char* const resource_paths[] = {
    "/sd/apps/at.cavac.ayb/ayb.bin",
    "/int/apps/at.cavac.ayb/ayb.bin",
    "/sd/ayb.bin",
};

static uint8_t* loaded = NULL;

// Read the whole resource into PSRAM.  It is installed beside the executable
// rather than linked in, because the app image plus a 1.6 MB blob overflows
// the 2 MB OTA partition.
static esp_err_t load_file(const char* path, uint8_t** out_data, size_t* out_size) {
    FILE* f = fopen(path, "rb");
    if (!f) {
        return ESP_ERR_NOT_FOUND;
    }
    if (fseek(f, 0, SEEK_END) != 0) {
        fclose(f);
        return ESP_FAIL;
    }
    long len = ftell(f);
    if (len <= 0) {
        fclose(f);
        return ESP_FAIL;
    }
    rewind(f);

    uint8_t* buf = heap_caps_malloc((size_t)len, MALLOC_CAP_SPIRAM);
    if (!buf) {
        ESP_LOGE(TAG, "no PSRAM for a %ld byte resource", len);
        fclose(f);
        return ESP_ERR_NO_MEM;
    }
    size_t got = 0;
    while (got < (size_t)len) {
        size_t n = fread(buf + got, 1, (size_t)len - got, f);
        if (n == 0) break;
        got += n;
    }
    fclose(f);
    if (got != (size_t)len) {
        ESP_LOGE(TAG, "short read: %u of %ld bytes", (unsigned)got, len);
        heap_caps_free(buf);
        return ESP_FAIL;
    }
    *out_data = buf;
    *out_size = got;
    return ESP_OK;
}

esp_err_t ayb_resource_open(ayb_resource_t* out) {
    memset(out, 0, sizeof(*out));

    uint8_t*  base = NULL;
    size_t    size = 0;
    esp_err_t lret = ESP_ERR_NOT_FOUND;
    for (size_t i = 0; i < sizeof(resource_paths) / sizeof(resource_paths[0]); i++) {
        lret = load_file(resource_paths[i], &base, &size);
        if (lret == ESP_OK) {
            ESP_LOGI(TAG, "loaded %s", resource_paths[i]);
            break;
        }
    }
    if (lret != ESP_OK) {
        ESP_LOGE(TAG, "could not open ayb.bin in any known location");
        return lret;
    }
    loaded = base;

    if (size < sizeof(ayb_header_t)) {
        ESP_LOGE(TAG, "resource is only %u bytes", (unsigned)size);
        ayb_resource_close(out);
        return ESP_ERR_INVALID_SIZE;
    }
    const ayb_header_t* h = (const ayb_header_t*)base;
    if (h->magic != AYB_MAGIC) {
        ESP_LOGE(TAG, "bad magic 0x%08" PRIx32, h->magic);
        ayb_resource_close(out);
        return ESP_ERR_INVALID_STATE;
    }
    if (h->version != AYB_VERSION) {
        ESP_LOGE(TAG, "resource is format v%u, this build speaks v%u", h->version, AYB_VERSION);
        ayb_resource_close(out);
        return ESP_ERR_INVALID_VERSION;
    }
    for (int i = 0; i < AYB_SEC_COUNT; i++) {
        uint32_t off = h->sections[i].offset, len = h->sections[i].length;
        if ((size_t)off + len > size) {
            ESP_LOGE(TAG, "section %d (@%" PRIu32 " +%" PRIu32 ") runs past the %u byte blob", i, off,
                     len, (unsigned)size);
            ayb_resource_close(out);
            return ESP_ERR_INVALID_SIZE;
        }
    }

    out->header       = h;
    out->assets       = (const ayb_asset_desc_t*)(base + h->sections[AYB_SEC_ASSETS].offset);
    out->asset_blob   = (const uint8_t*)(out->assets + h->asset_count);
    out->timeline     = base + h->sections[AYB_SEC_TIMELINE].offset;
    out->timeline_len = h->sections[AYB_SEC_TIMELINE].length;
    out->samples      = (const uint32_t*)(base + h->sections[AYB_SEC_SAMPLES].offset);
    out->audio        = base + h->sections[AYB_SEC_AUDIO].offset;
    out->audio_len    = h->sections[AYB_SEC_AUDIO].length;

    ESP_LOGI(TAG, "resource: %" PRIu32 " frames, %u assets, %ux%u, %" PRIu32 " Hz x%u, %u KB",
             h->frame_count, h->asset_count, h->out_w, h->out_h, h->sample_rate, h->channels,
             (unsigned)(size / 1024));
    return ESP_OK;
}

void ayb_resource_close(ayb_resource_t* res) {
    if (loaded) {
        heap_caps_free(loaded);
        loaded = NULL;
    }
    if (res) memset(res, 0, sizeof(*res));
}
