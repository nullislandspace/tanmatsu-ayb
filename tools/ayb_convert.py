#!/usr/bin/env python3
"""Convert AYB_1.swf into ayb.bin, the resource the Tanmatsu app replays.

The SWF is simulated frame by frame on the PC (see aybbuild/aybsim), so the
output contains only absolute, pre-resolved state changes: no timeline
semantics, no shape outlines, no colour-transform concatenation survive into
the device's view of the movie.

    tools/ayb_convert.py AYB_1.swf -o main/ayb.bin
"""

import argparse
import struct
import sys
import zlib

import aybbuild
import aybformat as F
import swfparse as S


def quantize_matrix(m):
    return (F.fixed(m.a), F.fixed(m.b), F.fixed(m.c),
            F.fixed(m.d), F.fixed(m.tx), F.fixed(m.ty))


def quantize_cxform(cx):
    mult = tuple(max(0, min(255, int(round(v * 255.0)))) for v in cx.mult)
    add = tuple(max(0, min(255, int(round(v)))) for v in cx.add)
    return mult, add


NEUTRAL_MULT = (255, 255, 255, 255)
NEUTRAL_ADD = (0, 0, 0, 0)


class SlotAllocator:
    """Maps persistent draw identities (zkeys) onto small device slot ids."""

    def __init__(self, limit=F.MAX_SLOTS):
        self.limit = limit
        self.of_key = {}
        self.free = list(range(limit))

    def acquire(self, key):
        if not self.free:
            raise ValueError("ran out of draw slots (limit %d)" % self.limit)
        slot = self.free.pop(0)
        self.of_key[key] = slot
        return slot

    def release(self, key):
        slot = self.of_key.pop(key)
        self.free.append(slot)
        self.free.sort()
        return slot


def encode_timeline(movie):
    """Delta-encode absolute frame states into the device op stream."""
    slots = SlotAllocator()
    live = {}                 # zkey -> (asset_id, matrix, mult, add)
    order = []                # slot ids, in z-order
    frames = []
    stats = {"place": 0, "move": 0, "remove": 0, "order": 0, "ops": 0}

    for state in movie.frames:
        cur = {}
        for zk, asset_id, matrix, cxform in state:
            mult, add = quantize_cxform(cxform)
            cur[zk] = (asset_id, quantize_matrix(matrix), mult, add)

        ops = bytearray()
        count = 0

        for zk in [k for k in live if k not in cur]:
            ops += struct.pack("<BB", F.OP_REMOVE, slots.release(zk))
            del live[zk]
            count += 1
            stats["remove"] += 1

        for zk in sorted(cur):
            asset_id, matrix, mult, add = cur[zk]
            prev = live.get(zk)
            if prev is not None and prev[0] == asset_id:
                if prev[1:] == (matrix, mult, add):
                    continue
                flags = F.OP_MOVE
                if prev[1] != matrix:
                    flags |= F.OPF_MATRIX
                if prev[2] != mult:
                    flags |= F.OPF_MULT
                if prev[3] != add:
                    flags |= F.OPF_ADD
                slot = slots.of_key[zk]
                stats["move"] += 1
            else:
                if prev is not None:
                    ops += struct.pack("<BB", F.OP_REMOVE, slots.release(zk))
                    count += 1
                    stats["remove"] += 1
                flags = F.OP_PLACE | F.OPF_MATRIX
                if mult != NEUTRAL_MULT:
                    flags |= F.OPF_MULT
                if add != NEUTRAL_ADD:
                    flags |= F.OPF_ADD
                slot = slots.acquire(zk)
                stats["place"] += 1

            ops.append(flags)
            ops.append(slot)
            if (flags & 3) == F.OP_PLACE:
                ops += struct.pack("<H", asset_id)
            if flags & F.OPF_MATRIX:
                ops += struct.pack("<6i", *matrix)
            if flags & F.OPF_MULT:
                ops += struct.pack("<4B", *mult)
            if flags & F.OPF_ADD:
                ops += struct.pack("<4B", *add)
            live[zk] = (asset_id, matrix, mult, add)
            count += 1

        new_order = [slots.of_key[zk] for zk in sorted(cur)]
        if new_order != order:
            ops += struct.pack("<BB", F.OP_ORDER, len(new_order))
            ops += bytes(new_order)
            order = new_order
            count += 1
            stats["order"] += 1

        if count > 255:
            raise ValueError("frame has %d ops, exceeding the u8 count" % count)
        stats["ops"] += count
        frames.append(bytes([count]) + bytes(ops))

    return b"".join(frames), stats


