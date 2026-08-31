#include "ayb_assets.h"

#include <inttypes.h>
#include <string.h>

#include "driver/jpeg_decode.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "miniz.h"

static const char TAG[] = "ayb_assets";

// The hardware decoder writes 16-pixel-aligned rows, so its scratch buffer is
// sized from the aligned dimensions and the result is cropped on copy-out.
#define ALIGN16(v) (((v) + 15u) & ~15u)

typedef struct {
    jpeg_decoder_handle_t engine;
    uint8_t*              rgb;        // aligned RGB888 scratch
    size_t                rgb_size;
    uint8_t*              input;      // DMA-capable copy of the JPEG bytes
    size_t                input_size;
    uint8_t*              alpha;      // inflated alpha plane scratch
    size_t                alpha_size;
} decode_ctx_t;

// tinfl_decompress_mem_to_mem() declares a tinfl_decompressor (~11 KB) as a
// local, which blows the main task's stack. Keep that state on the heap and
// drive the low-level entry point instead.
static tinfl_decompressor* inflater = NULL;

static esp_err_t inflate_exact(const uint8_t* src, size_t src_len, uint8_t* dst, size_t dst_len) {
    if (!inflater) {
        return ESP_ERR_INVALID_STATE;
    }
    tinfl_init(inflater);
    size_t       in_len = src_len;
    size_t       out_len = dst_len;
    tinfl_status st = tinfl_decompress(inflater, src, &in_len, dst, dst, &out_len,
                                       TINFL_FLAG_PARSE_ZLIB_HEADER |
                                           TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF);
    if (st != TINFL_STATUS_DONE) {
        ESP_LOGE(TAG, "inflate failed with status %d (%u -> %u bytes)", (int)st, (unsigned)src_len,
                 (unsigned)dst_len);
        return ESP_ERR_INVALID_CRC;
    }
    if (out_len != dst_len) {
        ESP_LOGE(TAG, "inflate produced %u bytes, expected %u", (unsigned)out_len,
                 (unsigned)dst_len);
        return ESP_ERR_INVALID_SIZE;
    }
    return ESP_OK;
}

static const char* sampling_name(jpeg_down_sampling_type_t s) {
    switch (s) {
        case JPEG_DOWN_SAMPLING_YUV444: return "YUV444";
        case JPEG_DOWN_SAMPLING_YUV422: return "YUV422";
        case JPEG_DOWN_SAMPLING_YUV420: return "YUV420";
        case JPEG_DOWN_SAMPLING_GRAY: return "GRAY";
        default: return "unsupported";
    }
}

static esp_err_t decode_jpeg_asset(decode_ctx_t* ctx, const ayb_asset_desc_t* d, const uint8_t* src,
                                   ayb_asset_t* out, uint16_t index) {
    if (d->data_len > ctx->input_size) {
        ESP_LOGE(TAG, "JPEG is %" PRIu32 " bytes, scratch holds %u", d->data_len,
                 (unsigned)ctx->input_size);
        return ESP_ERR_NO_MEM;
    }
    memcpy(ctx->input, src, d->data_len);

    // Ask the header what we are dealing with first: the hardware decoder only
    // handles YUV444/422/420/GRAY, and these are twenty-year-old JPEGs.
    jpeg_decode_picture_info_t info = {0};
    esp_err_t                  iret = jpeg_decoder_get_info(ctx->input, d->data_len, &info);
    if (iret != ESP_OK) {
        ESP_LOGE(TAG, "asset %u (%ux%u, %" PRIu32 " B): header unreadable: %s", index, d->width,
                 d->height, d->data_len, esp_err_to_name(iret));
        return iret;
    }
    if (info.width != d->dec_width || info.height != d->dec_height) {
        ESP_LOGW(TAG, "asset %u: header says %" PRIu32 "x%" PRIu32 ", resource expects %ux%u",
                 index, info.width, info.height, d->dec_width, d->dec_height);
    }

    jpeg_decode_cfg_t cfg = {
        .output_format = JPEG_DECODE_OUT_FORMAT_RGB888,
        .rgb_order     = JPEG_DEC_RGB_ELEMENT_ORDER_RGB,
        .conv_std      = JPEG_YUV_RGB_CONV_STD_BT601,
    };
    uint32_t  decoded = 0;
    esp_err_t ret = jpeg_decoder_process(ctx->engine, &cfg, ctx->input, d->data_len, ctx->rgb,
                                         ctx->rgb_size, &decoded);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "asset %u (%ux%u, %s, %" PRIu32 " B): decode failed: %s", index, d->width,
                 d->height, sampling_name(info.sample_method), d->data_len,
                 esp_err_to_name(ret));
        return ret;
    }

    // The converter declares each JPEG at its MCU-rounded size, which is
    // exactly the geometry the decoder emits (process_h x process_v), so the
    // row pitch follows directly.  Verify rather than assume: a mismatch here
    // shears the image into noise, which is hard to read back from pixels.
    const uint32_t stride = (uint32_t)d->dec_width * 3u;
    const uint32_t expect = stride * d->dec_height;
    if (decoded != expect) {
        ESP_LOGE(TAG, "asset %u: decoder wrote %" PRIu32 " bytes, expected %" PRIu32
                 " for %ux%u (%s) -- row pitch would be wrong",
                 index, decoded, expect, d->dec_width, d->dec_height,
                 sampling_name(info.sample_method));
        return ESP_ERR_INVALID_SIZE;
    }
    for (uint32_t y = 0; y < d->height; y++) {
        const uint8_t* srow = ctx->rgb + (size_t)y * stride;
        uint8_t*       drow = out->pixels + (size_t)y * d->width * 4u;
        for (uint32_t x = 0; x < d->width; x++) {
            drow[x * 4 + 0] = srow[x * 3 + 0];
            drow[x * 4 + 1] = srow[x * 3 + 1];
            drow[x * 4 + 2] = srow[x * 3 + 2];
            drow[x * 4 + 3] = 255;
        }
    }
    return ESP_OK;
}

