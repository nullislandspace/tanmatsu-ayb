#!/usr/bin/env python3
"""Replay ayb.bin on the PC and render frames to PNG.

This is the reference implementation of the device runtime: it decodes the same
container, replays the same op stream and composites with the same maths the
firmware will use, so a frame that looks right here is a frame the device is
expected to reproduce.

    tools/ayb_preview.py ayb.bin --frames 0,100,500 -o /tmp/out
"""

import argparse
import io
import struct
import zlib

import numpy as np

import aybformat as F


class Asset:
    __slots__ = ("type", "width", "height", "rgba")

    def __init__(self, type_, width, height, rgba):
        self.type = type_
        self.width = width
        self.height = height
        self.rgba = rgba          # float32 (H, W, 4), alpha 0..1


class Resource:
    def __init__(self, path):
        self.blob = open(path, "rb").read()
        self.header = F.unpack_header(self.blob)
        self.frame_count = self.header["frame_count"]
        self.out_w = self.header["out_w"]
        self.out_h = self.header["out_h"]
        self._load_assets()
        self._index_timeline()
        off, length = self.header["sections"][F.SEC_SAMPLES]
        self.samples = np.frombuffer(self.blob, dtype="<u4",
                                     count=length // 4, offset=off)

    # ----------------------------------------------------------- assets

    def _load_assets(self):
        from PIL import Image
        off, _length = self.header["sections"][F.SEC_ASSETS]
        n = self.header["asset_count"]
        base = off + n * F.ASSET_SIZE
        self.assets = []
        for i in range(n):
            (type_, flags, w, h, dec_w, dec_h, data_off, data_len, raw_len,
             alpha_off, alpha_len) = struct.unpack_from(
                F.ASSET_FMT, self.blob, off + i * F.ASSET_SIZE)
            data = self.blob[base + data_off:base + data_off + data_len]
            if type_ == F.A_JPEG:
                img = Image.open(io.BytesIO(data)).convert("RGB")
                if img.size != (dec_w, dec_h):
                    raise ValueError("asset %d: JPEG decodes to %s, descriptor says %dx%d"
                                     % (i, img.size, dec_w, dec_h))
                # The stored JPEG is padded up to a multiple of 8 for the
                # device's decoder; crop back to the real size.
                rgba = np.zeros((h, w, 4), dtype=np.float32)
                rgba[..., :3] = np.asarray(img, dtype=np.float32)[:h, :w]
                rgba[..., 3] = 1.0
            else:
                raw = zlib.decompress(data)
                if len(raw) != raw_len:
                    raise ValueError("asset %d: inflated to %d, expected %d"
                                     % (i, len(raw), raw_len))
                px = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
                rgba = px.astype(np.float32)
                rgba[..., 3] /= 255.0
            if flags & F.AF_HAS_ALPHA:
                plane = zlib.decompress(
                    self.blob[base + alpha_off:base + alpha_off + alpha_len])
                a = np.frombuffer(plane, dtype=np.uint8).reshape(h, w)
                rgba[..., 3] *= a.astype(np.float32) / 255.0
            self.assets.append(Asset(type_, w, h, rgba))

    # --------------------------------------------------------- timeline

    def _index_timeline(self):
        """Record the byte offset of every frame so seeking is O(1)."""
        off, length = self.header["sections"][F.SEC_TIMELINE]
        self.frame_offsets = []
        p = off
        end = off + length
        for _ in range(self.frame_count):
            self.frame_offsets.append(p)
            count = self.blob[p]
            p += 1
            for _op in range(count):
                flags = self.blob[p]
                kind = flags & 3
                if kind == F.OP_ORDER:
                    p += 2 + self.blob[p + 1]
                    continue
                p += 2
                if kind == F.OP_PLACE:
                    p += 2
                if flags & F.OPF_MATRIX:
                    p += 24
                if flags & F.OPF_MULT:
                    p += 4
                if flags & F.OPF_ADD:
                    p += 4
            if p > end:
                raise ValueError("timeline overran its section")
        self.timeline_end = p

    def apply_frame(self, index, slots, order):
        p = self.frame_offsets[index]
        count = self.blob[p]
        p += 1
        for _ in range(count):
            flags = self.blob[p]
            kind = flags & 3
            if kind == F.OP_ORDER:
                n = self.blob[p + 1]
                order[:] = list(self.blob[p + 2:p + 2 + n])
                p += 2 + n
                continue
            slot = self.blob[p + 1]
            p += 2
            if kind == F.OP_REMOVE:
                slots[slot] = None
                continue
            if kind == F.OP_PLACE:
                asset_id = struct.unpack_from("<H", self.blob, p)[0]
                p += 2
                slots[slot] = {"asset": asset_id,
                               "matrix": (1, 0, 0, 1, 0, 0),
                               "mult": (255,) * 4, "add": (0,) * 4}
            obj = slots[slot]
            if flags & F.OPF_MATRIX:
                obj["matrix"] = tuple(
                    v / 65536.0 for v in struct.unpack_from("<6i", self.blob, p))
                p += 24
            if flags & F.OPF_MULT:
                obj["mult"] = struct.unpack_from("<4B", self.blob, p)
                p += 4
            if flags & F.OPF_ADD:
                obj["add"] = struct.unpack_from("<4B", self.blob, p)
                p += 4
        return p


def blit(fb, asset, matrix, mult, add, bilinear=False):
    """Inverse-mapped affine blit with tint, source-over into an RGB buffer."""
    h, w = fb.shape[:2]
    a, b, c, d, tx, ty = matrix
    det = a * d - b * c
    if abs(det) < 1e-12:
        return
    corners = [(tx, ty),
               (a * asset.width + tx, b * asset.width + ty),
               (c * asset.height + tx, d * asset.height + ty),
               (a * asset.width + c * asset.height + tx,
                b * asset.width + d * asset.height + ty)]
    x0 = max(0, int(np.floor(min(p[0] for p in corners))))
    x1 = min(w, int(np.ceil(max(p[0] for p in corners))) + 1)
    y0 = max(0, int(np.floor(min(p[1] for p in corners))))
    y1 = min(h, int(np.ceil(max(p[1] for p in corners))) + 1)
    if x1 <= x0 or y1 <= y0:
        return

    ia, ib = d / det, -b / det
    ic, id_ = -c / det, a / det
    itx = -(ia * tx + ic * ty)
    ity = -(ib * tx + id_ * ty)

    ys, xs = np.mgrid[y0:y1, x0:x1]
    px = xs + 0.5
    py = ys + 0.5
    u = ia * px + ic * py + itx
    v = ib * px + id_ * py + ity

    su = np.floor(u).astype(np.int32)
    sv = np.floor(v).astype(np.int32)
    inside = (su >= 0) & (su < asset.width) & (sv >= 0) & (sv < asset.height)
    if not inside.any():
        return
    np.clip(su, 0, asset.width - 1, out=su)
    np.clip(sv, 0, asset.height - 1, out=sv)

    src = asset.rgba[sv, su]
    alpha = src[..., 3] * inside
    if alpha.max() <= 0.0:
        return
    colour = src[..., :3].copy()
    for ch in range(3):
        colour[..., ch] = colour[..., ch] * (mult[ch] / 255.0) + add[ch]
    alpha = alpha * (mult[3] / 255.0)
    np.clip(colour, 0, 255, out=colour)

    dst = fb[y0:y1, x0:x1]
    aa = alpha[..., None]
    dst *= (1.0 - aa)
    dst += colour * aa


def render(res, index, slots, order, background=(0, 0, 0)):
    fb = np.zeros((res.out_h, res.out_w, 3), dtype=np.float32)
    fb[:] = background
    for slot in order:
        obj = slots[slot]
        if obj is None:
            continue
        blit(fb, res.assets[obj["asset"]], obj["matrix"],
             obj["mult"], obj["add"])
    return np.clip(fb + 0.5, 0, 255).astype(np.uint8)


def replay(res, wanted):
    """Yield (frame_index, rgb array) for the requested frames, in order."""
    from PIL import Image  # noqa: F401  (ensures Pillow is present up front)
    slots = [None] * F.MAX_SLOTS
    order = []
    wanted = sorted(set(wanted))
    target = set(wanted)
    last = max(wanted) if wanted else -1
    for i in range(last + 1):
        res.apply_frame(i, slots, order)
        if i in target:
            yield i, render(res, i, slots, order)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("resource")
    ap.add_argument("-o", "--outdir", default=".")
    ap.add_argument("--frames", help="comma-separated frame numbers")
    ap.add_argument("--every", type=int, help="render every Nth frame")
    args = ap.parse_args()

    import os
    from PIL import Image
    res = Resource(args.resource)
    print("%s: %d frames, %d assets, %dx%d, %d Hz x%d"
          % (args.resource, res.frame_count, len(res.assets), res.out_w,
             res.out_h, res.header["sample_rate"], res.header["channels"]))
    if args.frames:
        wanted = [int(x) for x in args.frames.split(",")]
    elif args.every:
        wanted = list(range(0, res.frame_count, args.every))
    else:
        wanted = [0]
    os.makedirs(args.outdir, exist_ok=True)
    for i, rgb in replay(res, wanted):
        path = os.path.join(args.outdir, "frame_%05d.png" % i)
        Image.fromarray(rgb).save(path)
        print("  %s  ink=%.1f%%" % (path, 100.0 * (rgb.max(axis=2) > 8).mean()))


if __name__ == "__main__":
    main()
