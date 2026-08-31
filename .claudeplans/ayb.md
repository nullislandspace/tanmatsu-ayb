# AYB Player — Implementation Plan

Dedicated Tanmatsu app that plays the "All Your Base" Flash animation (`/tmp/AYB_1.swf`)
from a preprocessed resource file. **Not** a generic SWF player: a one-shot PC-side
converter turns the SWF into a custom binary format, and the firmware is a small
bitmap sprite compositor with MP3-clocked timing.

## 1. Source material facts (measured, see analysis scripts)

Analysis scripts from the research phase (SWF header/tag parser + deep structural
analyzer) live in the Claude scratchpad; copy them into `tools/` as the starting
point for the converter.

- `AYB_1.swf`: Flash 4, uncompressed, 1 646 578 bytes. Stage 400×400 px (8000×8000
  twips), 20.00 fps, 5044 frames = 4:12.
- **Bitmaps:** 76 total — 72 JPEGs (`DefineBits`+`JPEGTables` ×6, `DefineBitsJPEG2` ×66,
  866 KB) and 4 `DefineBitsLossless2` fmt3 (8-bit palettized + alpha, zlib). Largest
  400×265, most ~250×200. Total 3.05 Mpx → 12 MB as ARGB8888.
- **Shapes:** 86, containing ONLY `bitmap-clipped` fills (×156) and `solid` fills (×8).
  Zero gradients, zero line styles. Shapes are effectively "this bitmap, clipped to
  this outline".
- **Placements (`PlaceObject2` ×728 on main timeline + sprite-internal):** 609
  translate-only/no-matrix, 163 scaled (0.032×–5.23×), only 4 rotate/skew. 331 color
  transforms (fades; all multiply-only except 1 with an add term). 2 `clipdepth`
  (mask) placements. 16 uses of the `ratio` field (sprite-restart trick).
- **Max 6 objects on screen simultaneously.**
- **Sprites:** 6 nested timelines (frame counts: 20, 10, 2, 1, 128, 14). No scripting
  inside → fully deterministic, can be flattened at conversion time.
- **ActionScript:** 2 bytes total (a `stop()`). Ignore.
- **UI cruft:** 4 `DefineText`, 4 `DefineEditText` (preloader %), 1 `DefineButton2`
  (play button), 3 `DefineFont(Info)` + 1 `DefineFont2`. The converter drops the
  preloader/button and auto-plays; any text that appears *inside the animation
  proper* gets pre-rendered to a bitmap on the PC.
- **Audio:** one continuous MP3 stream, 11 025 Hz stereo, `SoundStreamHead` +
  `SoundStreamBlock` ×5044 (one per frame, ~649 KB total). Every frame has a block →
  per-frame sample counts give a drift-free A/V clock.

## 2. Architecture

```
PC (build time)                        Tanmatsu (run time)
──────────────────                     ─────────────────────
tools/ayb_convert.py                   main/
  parse SWF ─┐                           resource.c   load + inflate resource → PSRAM
  simulate   ├─→ ayb.bin ──(embed)──→    assets.c     decode JPEGs (HW) + lossless once
  flatten    │   (~1.6 MB)               compositor.c affine blit + tint + clip
  diff/emit ─┘                           timeline.c   frame stepper (audio-clocked)
tools/ayb_preview.py                     audio.c      MP3 → I2S (port of videoplayer's
  reference renderer → PNGs                            audio_player.c)
                                         main.c       init, task wiring, keys
```

### Key design decision: "simulate, then diff"

The converter does NOT translate SWF tags to output ops one-to-one. It **simulates
the Flash display list frame by frame on the PC** (including sprite timelines, nested
matrix/cxform concatenation, the ratio-restart trick, masks), producing for each of
the 5044 frames the absolute state: a list of `(depth, asset, matrix, tint, clip)`.
It then delta-encodes consecutive frames into place/move/remove ops. This sidesteps
every SWF display-list semantic corner case at runtime — the device only ever replays
absolute, pre-resolved state changes.

The output-scale transform (400×400 stage → display) is baked into every emitted
matrix: scale 1.2× → 480×480 centered on the 800×480 panel (160 px pillarbox each
side). Nothing on the device knows about twips or stage coordinates.

