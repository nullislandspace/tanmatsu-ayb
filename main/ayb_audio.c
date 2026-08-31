#include "ayb_audio.h"

#include <inttypes.h>
#include <string.h>

#include "bsp/audio.h"
#include "bsp/input.h"
#include "driver/i2s_std.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_mp3_dec.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char TAG[] = "ayb_audio";

#define AUDIO_TASK_STACK 16384
#define AUDIO_TASK_PRIO  6
#define AUDIO_TASK_CORE  1
#define DECODE_BUF_SIZE  8192
#define PCM_MAX_SAMPLES  4608          // 1152 source samples upsampled 4x
#define VOLUME_SHIFT     1             // halve, matching the video player

extern esp_err_t bsp_audio_initialize(uint32_t rate);

static i2s_chan_handle_t i2s_tx = NULL;
static TaskHandle_t      task = NULL;
static const uint8_t*    stream = NULL;
static size_t            stream_len = 0;
static uint32_t          src_rate = 11025;
static uint32_t          out_rate = 11025;
static uint32_t          upsample = 1;  // integer output/source rate ratio

static volatile uint64_t samples_done = 0;
static volatile bool     stop_requested = false;
static volatile bool     paused = false;
static volatile bool     finished = false;

static DRAM_ATTR int16_t pcm[PCM_MAX_SAMPLES * 2] __attribute__((aligned(16)));

uint64_t ayb_audio_samples(void) {
    return samples_done;
}

bool ayb_audio_finished(void) {
    return finished;
}

void ayb_audio_pause(bool p) {
    paused = p;
}

// i2s_channel_reconfig_std_clock() rejects the call outright unless the
// channel is disabled first, so a rate change has to be bracketed -- otherwise
// every rate "fails" on state and looks like an unsupported clock.
static esp_err_t set_rate(uint32_t rate) {
    i2s_channel_disable(i2s_tx);
    esp_err_t rate_err = bsp_audio_set_rate(rate);
    esp_err_t en_err = i2s_channel_enable(i2s_tx);
    if (rate_err != ESP_OK) {
        ESP_LOGW(TAG, "bsp_audio_set_rate(%" PRIu32 "): %s", rate, esp_err_to_name(rate_err));
        return rate_err;
    }
    if (en_err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_enable after setting %" PRIu32 " Hz: %s", rate,
                 esp_err_to_name(en_err));
        return en_err;
    }
    return ESP_OK;
}

esp_err_t ayb_audio_init(uint32_t source_rate) {
    src_rate = source_rate;

    esp_err_t ret = bsp_audio_get_i2s_handle(&i2s_tx);
    if (ret != ESP_OK || !i2s_tx) {
        ret = bsp_audio_initialize(source_rate);
        if (ret != ESP_OK) {
            ESP_LOGE(TAG, "bsp_audio_initialize: %s", esp_err_to_name(ret));
            return ret;
        }
        ret = bsp_audio_get_i2s_handle(&i2s_tx);
        if (ret != ESP_OK || !i2s_tx) {
            ESP_LOGE(TAG, "no I2S handle: %s", esp_err_to_name(ret));
            return ret;
        }
    }

    // Prefer playing at the source rate.  If the codec/I2S clock tree refuses
    // 11025 Hz, fall back to an integer multiple and repeat samples -- the
    // source is 11 kHz, so nothing audible is lost.
    out_rate = src_rate;
    upsample = 1;
    if (set_rate(src_rate) != ESP_OK) {
        uint32_t candidates[] = {src_rate * 2, src_rate * 4};
        bool     ok = false;
        for (int i = 0; i < 2; i++) {
            if (set_rate(candidates[i]) == ESP_OK) {
                out_rate = candidates[i];
                upsample = candidates[i] / src_rate;
                ok = true;
                break;
            }
        }
        if (!ok) {
            ESP_LOGE(TAG, "no usable I2S rate for %" PRIu32 " Hz", src_rate);
            return ESP_FAIL;
        }
        ESP_LOGW(TAG, "%" PRIu32 " Hz rejected; playing at %" PRIu32 " Hz (%" PRIu32 "x)", src_rate,
                 out_rate, upsample);
    }

    bool hp = false;
    if (bsp_input_read_action(BSP_INPUT_ACTION_TYPE_AUDIO_JACK, &hp) != ESP_OK) hp = false;
    bsp_audio_set_amplifier(!hp);
    bsp_audio_set_volume(100.0f);
    ESP_LOGI(TAG, "audio ready: source %" PRIu32 " Hz, output %" PRIu32 " Hz", src_rate, out_rate);
    return ESP_OK;
}

