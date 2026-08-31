// MP3 playback of the resource's audio stream; also the movie's master clock.
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

esp_err_t ayb_audio_init(uint32_t source_rate);

// Begin decoding `len` bytes of MP3 from `data` (may point into mapped flash).
esp_err_t ayb_audio_start(const uint8_t* data, size_t len);

void ayb_audio_stop(void);
void ayb_audio_pause(bool paused);
bool ayb_audio_finished(void);

// Samples decoded so far, counted in SOURCE samples at `source_rate`.
// Independent of the I2S output rate, so resampling cannot skew the clock.
uint64_t ayb_audio_samples(void);