## 3. Resource file format (`ayb.bin`)

Little-endian throughout. All offsets from file start, sections 16-byte aligned.

```
HEADER
  magic          u32   'AYB1'
  version        u16   format version (1)
  flags          u16
  frame_count    u32   5044
  samples_per_s  u32   11025
  audio_channels u8    2
  reserved       u8[3]
  asset_count    u16
  out_w, out_h   u16   composited area (480×480)
  section table: {offset u32, length u32} × {ASSETS, TIMELINE, SAMPLES, AUDIO}

ASSETS — asset_count × descriptor:
  id             u16
  type           u8    0=JPEG (decode on device), 1=raw ARGB8888 (pre-decoded on PC:
                       lossless bitmaps, pre-rendered text, solid-fill shapes)
  flags          u8    bit0: has separate alpha plane (RLE8, applied post-JPEG-decode)
  width, height  u16   pixel dimensions
  data_off/len   u32   payload (JPEG bytes verbatim from SWF, or raw pixels, zlib'd)
  alpha_off/len  u32   optional RLE/zlib alpha plane, 0 if none

TIMELINE — per frame: op_count u8, then ops. Op:
  opcode:flags   u8    low 2 bits: 0=PLACE 1=MOVE 2=REMOVE; high bits: has_matrix,
                       has_tint, has_clip (PlaceObject2-style presence flags)
  depth          u8    (≤6 live objects; SWF depths remapped to 0..15 by converter)
  asset          u16   (PLACE only)
  matrix         i32×6 16.16 fixed [a b c d tx ty]  (if has_matrix; else identity+0,0
                       for PLACE / unchanged for MOVE)
  tint           u8×4  RGBA multipliers, 255=neutral (if has_tint)
  clip           u16×4 x,y,w,h clip rect in output coords (if has_clip)

SAMPLES — u32 × frame_count: cumulative audio samples at which frame N ends
  (extracted from SoundStreamBlock headers; the device's A/V clock)

AUDIO — the concatenated raw MP3 stream, byte-exact from the SWF
```

Estimated size: ~866 KB JPEG + ~650 KB MP3 + ~50 KB timeline+samples + small raw
assets ≈ **1.6 MB**. Delivery: embed in the app binary via
`target_add_binary_data(... ayb.bin BINARY)` — no SD card dependency. (Fallback
option behind a Kconfig flag: load from SD/FAT path, useful during development to
iterate on the resource without reflashing the app.)

## 4. Phase 1 — PC converter (`tools/ayb_convert.py`)

Python 3 + Pillow + stdlib zlib. Steps:

1. **Parser** (~⅓ exists in the analysis scripts): full tag reader; shape reader
   (fill styles, edge records with quadratic Béziers), matrix/cxform reader,
   PlaceObject2/RemoveObject2, DefineSprite recursion, sound stream blocks
   (MP3 block header: sample_count u16 + seek_samples s16, then MP3 frames).
2. **Asset resolution:** for each shape, classify:
   - bitmap fill whose outline is (near-)rectangular covering the bitmap → emit the
     bitmap directly, record the shape→bitmap transform (bitmap fill matrices map
     twips→bitmap px; fold into placement matrices).
   - bitmap fill with non-rect outline → rasterize the outline on the PC (Pillow
     polygon fill after Bézier flattening) into an alpha plane attached to the bitmap.
   - solid fill → pre-render the whole shape to a small ARGB asset.
   - `DefineText`/fonts → pre-render each text character to an ARGB asset using the
     embedded glyph shapes (glyphs are just shapes). Drop preloader-only text.
   - `DefineBitsLossless2` fmt3 → decode palette+alpha on PC → ARGB asset.
   - JPEGs: copy payload verbatim (`DefineBits` needs the shared `JPEGTables`
     prepended, and stripping of the erroneous leading `FF D9 FF D8` some old SWFs
     have); record dimensions.
3. **Display-list simulator:** frame-accurate main timeline + sprite instances
   (per-instance frame counter, looping, restart on re-place/ratio change), matrix
   concatenation, cxform concatenation (multiply terms only; log if the single
   add-term cxform is visually relevant and approximate it with a pre-tinted asset
   variant if so), clipdepth → resolve mask shape to a rect (assert it is one;
   pre-render the masked composite on the PC if not — expected not to trigger).