static void audio_task(void* arg) {
    (void)arg;
    void*           dec = NULL;
    esp_audio_err_t aret = esp_mp3_dec_open(NULL, 0, &dec);
    if (aret != ESP_AUDIO_ERR_OK || !dec) {
        ESP_LOGE(TAG, "esp_mp3_dec_open failed: %d", aret);
        finished = true;
        task = NULL;
        vTaskDelete(NULL);
        return;
    }
    uint8_t* out = heap_caps_malloc(DECODE_BUF_SIZE, MALLOC_CAP_DEFAULT);
    if (!out) {
        ESP_LOGE(TAG, "no memory for the decode buffer");
        esp_mp3_dec_close(dec);
        finished = true;
        task = NULL;
        vTaskDelete(NULL);
        return;
    }

    // The whole stream is contiguous in mapped flash, so the decoder can walk
    // it directly -- no chunk accumulator or resync scanning needed.
    size_t   pos = 0;
    uint32_t channels = 2;
    uint32_t decoded_frames = 0, errors = 0;

    while (!stop_requested && pos < stream_len) {
        if (paused) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        esp_audio_dec_in_raw_t raw = {
            .buffer = (uint8_t*)(stream + pos),
            .len = stream_len - pos,
            .consumed = 0,
            .frame_recover = ESP_AUDIO_DEC_RECOVERY_NONE,
        };
        esp_audio_dec_out_frame_t frame = {
            .buffer = out, .len = DECODE_BUF_SIZE, .needed_size = 0, .decoded_size = 0};
        esp_audio_dec_info_t info = {0};

        aret = esp_mp3_dec_decode(dec, &raw, &frame, &info);

        if (aret == ESP_AUDIO_ERR_OK && frame.decoded_size > 0) {
            decoded_frames++;
            if (info.channel >= 1) channels = (info.channel == 1) ? 1 : 2;

            size_t   in_samples = frame.decoded_size / (sizeof(int16_t) * channels);
            int16_t* src = (int16_t*)out;
            size_t   n = in_samples;
            if (n * upsample > PCM_MAX_SAMPLES) n = PCM_MAX_SAMPLES / upsample;

            int16_t* dst = pcm;
            for (size_t i = 0; i < n; i++) {
                int16_t l = (channels == 1) ? (int16_t)(src[i] >> VOLUME_SHIFT)
                                            : (int16_t)(src[i * 2] >> VOLUME_SHIFT);
                int16_t r = (channels == 1) ? l : (int16_t)(src[i * 2 + 1] >> VOLUME_SHIFT);
                for (uint32_t k = 0; k < upsample; k++) {
                    *dst++ = l;
                    *dst++ = r;
                }
            }
            size_t bytes = (size_t)(dst - pcm) * sizeof(int16_t);
            size_t written = 0;
            i2s_channel_write(i2s_tx, pcm, bytes, &written, portMAX_DELAY);

            // Count SOURCE samples so the video clock is rate-independent.
            samples_done += n;
            pos += raw.consumed;
        } else if (raw.consumed > 0) {
            pos += raw.consumed;
        } else {
            // Cannot advance: scan for the next MP3 sync word.
            errors++;
            size_t scan = pos + 1;
            while (scan + 1 < stream_len &&
                   !(stream[scan] == 0xFF && (stream[scan + 1] & 0xE0) == 0xE0)) {
                scan++;
            }
            if (scan + 1 >= stream_len) break;
            pos = scan;
        }
    }

    ESP_LOGI(TAG, "audio done: %" PRIu32 " frames, %" PRIu32 " resyncs, %" PRIu64 " source samples",
             decoded_frames, errors, samples_done);
    heap_caps_free(out);
    esp_mp3_dec_close(dec);
    finished = true;
    task = NULL;
    vTaskDelete(NULL);
}

esp_err_t ayb_audio_start(const uint8_t* data, size_t len) {
    stream = data;
    stream_len = len;
    samples_done = 0;
    stop_requested = false;
    paused = false;
    finished = false;
    if (xTaskCreatePinnedToCore(audio_task, "ayb_audio", AUDIO_TASK_STACK, NULL, AUDIO_TASK_PRIO,
                                &task, AUDIO_TASK_CORE) != pdPASS) {
        ESP_LOGE(TAG, "failed to create the audio task");
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

void ayb_audio_stop(void) {
    stop_requested = true;
    for (int i = 0; i < 100 && task != NULL; i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    bsp_audio_set_amplifier(false);
}
