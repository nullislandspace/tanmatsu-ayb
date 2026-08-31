// AYB -- plays the preprocessed animation resource on Tanmatsu.
//
// The movie is decoded from ayb.bin (built by tools/ayb_convert.py) into
// RGBA8888 assets in PSRAM at startup, then replayed by compositing a handful
// of affine-transformed sprites per frame.  Audio is the master clock: the
// frame stepper chases the decoder's source-sample counter, so A/V sync is
// drift-free by construction.

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "ayb_assets.h"
#include "ayb_audio.h"
#include "ayb_compositor.h"
#include "ayb_fs.h"
#include "ayb_resource.h"
#include "ayb_timeline.h"
#include "bsp/device.h"
#include "bsp/display.h"
#include "bsp/input.h"
#include "bsp/led.h"
#include "bsp/power.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#include "pax_gfx.h"
#include "pax_text.h"
#include "shapes/pax_misc.h"

static const char TAG[] = "ayb";

static size_t                     disp_h = 0, disp_v = 0;
static bsp_display_color_format_t disp_fmt = 0;
static bsp_display_endianness_t   disp_endian = 0;
static pax_buf_t                  fb = {0};
static QueueHandle_t              input_queue = NULL;

static ayb_resource_t res;
static ayb_assets_t   assets;
static ayb_timeline_t timeline;
static ayb_target_t   target;

static void blit_all(void) {
    esp_err_t r = bsp_display_blit(0, 0, disp_h, disp_v, pax_buf_get_pixels(&fb));
    if (r != ESP_OK) {
        ESP_LOGE(TAG, "bsp_display_blit: %s", esp_err_to_name(r));
    }
}

static void message(const char* text) {
    pax_background(&fb, 0xFF000000);
    pax_draw_text(&fb, 0xFFFFFFFF, pax_font_sky_mono, 16, 8, 8, text);
    blit_all();
}

// Report a fatal problem and hand control back to the launcher.  Waiting for a
// key would strand the user if input is unavailable, so this also gives up on
// its own after a while.
static void fail(const char* what) {
    ESP_LOGE(TAG, "%s", what);
    char line[128];
    snprintf(line, sizeof(line), "%s\n\nPress any key to exit", what);
    message(line);

    int64_t deadline = esp_timer_get_time() + 30 * 1000000LL;
    while (esp_timer_get_time() < deadline) {
        bsp_input_event_t ev;
        if (input_queue && xQueueReceive(input_queue, &ev, pdMS_TO_TICKS(100)) == pdTRUE) {
            if (ev.type == INPUT_EVENT_TYPE_NAVIGATION && ev.args_navigation.state) break;
            if (ev.type == INPUT_EVENT_TYPE_KEYBOARD) break;
        }
    }
    ayb_assets_free(&assets);
    ayb_resource_close(&res);
    bsp_device_restart_to_launcher();
}

// Find where PAX puts a given logical pixel in the raw framebuffer.  Probing
// beats hard-coding a rotation: the mapping then stays correct on any panel
// orientation the BSP reports, and a wrong guess here would silently rotate or
// mirror the whole movie.
static bool probe_pixel(int lx, int ly, int* rx, int* ry) {
    int       raw_w = pax_buf_get_width_raw(&fb);
    int       raw_h = pax_buf_get_height_raw(&fb);
    uint16_t* px = (uint16_t*)pax_buf_get_pixels_rw(&fb);
    memset(px, 0, (size_t)raw_w * raw_h * sizeof(uint16_t));
    pax_set_pixel(&fb, 0xFFFFFFFF, lx, ly);
    for (int y = 0; y < raw_h; y++) {
        for (int x = 0; x < raw_w; x++) {
            if (px[(size_t)y * raw_w + x] != 0) {
                *rx = x;
                *ry = y;
                return true;
            }
        }
    }
    return false;
}