4. **Delta encoder:** diff frame states → op stream. Sanity budget: ops/frame ≤ 32.
5. **Audio muxer:** concatenate MP3 blocks, build cumulative sample table
   (11 025 Hz / 20 fps = 551.25 samples/frame nominal; use the real per-block counts).
6. **Reference renderer** (`tools/ayb_preview.py`): replay `ayb.bin` on the PC with
   Pillow, write PNG every N frames (and optionally an mp4 via ffmpeg for eyeballing
   against Ruffle playing the original). This validates the ENTIRE pipeline before
   any firmware work — the device replays the same format.

Deliverable gate: preview frames visually match Ruffle desktop at the same frame
numbers (spot-check ~20 frames across the movie: intro fades, the zoom shots, the
sprite loop around the "ALL YOUR BASE" montage, ending).

## 5. Phase 2 — Firmware (`tanmatsu-ayb`, based on the template in place)

The project is a fresh template copy; template `main.c` already handles BSP init,
display/PAX setup, input queue, and return-to-launcher (F1). Strip the WiFi block
(not needed → also skip `wifi_remote`, keep radio off for power).

### Modules

- **`resource.c`** — mmap the embedded blob (it's in flash cache-addressable space),
  or copy sections to PSRAM where mutation/alignment is needed. Parse header, build
  asset table.
- **`assets.c`** — startup decode pass: for each JPEG asset, hardware-decode via
  `driver/jpeg_decode.h` into an ARGB8888 (or RGB888+A8) PSRAM buffer. **Reuse the
  pattern from `tanmatsu-videoplayer/main/mjpeg_decoder.c`** (decoder handle,
  16-px-aligned output buffers, SRAM-first alloc, `jpeg_decode_memory_alloc_cfg_t`).
  Decode into an aligned scratch buffer, then crop-copy into the tightly-sized asset
  buffer while merging the optional RLE alpha plane and converting to the chosen
  pixel format. Odd-size images (19×17, 94×61, …) that the HW decoder rejects fall
  back to software decode (esp_new_jpeg / tjpgd) — converter marks per-asset which
  path to use after empirical testing. Budget: ~12 MB PSRAM for decoded assets,
  <1 s startup.
- **`compositor.c`** — the only genuinely new code:
  - `blit_affine(fb, asset, const i32 m[6], tint rgba, clip rect)` — inverse-mapped
    texture blit: for each output pixel in the transformed bounds ∩ clip, sample
    source (nearest neighbor first; bilinear later if zooms look bad), apply alpha
    blend + RGB multiply.
  - Fast path when the matrix is a pure integer translation (the majority of
    placements): row `memcpy`/alpha-copy.
  - Renders into the PAX framebuffer the template already sets up (request
    `BSP_DISPLAY_COLOR_FORMAT_16_565RGB` instead of 24-bit for bandwidth; the
    template's format-negotiation switch already supports it). Composite full
    480×480 area each frame (≤6 objects, background color behind), then
    `bsp_display_blit` the dirty square only.
  - Perf budget: worst case ~6 × 300×250 px scaled blits @ 20 fps ≈ 9 Mpx/s with
    per-pixel work — fine on one 360 MHz core scalar; `simd_utils` /
    esp32-p4-simd-optimizer PIE pass available as reserve if bilinear or big zoom
    frames push it.
- **`audio.c`** — **port `tanmatsu-videoplayer/main/audio_player.c`** (core-1 task,
  `esp_mp3_dec`, `bsp/audio.h` + `i2s_std`, chunk queue, `samples_written` counter).
  Changes: feed from the in-RAM MP3 stream instead of AVI chunks; configure/verify
  11 025 Hz (MPEG-2.5 layer 3). Risks & fallbacks: if `esp_mp3_dec` or the
  ES8156/I2S clock tree dislikes 11 025 Hz, upsample 4× to 44 100 in the audio task
  (sample-repeat or linear — 11 kHz source, nobody will hear it). Copy the
  `esp_audio_codec >=2.3.0,<2.6.0` dependency **including the version cap** (≥2.6
  hard-fails the build on Tanmatsu's P4 rev 1.3 — documented in videoplayer's
  `idf_component.yml`).
- **`timeline.c`** — the frame stepper, driven by the audio clock:
  `while (playing) { advance to frame N where cum_samples[N] <= samples_played;
  apply ops N_prev+1..N; composite; blit; }` on core 0. Audio is the master clock →
  zero drift by construction; video late-frames just skip ahead (apply ops without
  compositing intermediate frames — ops are cheap state changes, so catch-up is free).
- **`main.c`** — init order: NVS → BSP → framebuffer → resource → assets → audio
  task → playback loop. Keys: F1 = back to launcher (template behavior), Enter/touch
  = pause/resume, ESC = restart. LEDs off (or a subtle vu/fade gimmick later).

### Memory budget (32 MB PSRAM)

| | |
|---|---|
| Decoded assets (ARGB8888) | ~12 MB |
| Resource blob copy (if not flash-mapped) | ≤1.6 MB |
| Framebuffer (800×480×2) + compose square | ~1.3 MB |
| Audio chunks + decoder | <0.5 MB |
| **Total** | **~15 MB** — comfortable |

If tightness ever appears: RGB565+A8 assets → ~7.5 MB.

## 6. Phase 3 — verification & polish

1. **PC gate first** (Phase 1 deliverable) — no firmware debugging of converter bugs.
2. On-device frame-accuracy spot check: key combo dumps current frame number +
   renders a specific frame paused; compare against `ayb_preview.py` PNG.
3. A/V sync check at 0:00, 2:00, 4:00 (the movie has hard audio/visual cues —
   "main screen turn on", the beat-synced montage).
4. Full-run soak: complete 4:12 playback, loop ×10, watch heap high-water and
   underruns in logs.
5. Polish: bilinear sampling on scaled blits if zooms shimmer; fade quality
   (tint math in 8.8 fixed); optional PIE optimization of the blit inner loops;
   loop-at-end vs return-to-launcher behavior.

## 7. Risks / open questions

| Risk | Likelihood | Mitigation |
|---|---|---|
| HW JPEG rejects odd dimensions / old JFIF quirks | medium | per-asset SW-decode fallback flag set by converter after a device test run; worst case: pre-decode those to raw in `ayb.bin` (they're small) |
| 11 025 Hz unsupported by codec/I2S path | low-med | 4× upsample to 44 100 in audio task |
| Mask shapes not rectangular | low | converter asserts; pre-render masked composite on PC if hit |
| The one additive cxform matters visually | low | converter warns; emit pre-tinted asset variant |
| Non-rect bitmap shapes mis-classified as rects | medium | converter compares outline bbox vs bitmap bounds with tolerance; when in doubt, generate the alpha plane (costs almost nothing) |
| esp_audio_codec ≥2.6 chip-rev gate | certain | pin `>=2.3.0,<2.6.0` (known issue, documented above) |
| Ops-per-frame spikes during catch-up | low | ops are state-only; compositing skipped for late frames |

## 8. Milestones

1. **M1 — Converter core:** parse + simulate + `ayb_preview.py` PNGs match Ruffle. (The hard 40%.)
2. **M2 — `ayb.bin` emitter** + preview replays from the binary (not the SWF).
3. **M3 — Firmware skeleton:** resource embedded, assets decoded, frame 0 composited on screen.
4. **M4 — Silent playback** at 20 fps wall-clock (timer-driven), visually correct.
5. **M5 — Audio + audio-clocked sync.** The movie plays end-to-end.
6. **M6 — Polish** (pause/restart keys, bilinear, perf, soak test, launcher metadata/icon).

Estimated effort: converter ~800–1000 lines Python, firmware ~1200–1800 lines C
(of which ~⅓ ported from tanmatsu-videoplayer). M1 is the risk concentrator —
everything after it is mechanical.

## 9. Explicit non-goals

- No generic SWF support (no on-device tag parsing, no vector rasterizer, no
  gradients, no ActionScript). `0_wing_rhapsody.swf` is out of scope — it needs a
  real shape rasterizer and would be a separate project (see research notes).
- No streaming from network/SD during playback; everything is resident after startup.
- No interactivity beyond pause/restart/exit.
