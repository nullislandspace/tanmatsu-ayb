#!/usr/bin/env python3
"""Deep analysis of AYB_1.swf: bitmap dims, matrix complexity, fills, depths."""
import sys, struct
from collections import Counter

path = sys.argv[1]
raw = open(path, "rb").read()
assert raw[:3] == b"FWS"
body = raw[8:]

class BR:
    def __init__(self, data, pos=0):
        self.d, self.pos, self.bit = data, pos, 0
    def align(self):
        if self.bit: self.pos += 1; self.bit = 0
    def ub(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.pos] >> (7 - self.bit)) & 1)
            self.bit += 1
            if self.bit == 8: self.bit = 0; self.pos += 1
        return v
    def sb(self, n):
        v = self.ub(n)
        return v - (1 << n) if n and v & (1 << (n - 1)) else v
    def fb(self, n):
        return self.sb(n) / 65536.0
    def u8(self): self.align(); v = self.d[self.pos]; self.pos += 1; return v
    def u16(self): self.align(); v = struct.unpack_from("<H", self.d, self.pos)[0]; self.pos += 2; return v

def read_rect(br):
    n = br.ub(5)
    r = [br.sb(n) for _ in range(4)]
    br.align()
    return r

def read_matrix(br):
    info = {"scale": None, "rotate": None}
    if br.ub(1):
        n = br.ub(5); info["scale"] = (br.fb(n), br.fb(n))
    if br.ub(1):
        n = br.ub(5); info["rotate"] = (br.fb(n), br.fb(n))
    n = br.ub(5)
    info["translate"] = (br.sb(n), br.sb(n))
    br.align()
    return info

def read_cxform(br, alpha):
    br.align()
    b = BR(br.d, br.pos)
    has_add = b.ub(1); has_mult = b.ub(1); n = b.ub(4)
    cnt = 4 if alpha else 3
    mult = [b.sb(n) for _ in range(cnt)] if has_mult else None
    add = [b.sb(n) for _ in range(cnt)] if has_add else None
    b.align()
    br.pos, br.bit = b.pos, 0
    return mult, add

# skip header rect etc.
br = BR(body)
read_rect(br)
pos = br.pos + 4  # frame rate + count

def jpeg_dims(data):
    i = 0
    if data[:4] == b"\xff\xd9\xff\xd8":  # SWF erroneous header
        i = 4
    while i + 9 < len(data):
        if data[i] == 0xFF and data[i+1] in (0xC0, 0xC1, 0xC2, 0xC3):
            h, w = struct.unpack_from(">HH", data, i + 5)
            return w, h
        if data[i] == 0xFF and data[i+1] not in (0xD8, 0x01) and not (0xD0 <= data[i+1] <= 0xD9):
            i += 2 + struct.unpack_from(">H", data, i + 2)[0]
        else:
            i += 1
    return None

FILL_T = {0x00: "solid", 0x10: "lin-grad", 0x12: "rad-grad",
          0x40: "bitmap-tiled", 0x41: "bitmap-clipped",
          0x42: "bitmap-tiled-ns", 0x43: "bitmap-clipped-ns"}

fill_counts = Counter()
line_count = 0

def parse_styles(b2, ver):
    global line_count
    n = b2.u8()
    if n == 0xFF and ver >= 2: n = b2.u16()
    for _ in range(n):
        t = b2.u8()
        fill_counts[FILL_T.get(t, hex(t))] += 1
        if t == 0x00:
            b2.pos += 4 if ver >= 3 else 3
        elif t in (0x10, 0x12):
            read_matrix(b2)
            g = b2.u8() & 0x0F
            b2.pos += g * (5 if ver >= 3 else 4)
        else:
            b2.u16(); read_matrix(b2)
    n = b2.u8()
    if n == 0xFF and ver >= 2: n = b2.u16()
    line_count += n
    for _ in range(n):
        b2.u16(); b2.pos += 4 if ver >= 3 else 3

# stats
bitmaps = {}          # id -> (kind, w, h)
place_stats = Counter()
matrix_kinds = Counter()
scale_vals = []
depth_now = {}
max_depth_objs = 0
placed_chars = set()
sprite_frames = {}
char_kind = {}
frames_seen = 0
jpegtables = b""

