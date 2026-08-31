// ayb.bin container layout.  Mirrors tools/aybformat.py -- change both together.
#pragma once

#include <stdint.h>

#define AYB_MAGIC   0x31425941u   // 'AYB1'
#define AYB_VERSION 2

// Asset payload types
#define AYB_A_JPEG 0              // JPEG bytes, hardware-decoded
#define AYB_A_RGBA 1              // zlib'd RGBA8888 rows

// Asset flags
#define AYB_AF_HAS_ALPHA 0x01     // separate zlib'd 8-bit alpha plane

// Timeline opcodes (low 2 bits of the op byte)
#define AYB_OP_PLACE  0
#define AYB_OP_MOVE   1
#define AYB_OP_REMOVE 2
#define AYB_OP_ORDER  3
#define AYB_OPF_MATRIX 0x04
#define AYB_OPF_MULT   0x08
#define AYB_OPF_ADD    0x10

#define AYB_MAX_SLOTS 32

// Section indices in the header's section table
#define AYB_SEC_ASSETS   0
#define AYB_SEC_TIMELINE 1
#define AYB_SEC_SAMPLES  2
#define AYB_SEC_AUDIO    3
#define AYB_SEC_COUNT    4

typedef struct __attribute__((packed)) {
    uint32_t offset;
    uint32_t length;
} ayb_section_t;

typedef struct __attribute__((packed)) {
    uint32_t      magic;
    uint16_t      version;
    uint16_t      flags;
    uint32_t      frame_count;
    uint32_t      sample_rate;
    uint8_t       channels;
    uint8_t       reserved[3];
    uint16_t      asset_count;
    uint16_t      out_w;
    uint16_t      out_h;
    ayb_section_t sections[AYB_SEC_COUNT];
} ayb_header_t;

typedef struct __attribute__((packed)) {
    uint8_t  type;
    uint8_t  flags;
    uint16_t width;      // true size, after cropping
    uint16_t height;
    uint16_t dec_width;  // size the JPEG actually decodes to (multiple of 8)
    uint16_t dec_height;
    uint32_t data_off;
    uint32_t data_len;
    uint32_t raw_len;
    uint32_t alpha_off;
    uint32_t alpha_len;
} ayb_asset_desc_t;