static bool derive_display_transform(int movie_w, int movie_h) {
    int ox, oy, xx, xy, yx, yy;
    if (!probe_pixel(0, 0, &ox, &oy) || !probe_pixel(1, 0, &xx, &xy) ||
        !probe_pixel(0, 1, &yx, &yy)) {
        ESP_LOGE(TAG, "could not probe the framebuffer layout");
        return false;
    }
    int dxx = xx - ox, dxy = xy - oy;   // logical +x in raw coords
    int dyx = yx - ox, dyy = yy - oy;   // logical +y in raw coords

    int logical_w = pax_buf_get_width(&fb);
    int logical_h = pax_buf_get_height(&fb);
    int off_x = (logical_w - movie_w) / 2;
    int off_y = (logical_h - movie_h) / 2;
    if (off_x < 0) off_x = 0;
    if (off_y < 0) off_y = 0;

    // movie -> logical is a translation; logical -> raw is the probed basis.
    target.to_fb[0] = dxx << 16;
    target.to_fb[1] = dxy << 16;
    target.to_fb[2] = dyx << 16;
    target.to_fb[3] = dyy << 16;
    target.to_fb[4] = (ox + dxx * off_x + dyx * off_y) << 16;
    target.to_fb[5] = (oy + dxy * off_x + dyy * off_y) << 16;

    // Clip rect: the movie rectangle mapped into raw coordinates.
    int cx[4] = {0, movie_w, 0, movie_w};
    int cy[4] = {0, 0, movie_h, movie_h};
    int x0 = 1 << 30, y0 = 1 << 30, x1 = -(1 << 30), y1 = -(1 << 30);
    for (int i = 0; i < 4; i++) {
        int rx = (target.to_fb[4] >> 16) + dxx * cx[i] + dyx * cy[i];
        int ry = (target.to_fb[5] >> 16) + dxy * cx[i] + dyy * cy[i];
        if (rx < x0) x0 = rx;
        if (rx > x1) x1 = rx;
        if (ry < y0) y0 = ry;
        if (ry > y1) y1 = ry;
    }
    int raw_w = pax_buf_get_width_raw(&fb);
    int raw_h = pax_buf_get_height_raw(&fb);
    target.pixels = (uint16_t*)pax_buf_get_pixels_rw(&fb);
    target.stride = raw_w;
    target.clip_x0 = x0 < 0 ? 0 : x0;
    target.clip_y0 = y0 < 0 ? 0 : y0;
    target.clip_x1 = x1 > raw_w ? raw_w : x1;
    target.clip_y1 = y1 > raw_h ? raw_h : y1;
    target.swap_bytes = (disp_endian == BSP_DISPLAY_ENDIAN_BIG);

    ESP_LOGI(TAG,
             "display: logical %dx%d, raw %dx%d, basis x=(%d,%d) y=(%d,%d), "
             "movie %dx%d at logical (%d,%d), clip [%d,%d]-[%d,%d]",
             logical_w, logical_h, raw_w, raw_h, dxx, dxy, dyx, dyy, movie_w, movie_h, off_x, off_y,
             target.clip_x0, target.clip_y0, target.clip_x1, target.clip_y1);
    return true;
}

static bool init_display(void) {
    esp_err_t r = bsp_display_get_parameters(&disp_h, &disp_v, &disp_fmt, &disp_endian);
    if (r != ESP_OK) {
        ESP_LOGE(TAG, "bsp_display_get_parameters: %s", esp_err_to_name(r));
        return false;
    }
    if (disp_fmt != BSP_DISPLAY_COLOR_FORMAT_16_565RGB) {
        ESP_LOGE(TAG, "expected an RGB565 framebuffer, BSP gave format %d", disp_fmt);
        return false;
    }
    pax_buf_init(&fb, NULL, disp_h, disp_v, PAX_BUF_16_565RGB);
    pax_buf_reversed(&fb, disp_endian == BSP_DISPLAY_ENDIAN_BIG);

    bsp_display_rotation_t rot = bsp_display_get_default_rotation();
    pax_orientation_t      o = PAX_O_UPRIGHT;
    switch (rot) {
        case BSP_DISPLAY_ROTATION_90: o = PAX_O_ROT_CCW; break;
        case BSP_DISPLAY_ROTATION_180: o = PAX_O_ROT_HALF; break;
        case BSP_DISPLAY_ROTATION_270: o = PAX_O_ROT_CW; break;
        default: o = PAX_O_UPRIGHT; break;
    }
    pax_buf_set_orientation(&fb, o);
    return true;
}

// Advance the timeline until it catches up with the audio clock, compositing
// only the frame we actually land on.  Ops are pure state changes, so skipping
// ahead through a backlog costs almost nothing.
static uint32_t catch_up(uint64_t played) {
    uint32_t skipped = 0;
    while (timeline.frame < res.header->frame_count &&
           res.samples[timeline.frame] <= played) {
        if (!ayb_timeline_step(&timeline)) break;
        skipped++;
    }
    return skipped;
}