static esp_err_t apply_alpha_plane(decode_ctx_t* ctx, const ayb_asset_desc_t* d, const uint8_t* src,
                                   ayb_asset_t* out) {
    size_t plane = (size_t)d->width * d->height;
    if (plane > ctx->alpha_size) {
        ESP_LOGE(TAG, "alpha plane %u exceeds scratch %u", (unsigned)plane,
                 (unsigned)ctx->alpha_size);
        return ESP_ERR_NO_MEM;
    }
    esp_err_t ret = inflate_exact(src, d->alpha_len, ctx->alpha, plane);
    if (ret != ESP_OK) {
        return ret;
    }
    uint8_t* px = out->pixels;
    for (size_t i = 0; i < plane; i++) {
        px[i * 4 + 3] = (uint8_t)((px[i * 4 + 3] * ctx->alpha[i] + 127) / 255);
    }
    return ESP_OK;
}

esp_err_t ayb_assets_decode(const ayb_resource_t* res, ayb_assets_t* out) {
    memset(out, 0, sizeof(*out));
    uint16_t n = res->header->asset_count;

    // Size the scratch buffers from the largest asset we will meet.
    size_t max_rgb = 0, max_input = 0, max_alpha = 0;
    for (uint16_t i = 0; i < n; i++) {
        const ayb_asset_desc_t* d = &res->assets[i];
        if (d->type == AYB_A_JPEG) {
            size_t need = (size_t)ALIGN16(d->dec_width) * ALIGN16(d->dec_height) * 3u;
            if (need > max_rgb) max_rgb = need;
            if (d->data_len > max_input) max_input = d->data_len;
        }
        if (d->flags & AYB_AF_HAS_ALPHA) {
            size_t plane = (size_t)d->width * d->height;
            if (plane > max_alpha) max_alpha = plane;
        }
    }

    decode_ctx_t ctx = {0};
    ctx.rgb_size = max_rgb;
    ctx.input_size = max_input;
    ctx.alpha_size = max_alpha;
    esp_err_t ret = ESP_OK;

    if (max_rgb) {
        jpeg_decode_memory_alloc_cfg_t mem_cfg = {.buffer_direction = JPEG_DEC_ALLOC_OUTPUT_BUFFER};
        size_t actual = 0;
        ctx.rgb = jpeg_alloc_decoder_mem(max_rgb, &mem_cfg, &actual);
        if (!ctx.rgb) {
            ESP_LOGE(TAG, "no memory for the %u byte JPEG output scratch", (unsigned)max_rgb);
            return ESP_ERR_NO_MEM;
        }
        jpeg_decode_memory_alloc_cfg_t in_cfg = {.buffer_direction = JPEG_DEC_ALLOC_INPUT_BUFFER};
        ctx.input = jpeg_alloc_decoder_mem(max_input, &in_cfg, &actual);
        if (!ctx.input) {
            ESP_LOGE(TAG, "no memory for the %u byte JPEG input scratch", (unsigned)max_input);
            ret = ESP_ERR_NO_MEM;
            goto done;
        }
        jpeg_decode_engine_cfg_t engine_cfg = {.intr_priority = 0, .timeout_ms = 1000};
        ret = jpeg_new_decoder_engine(&engine_cfg, &ctx.engine);
        if (ret != ESP_OK) {
            ESP_LOGE(TAG, "jpeg_new_decoder_engine: %s", esp_err_to_name(ret));
            goto done;
        }
    }
    inflater = heap_caps_malloc(sizeof(tinfl_decompressor), MALLOC_CAP_SPIRAM);
    if (!inflater) {
        ESP_LOGE(TAG, "no memory for the inflate state (%u bytes)",
                 (unsigned)sizeof(tinfl_decompressor));
        ret = ESP_ERR_NO_MEM;
        goto done;
    }
    if (max_alpha) {
        ctx.alpha = heap_caps_malloc(max_alpha, MALLOC_CAP_SPIRAM);
        if (!ctx.alpha) {
            ret = ESP_ERR_NO_MEM;
            goto done;
        }
    }

    out->items = heap_caps_calloc(n, sizeof(ayb_asset_t), MALLOC_CAP_SPIRAM);
    if (!out->items) {
        ret = ESP_ERR_NO_MEM;
        goto done;
    }
    out->count = n;

    int64_t  t0 = esp_timer_get_time();
    uint16_t failed = 0;
    for (uint16_t i = 0; i < n; i++) {
        const ayb_asset_desc_t* d = &res->assets[i];
        ayb_asset_t*            a = &out->items[i];
        size_t                  bytes = (size_t)d->width * d->height * 4u;
        a->width = d->width;
        a->height = d->height;
        a->pixels = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM);
        if (!a->pixels) {
            ESP_LOGE(TAG, "asset %u: no PSRAM for %ux%u (%u bytes)", i, d->width, d->height,
                     (unsigned)bytes);
            ret = ESP_ERR_NO_MEM;
            goto done;
        }
        out->bytes += bytes;

        const uint8_t* payload = res->asset_blob + d->data_off;
        if (d->type == AYB_A_JPEG) {
            ret = decode_jpeg_asset(&ctx, d, payload, a, i);
        } else {
            ret = inflate_exact(payload, d->data_len, a->pixels, bytes);
        }
        if (ret != ESP_OK) {
            // Leave this asset fully transparent and carry on, so a single bad
            // image costs one missing sprite rather than the whole movie -- and
            // so one run reports every asset that needs the software fallback.
            memset(a->pixels, 0, bytes);
            failed++;
            ret = ESP_OK;
            continue;
        }
        if (d->flags & AYB_AF_HAS_ALPHA) {
            ret = apply_alpha_plane(&ctx, d, res->asset_blob + d->alpha_off, a);
            if (ret != ESP_OK) {
                ESP_LOGE(TAG, "asset %u: alpha plane failed", i);
                memset(a->pixels, 0, bytes);
                failed++;
                ret = ESP_OK;
                continue;
            }
        }
    }
    ESP_LOGI(TAG, "decoded %u assets (%u failed) into %u KB of PSRAM in %" PRId64 " ms", n, failed,
             (unsigned)(out->bytes / 1024), (esp_timer_get_time() - t0) / 1000);
    if (failed) {
        ESP_LOGW(TAG, "%u of %u assets did not decode; those sprites will be invisible", failed, n);
    }

done:
    if (ctx.engine) jpeg_del_decoder_engine(ctx.engine);
    if (ctx.rgb) heap_caps_free(ctx.rgb);
    if (ctx.input) heap_caps_free(ctx.input);
    if (ctx.alpha) heap_caps_free(ctx.alpha);
    if (inflater) {
        heap_caps_free(inflater);
        inflater = NULL;
    }
    if (ret != ESP_OK) ayb_assets_free(out);
    return ret;
}

void ayb_assets_free(ayb_assets_t* assets) {
    if (!assets->items) return;
    for (uint16_t i = 0; i < assets->count; i++) {
        if (assets->items[i].pixels) heap_caps_free(assets->items[i].pixels);
    }
    heap_caps_free(assets->items);
    assets->items = NULL;
    assets->count = 0;
    assets->bytes = 0;
}