def encode_assets(movie):
    """Serialise asset descriptors plus their payload blob."""
    descriptors = bytearray()
    blob = bytearray()
    for a in movie.assets:
        if a.type == F.A_JPEG:
            payload, dec_w, dec_h = S.pad_jpeg_dimensions(a.payload)
            raw_len = len(payload)
        else:
            payload = zlib.compress(a.payload, 9)
            raw_len = len(a.payload)
            dec_w, dec_h = a.width, a.height
        data_off = len(blob)
        blob += payload
        blob += b"\0" * (-len(blob) % 4)

        flags = 0
        alpha_off = alpha_len = 0
        if a.alpha is not None:
            flags |= F.AF_HAS_ALPHA
            comp = zlib.compress(a.alpha.tobytes(), 9)
            alpha_off = len(blob)
            alpha_len = len(comp)
            blob += comp
            blob += b"\0" * (-len(blob) % 4)

        descriptors += struct.pack(
            F.ASSET_FMT, a.type, flags, a.width, a.height, dec_w, dec_h,
            data_off, len(payload), raw_len, alpha_off, alpha_len)
    return bytes(descriptors), bytes(blob)


def encode_audio(swf):
    """Concatenate the MP3 stream and build the per-frame sample clock."""
    audio = bytearray()
    samples = bytearray()
    total = 0
    blocks = {}
    for nsamples, _seek, mp3, frame_no in swf.stream_blocks:
        blocks.setdefault(frame_no, []).append((nsamples, mp3))
    for frame in range(swf.frame_count):
        for nsamples, mp3 in blocks.get(frame, ()):
            audio += mp3
            total += nsamples
        samples += struct.pack("<I", total)
    return bytes(audio), bytes(samples), total


def build(swf_path, out_path, verbose=True):
    swf = S.parse(swf_path)
    movie = aybbuild.build_movie(swf)
    for w in movie.warnings:
        print("warning: %s" % w, file=sys.stderr)

    descriptors, blob = encode_assets(movie)
    timeline, stats = encode_timeline(movie)
    audio, samples, total_samples = encode_audio(swf)

    sections = []
    payloads = [descriptors + blob, timeline, samples, audio]
    off = F.HEADER_SIZE
    for p in payloads:
        off += -off % 16
        sections.append((off, len(p)))
        off += len(p)

    header = F.pack_header(swf.frame_count, swf.stream.rate,
                           swf.stream.channels, len(movie.assets),
                           aybbuild.OUT_W, aybbuild.OUT_H, sections)
    out = bytearray(header)
    for (start, _length), p in zip(sections, payloads):
        out += b"\0" * (start - len(out))
        out += p

    with open(out_path, "wb") as fh:
        fh.write(out)

    if verbose:
        names = ["assets", "timeline", "samples", "audio"]
        print("wrote %s (%.2f MB)" % (out_path, len(out) / 1048576))
        print("  %d frames, %d assets, %d draw slots max"
              % (swf.frame_count, len(movie.assets), F.MAX_SLOTS))
        for name, (start, length) in zip(names, sections):
            print("  %-9s @%8d  %8.1f KB" % (name, start, length / 1024))
        print("  ops: %(place)d place, %(move)d move, %(remove)d remove, "
              "%(order)d order (%(ops)d total)" % stats)
        print("  audio: %d samples @ %d Hz = %.1f s (video %.1f s)"
              % (total_samples, swf.stream.rate,
                 total_samples / swf.stream.rate, swf.frame_count / swf.fps))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("swf")
    ap.add_argument("-o", "--output", default="main/ayb.bin")
    args = ap.parse_args()
    build(args.swf, args.output)


if __name__ == "__main__":
    main()