void app_main(void) {
    gpio_install_isr_service(0);

    esp_err_t r = nvs_flash_init();
    if (r == ESP_ERR_NVS_NO_FREE_PAGES || r == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        r = nvs_flash_init();
    }
    ESP_ERROR_CHECK(r);

    const bsp_configuration_t cfg = {
        .display = {.requested_color_format = BSP_DISPLAY_COLOR_FORMAT_16_565RGB, .num_fbs = 1},
    };
    ESP_ERROR_CHECK(bsp_device_initialize(&cfg));

    // No networking in this app; keep the radio off.
    bsp_power_set_radio_state(BSP_POWER_RADIO_STATE_OFF);
    bsp_led_set_mode(false);

    ESP_ERROR_CHECK(bsp_input_get_queue(&input_queue));
    if (!init_display()) {
        // Nothing can be drawn, so there is no message to show.
        bsp_device_restart_to_launcher();
        return;
    }

    // ayb.bin lives next to the executable on whichever medium the app was
    // installed to, so both filesystems are mounted before looking for it.
    // Neither mount is fatal on its own -- the resource may be on the other.
    message("Mounting storage...");
    esp_err_t sd_res = ayb_fs_mount_sd();
    esp_err_t int_res = ayb_fs_mount_int();
    if (sd_res != ESP_OK && int_res != ESP_OK) {
        fail("No filesystem: SD card and internal flash both failed to mount");
        return;
    }

    message("Loading movie...");
    if (ayb_resource_open(&res) != ESP_OK) {
        fail("ayb.bin not found in /sd/apps/at.cavac.ayb or /int/apps/at.cavac.ayb");
        return;
    }
    if (!derive_display_transform(res.header->out_w, res.header->out_h)) {
        fail("Could not determine the framebuffer layout");
        return;
    }
    message("Decoding images...");
    if (ayb_assets_decode(&res, &assets) != ESP_OK) {
        fail("Image decode failed (out of PSRAM?)");
        return;
    }
    if (ayb_audio_init(res.header->sample_rate) != ESP_OK) {
        fail("Audio initialisation failed");
        return;
    }

    ayb_timeline_reset(&timeline, &res);
    pax_background(&fb, 0xFF000000);
    blit_all();

    if (ayb_audio_start(res.audio, res.audio_len) != ESP_OK) {
        fail("Could not start audio playback");
        return;
    }

    bool     paused = false;
    bool     running = true;
    uint32_t rendered = 0, late = 0;
    int64_t  t0 = esp_timer_get_time();

    while (running) {
        bsp_input_event_t ev;
        while (xQueueReceive(input_queue, &ev, 0) == pdTRUE) {
            if (ev.type == INPUT_EVENT_TYPE_NAVIGATION && ev.args_navigation.state) {
                switch (ev.args_navigation.key) {
                    case BSP_INPUT_NAVIGATION_KEY_F1:
                        running = false;
                        break;
                    case BSP_INPUT_NAVIGATION_KEY_RETURN:
                        paused = !paused;
                        ayb_audio_pause(paused);
                        break;
                    case BSP_INPUT_NAVIGATION_KEY_ESC:
                        ayb_audio_stop();
                        ayb_timeline_reset(&timeline, &res);
                        ayb_audio_start(res.audio, res.audio_len);
                        break;
                    default:
                        break;
                }
            }
        }
        if (!running) break;
        if (paused) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }

        uint64_t played = ayb_audio_samples();
        uint32_t advanced = catch_up(played);
        if (advanced > 1) late += advanced - 1;

        if (advanced > 0) {
            ayb_timeline_render(&timeline, &target, &assets);
            blit_all();
            rendered++;
        } else {
            vTaskDelay(1);
        }

        if (timeline.frame >= res.header->frame_count && ayb_audio_finished()) {
            break;
        }
    }

    int64_t secs = (esp_timer_get_time() - t0) / 1000000;
    ESP_LOGI(TAG, "playback ended: %" PRIu32 " frames rendered, %" PRIu32 " skipped, %" PRId64 " s",
             rendered, late, secs);

    ayb_audio_stop();
    ayb_assets_free(&assets);
    ayb_resource_close(&res);
    bsp_device_restart_to_launcher();
}