def scan_tags(data, pos, end, in_sprite=None):
    global max_depth_objs, frames_seen, jpegtables, line_count
    while pos + 2 <= end:
        tc = struct.unpack_from("<H", data, pos)[0]
        tag, ln = tc >> 6, tc & 0x3F
        pos += 2
        if ln == 0x3F:
            ln = struct.unpack_from("<I", data, pos)[0]; pos += 4
        pl = data[pos:pos + ln]
        if tag == 8:
            jpegtables = pl
        elif tag in (6, 21):  # DefineBits / JPEG2
            cid = struct.unpack_from("<H", pl)[0]
            src = (jpegtables[:-2] + pl[2:]) if tag == 6 else pl[2:]
            d = jpeg_dims(src)
            bitmaps[cid] = ("jpeg", d)
            char_kind[cid] = "jpeg"
        elif tag == 36:  # Lossless2
            cid, fmt, w, h = struct.unpack_from("<HBHH", pl)
            bitmaps[cid] = ("lossless2-fmt%d" % fmt, (w, h))
            char_kind[cid] = "lossless"
        elif tag in (2, 22, 32):  # DefineShape 1/2/3
            ver = {2: 1, 22: 2, 32: 3}[tag]
            b2 = BR(pl); cid = b2.u16(); read_rect(b2)
            parse_styles(b2, ver)
            char_kind[cid] = "shape"
        elif tag == 39:  # DefineSprite
            cid, fc = struct.unpack_from("<HH", pl)
            char_kind[cid] = "sprite"
            sprite_frames[cid] = fc
            scan_tags(data, pos + 4, pos + ln, in_sprite=cid)
        elif tag in (11, 33):
            cid = struct.unpack_from("<H", pl)[0]; char_kind[cid] = "text"
        elif tag == 37:
            cid = struct.unpack_from("<H", pl)[0]; char_kind[cid] = "edittext"
        elif tag == 34:
            cid = struct.unpack_from("<H", pl)[0]; char_kind[cid] = "button"
        elif tag == 26:  # PlaceObject2
            b2 = BR(pl)
            flags = b2.u8()
            depth = b2.u16()
            cid = None
            if flags & 2:
                cid = b2.u16(); placed_chars.add(cid)
            if flags & 4:
                m = read_matrix(b2)
                if m["rotate"]:
                    matrix_kinds["rotate/skew"] += 1
                elif m["scale"] and m["scale"] != (1.0, 1.0):
                    matrix_kinds["scale"] += 1
                    scale_vals.append(m["scale"])
                else:
                    matrix_kinds["translate-only"] += 1
            else:
                matrix_kinds["no-matrix"] += 1
            if flags & 8:
                mult, add = read_cxform(b2, True)
                place_stats["cxform"] += 1
                if add: place_stats["cxform-with-add"] += 1
            if flags & 16: place_stats["ratio"] += 1
            if flags & 64: place_stats["clipdepth"] += 1
            if flags & 128: place_stats["clipactions"] += 1
            if in_sprite is None:
                if flags & 2:
                    depth_now[depth] = cid
                max_depth_objs = max(max_depth_objs, len(depth_now))
        elif tag == 28 and in_sprite is None:
            depth_now.pop(struct.unpack_from("<H", pl)[0], None)
        elif tag == 1 and in_sprite is None:
            frames_seen += 1
        pos += ln
        if tag == 0:
            break

scan_tags(body, pos, len(body))

print(f"frames scanned: {frames_seen}")
print(f"\nbitmaps ({len(bitmaps)}):")
total_px = 0
for cid, (kind, d) in sorted(bitmaps.items()):
    used = "used" if cid in placed_chars or True else ""
    if d: total_px += d[0] * d[1]
    print(f"  id={cid:<4d} {kind:16s} {d}")
print(f"total bitmap pixels: {total_px} -> RGB565 {total_px*2/1024:.0f} KiB, RGBA8888 {total_px*4/1024:.0f} KiB")

print(f"\nPlaceObject2 matrix kinds: {dict(matrix_kinds)}")
if scale_vals:
    sx = sorted(v[0] for v in scale_vals)
    print(f"  scale range: {sx[0]:.3f} .. {sx[-1]:.3f} ({len(scale_vals)} scaled placements)")
print(f"other place features: {dict(place_stats)}")
print(f"\nfill styles used: {dict(fill_counts)}; line styles total: {line_count}")
print(f"max simultaneous objects on main timeline: {max_depth_objs}")
kinds = Counter(char_kind.values())
print(f"character kinds: {dict(kinds)}")
print(f"sprites (id: frames): {sprite_frames}")
unplaced = [c for c in char_kind if c not in placed_chars]
print(f"characters never placed directly: {len(unplaced)} (may be in buttons/sprites): {sorted(unplaced)[:20]}")
