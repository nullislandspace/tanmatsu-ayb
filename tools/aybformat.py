#!/usr/bin/env python3
"""The ayb.bin container: shared writer/reader so the preview and the device
can never drift apart on the format."""

import struct

MAGIC = 0x31425941            # 'AYB1'
VERSION = 2

# Asset payload types
A_JPEG = 0
A_RGBA = 1                    # zlib'd RGBA8888 rows

AF_HAS_ALPHA = 0x01           # asset flags: separate zlib'd 8-bit alpha plane

# Timeline opcodes (low 2 bits of the op byte)
OP_PLACE = 0
OP_MOVE = 1
OP_REMOVE = 2
OP_ORDER = 3
OPF_MATRIX = 0x04
OPF_MULT = 0x08
OPF_ADD = 0x10

MAX_SLOTS = 32

HEADER_FMT = "<IHHIIBBBBHHH"   # + 4 section entries
HEADER_SIZE = struct.calcsize(HEADER_FMT) + 4 * 8
ASSET_FMT = "<BBHHHHIIIII"
ASSET_SIZE = struct.calcsize(ASSET_FMT)

SEC_ASSETS, SEC_TIMELINE, SEC_SAMPLES, SEC_AUDIO = range(4)


def fixed(v):
    """Round to 16.16 signed fixed point."""
    n = int(round(v * 65536.0))
    if not -(1 << 31) <= n < (1 << 31):
        raise ValueError("value %r overflows 16.16 fixed point" % v)
    return n


def pack_header(frame_count, sample_rate, channels, asset_count,
                out_w, out_h, sections, flags=0):
    buf = struct.pack(HEADER_FMT, MAGIC, VERSION, flags, frame_count,
                      sample_rate, channels, 0, 0, 0, asset_count,
                      out_w, out_h)
    for off, length in sections:
        buf += struct.pack("<II", off, length)
    assert len(buf) == HEADER_SIZE, (len(buf), HEADER_SIZE)
    return buf


def unpack_header(buf):
    f = struct.unpack_from(HEADER_FMT, buf, 0)
    if f[0] != MAGIC:
        raise ValueError("bad magic 0x%08x" % f[0])
    if f[1] != VERSION:
        raise ValueError("unsupported format version %d" % f[1])
    off = struct.calcsize(HEADER_FMT)
    sections = [struct.unpack_from("<II", buf, off + i * 8) for i in range(4)]
    return {
        "version": f[1], "flags": f[2], "frame_count": f[3],
        "sample_rate": f[4], "channels": f[5], "asset_count": f[9],
        "out_w": f[10], "out_h": f[11], "sections": sections,
    }
