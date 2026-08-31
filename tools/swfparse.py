#!/usr/bin/env python3
"""SWF parsing library for the AYB converter.

Covers exactly the feature set AYB_1.swf uses (Flash 4, uncompressed): tag
stream, RECT/MATRIX/CXFORM, DefineShape 1-3, DefineBits + JPEGTables,
DefineBitsJPEG2, DefineBitsLossless2, PlaceObject2/RemoveObject2,
DefineSprite, DefineFont/DefineText, SoundStreamHead/SoundStreamBlock.
"""

import struct
import zlib
from dataclasses import dataclass, field

TWIPS = 20.0  # twips per pixel

# ---------------------------------------------------------------- bit reader


class BitReader:
    __slots__ = ("d", "pos", "bit")

    def __init__(self, data, pos=0):
        self.d = data
        self.pos = pos
        self.bit = 0

    def align(self):
        if self.bit:
            self.bit = 0
            self.pos += 1

    def ub(self, n):
        v = 0
        d = self.d
        for _ in range(n):
            v = (v << 1) | ((d[self.pos] >> (7 - self.bit)) & 1)
            self.bit += 1
            if self.bit == 8:
                self.bit = 0
                self.pos += 1
        return v

    def sb(self, n):
        v = self.ub(n)
        if n and (v & (1 << (n - 1))):
            v -= 1 << n
        return v

    def fb(self, n):
        return self.sb(n) / 65536.0

    def u8(self):
        self.align()
        v = self.d[self.pos]
        self.pos += 1
        return v

    def u16(self):
        self.align()
        v = struct.unpack_from("<H", self.d, self.pos)[0]
        self.pos += 2
        return v

    def s16(self):
        self.align()
        v = struct.unpack_from("<h", self.d, self.pos)[0]
        self.pos += 2
        return v

    def u32(self):
        self.align()
        v = struct.unpack_from("<I", self.d, self.pos)[0]
        self.pos += 4
        return v

    def take(self, n):
        self.align()
        v = self.d[self.pos:self.pos + n]
        self.pos += n
        return v

    def string(self):
        self.align()
        end = self.d.index(0, self.pos)
        v = self.d[self.pos:end]
        self.pos = end + 1
        return v.decode("latin1")

    def rgb(self):
        self.align()
        r, g, b = self.d[self.pos], self.d[self.pos + 1], self.d[self.pos + 2]
        self.pos += 3
        return (r, g, b, 255)

    def rgba(self):
        self.align()
        r, g, b, a = self.d[self.pos:self.pos + 4]
        self.pos += 4
        return (r, g, b, a)

    def rect(self):
        n = self.ub(5)
        r = (self.sb(n), self.sb(n), self.sb(n), self.sb(n))  # xmin xmax ymin ymax
        self.align()
        return r


# ------------------------------------------------------------------- matrix


class Matrix:
    """2x3 affine.  x' = a*x + c*y + tx ; y' = b*x + d*y + ty (tx/ty in twips)."""

    __slots__ = ("a", "b", "c", "d", "tx", "ty")

    def __init__(self, a=1.0, b=0.0, c=0.0, d=1.0, tx=0.0, ty=0.0):
        self.a, self.b, self.c, self.d, self.tx, self.ty = a, b, c, d, tx, ty

    @classmethod
    def read(cls, br):
        a = d = 1.0
        b = c = 0.0
        if br.ub(1):
            n = br.ub(5)
            a = br.fb(n)
            d = br.fb(n)
        if br.ub(1):
            n = br.ub(5)
            b = br.fb(n)
            c = br.fb(n)
        n = br.ub(5)
        tx = br.sb(n)
        ty = br.sb(n)
        br.align()
        return cls(a, b, c, d, tx, ty)

    @classmethod
    def scale(cls, sx, sy=None):
        return cls(sx, 0.0, 0.0, sx if sy is None else sy, 0.0, 0.0)

    @classmethod
    def translate(cls, tx, ty):
        return cls(1.0, 0.0, 0.0, 1.0, tx, ty)

    def __mul__(self, o):
        """self * o -- apply `o` first, then `self`."""
        return Matrix(
            self.a * o.a + self.c * o.b,
            self.b * o.a + self.d * o.b,
            self.a * o.c + self.c * o.d,
            self.b * o.c + self.d * o.d,
            self.a * o.tx + self.c * o.ty + self.tx,
            self.b * o.tx + self.d * o.ty + self.ty,
        )

    def apply(self, x, y):
        return (self.a * x + self.c * y + self.tx, self.b * x + self.d * y + self.ty)

    def det(self):
        return self.a * self.d - self.b * self.c

    def inverse(self):
        det = self.det()
        if abs(det) < 1e-12:
            raise ValueError("singular matrix")
        ia, ib = self.d / det, -self.b / det
        ic, id_ = -self.c / det, self.a / det
        return Matrix(ia, ib, ic, id_,
                      -(ia * self.tx + ic * self.ty),
                      -(ib * self.tx + id_ * self.ty))

    def max_scale(self):
        """Largest singular value (upper bound on how much this magnifies)."""
        a, b, c, d = self.a, self.b, self.c, self.d
        e = (a * a + b * b + c * c + d * d) / 2.0
        f = ((a * a + b * b - c * c - d * d) / 2.0) ** 2 + (a * c + b * d) ** 2
        return (e + f ** 0.5) ** 0.5

    def is_translation(self, eps=1e-6):
        return (abs(self.a - 1) < eps and abs(self.d - 1) < eps
                and abs(self.b) < eps and abs(self.c) < eps)

    def __repr__(self):
        return ("Matrix(%.4f %.4f %.4f %.4f %.1f %.1f)"
                % (self.a, self.b, self.c, self.d, self.tx, self.ty))


IDENTITY = Matrix()


# ------------------------------------------------------------------- cxform


class CXForm:
    """Colour transform: c' = c * mult + add, per RGBA channel."""

    __slots__ = ("mult", "add")

    def __init__(self, mult=None, add=None):
        self.mult = list(mult) if mult else [1.0, 1.0, 1.0, 1.0]
        self.add = list(add) if add else [0, 0, 0, 0]

    @classmethod
    def read(cls, br, has_alpha=True):
        br.align()
        has_add = br.ub(1)
        has_mult = br.ub(1)
        n = br.ub(4)
        cnt = 4 if has_alpha else 3
        mult = [1.0, 1.0, 1.0, 1.0]
        add = [0, 0, 0, 0]
        if has_mult:
            for i in range(cnt):
                mult[i] = br.sb(n) / 256.0
        if has_add:
            for i in range(cnt):
                add[i] = br.sb(n)
        br.align()
        return cls(mult, add)

    def __mul__(self, o):
        """self * o -- apply `o` (child) first, then `self` (parent)."""
        return CXForm(
            [self.mult[i] * o.mult[i] for i in range(4)],
            [self.mult[i] * o.add[i] + self.add[i] for i in range(4)],
        )

    def is_identity(self, eps=1e-6):
        return (all(abs(m - 1.0) < eps for m in self.mult)
                and all(a == 0 for a in self.add))

    def has_add(self):
        return any(a != 0 for a in self.add)

    def __repr__(self):
        return "CXForm(mult=%s add=%s)" % (
            ["%.3f" % m for m in self.mult], self.add)


NEUTRAL_CX = CXForm()


# -------------------------------------------------------------- fill styles

FILL_SOLID = 0x00
FILL_LINEAR_GRADIENT = 0x10
FILL_RADIAL_GRADIENT = 0x12
FILL_BITMAP_TILED = 0x40
FILL_BITMAP_CLIPPED = 0x41
FILL_BITMAP_TILED_NS = 0x42
FILL_BITMAP_CLIPPED_NS = 0x43

BITMAP_FILLS = (FILL_BITMAP_TILED, FILL_BITMAP_CLIPPED,
                FILL_BITMAP_TILED_NS, FILL_BITMAP_CLIPPED_NS)


@dataclass
class FillStyle:
    type: int
    color: tuple = None          # solid: (r,g,b,a)
    bitmap_id: int = None        # bitmap fills
    matrix: Matrix = None        # bitmap/gradient fills: bitmap-space -> shape twips
    gradient: list = None        # [(ratio, rgba), ...]

    @property
    def is_bitmap(self):
        return self.type in BITMAP_FILLS

    @property
    def smoothed(self):
        return self.type in (FILL_BITMAP_TILED, FILL_BITMAP_CLIPPED)

    @property
    def tiled(self):
        return self.type in (FILL_BITMAP_TILED, FILL_BITMAP_TILED_NS)


@dataclass
class LineStyle:
    width: int
    color: tuple


def _read_fill_styles(br, ver):
    n = br.u8()
    if n == 0xFF and ver >= 2:
        n = br.u16()
    out = []
    for _ in range(n):
        t = br.u8()
        if t == FILL_SOLID:
            out.append(FillStyle(t, color=br.rgba() if ver >= 3 else br.rgb()))
        elif t in (FILL_LINEAR_GRADIENT, FILL_RADIAL_GRADIENT):
            mat = Matrix.read(br)
            cnt = br.u8() & 0x0F
            grad = []
            for _ in range(cnt):
                ratio = br.u8()
                grad.append((ratio, br.rgba() if ver >= 3 else br.rgb()))
            out.append(FillStyle(t, matrix=mat, gradient=grad))
        elif t in BITMAP_FILLS:
            bid = br.u16()
            out.append(FillStyle(t, bitmap_id=bid, matrix=Matrix.read(br)))
        else:
            raise ValueError("unsupported fill style 0x%02x" % t)
    return out


def _read_line_styles(br, ver):
    n = br.u8()
    if n == 0xFF and ver >= 2:
        n = br.u16()
    out = []
    for _ in range(n):
        w = br.u16()
        out.append(LineStyle(w, br.rgba() if ver >= 3 else br.rgb()))
    return out


# --------------------------------------------------------------- shape data


@dataclass
class Edge:
    """A directed edge in twips.  Curved edges carry a quadratic control point."""
    x0: float
    y0: float
    x1: float
    y1: float
    cx: float = None
    cy: float = None
    fill0: int = 0   # fill style index (1-based, 0 = none) on the left
    fill1: int = 0   # ... on the right
    line: int = 0


@dataclass
class Shape:
    id: int
    bounds: tuple                       # (xmin, xmax, ymin, ymax) twips
    fills: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    edges: list = field(default_factory=list)


def parse_shape_records(br, ver, fills, lines, with_styles=True):
    """Read SHAPERECORDs.  Returns (edges, fills, lines) with style arrays grown
    by any StateNewStyles record (indices in edges stay valid across those)."""
    n_fill_bits = br.ub(4)
    n_line_bits = br.ub(4)
    x = y = 0.0
    fs0 = fs1 = ls = 0
    fill_base = 0
    line_base = 0
    edges = []
    while True:
        if br.ub(1):  # edge record
            if br.ub(1):  # straight
                nb = br.ub(4) + 2
                if br.ub(1):  # general line
                    dx = br.sb(nb)
                    dy = br.sb(nb)
                elif br.ub(1):  # vertical
                    dx, dy = 0, br.sb(nb)
                else:  # horizontal
                    dx, dy = br.sb(nb), 0
                nx, ny = x + dx, y + dy
                edges.append(Edge(x, y, nx, ny, fill0=fs0, fill1=fs1, line=ls))
                x, y = nx, ny
            else:  # curved
                nb = br.ub(4) + 2
                cdx = br.sb(nb)
                cdy = br.sb(nb)
                adx = br.sb(nb)
                ady = br.sb(nb)
                cx, cy = x + cdx, y + cdy
                nx, ny = cx + adx, cy + ady
                edges.append(Edge(x, y, nx, ny, cx, cy, fs0, fs1, ls))
                x, y = nx, ny
        else:
            flags = br.ub(5)
            if flags == 0:
                break
            if flags & 0x01:  # StateMoveTo
                nb = br.ub(5)
                x = br.sb(nb)
                y = br.sb(nb)
            if flags & 0x02:  # StateFillStyle0
                v = br.ub(n_fill_bits)
                fs0 = 0 if v == 0 else v + fill_base
            if flags & 0x04:  # StateFillStyle1
                v = br.ub(n_fill_bits)
                fs1 = 0 if v == 0 else v + fill_base
            if flags & 0x08:  # StateLineStyle
                v = br.ub(n_line_bits)
                ls = 0 if v == 0 else v + line_base
            if flags & 0x10:  # StateNewStyles
                if not with_styles:
                    raise ValueError("StateNewStyles in a glyph shape")
                fill_base = len(fills)
                line_base = len(lines)
                fills.extend(_read_fill_styles(br, ver))
                lines.extend(_read_line_styles(br, ver))
                n_fill_bits = br.ub(4)
                n_line_bits = br.ub(4)
                fs0 = fs1 = ls = 0
    br.align()
    return edges


def parse_define_shape(payload, ver):
    br = BitReader(payload)
    sid = br.u16()
    bounds = br.rect()
    fills = _read_fill_styles(br, ver)
    lines = _read_line_styles(br, ver)
    edges = parse_shape_records(br, ver, fills, lines)
    return Shape(sid, bounds, fills, lines, edges)


def parse_glyph_shape(br):
    """SHAPE (no style arrays) as found in DefineFont glyph tables."""
    return parse_shape_records(br, 1, [], [], with_styles=False)


# ---------------------------------------------------------------- tag layer

TAG_END = 0
TAG_SHOW_FRAME = 1
TAG_DEFINE_SHAPE = 2
TAG_PLACE_OBJECT = 4
TAG_REMOVE_OBJECT = 5
TAG_DEFINE_BITS = 6
TAG_JPEG_TABLES = 8
TAG_SET_BACKGROUND_COLOR = 9
TAG_DEFINE_FONT = 10
TAG_DEFINE_TEXT = 11
TAG_DO_ACTION = 12
TAG_DEFINE_FONT_INFO = 13
TAG_SOUND_STREAM_HEAD = 18
TAG_SOUND_STREAM_BLOCK = 19
TAG_DEFINE_BITS_LOSSLESS = 20
TAG_DEFINE_BITS_JPEG2 = 21
TAG_DEFINE_SHAPE2 = 22
TAG_PROTECT = 24
TAG_PLACE_OBJECT2 = 26
TAG_REMOVE_OBJECT2 = 28
TAG_DEFINE_SHAPE3 = 32
TAG_DEFINE_TEXT2 = 33
TAG_DEFINE_BUTTON2 = 34
TAG_DEFINE_BITS_JPEG3 = 35
TAG_DEFINE_BITS_LOSSLESS2 = 36
TAG_DEFINE_EDIT_TEXT = 37
TAG_DEFINE_SPRITE = 39
TAG_FRAME_LABEL = 43
TAG_SOUND_STREAM_HEAD2 = 45
TAG_DEFINE_FONT2 = 48

SOUND_RATES = {0: 5512, 1: 11025, 2: 22050, 3: 44100}
SOUND_FORMATS = {0: "pcm-be", 1: "adpcm", 2: "mp3", 3: "pcm-le",
                 6: "nellymoser", 11: "speex"}


@dataclass
class Place:
    depth: int
    move: bool
    char_id: int = None
    matrix: Matrix = None
    cxform: CXForm = None
    ratio: int = None
    name: str = None
    clip_depth: int = None


@dataclass
class Remove:
    depth: int
    char_id: int = None


def parse_place_object2(payload):
    br = BitReader(payload)
    flags = br.u8()
    p = Place(depth=br.u16(), move=bool(flags & 0x01))
    if flags & 0x02:
        p.char_id = br.u16()
    if flags & 0x04:
        p.matrix = Matrix.read(br)
    if flags & 0x08:
        p.cxform = CXForm.read(br, has_alpha=True)
    if flags & 0x10:
        p.ratio = br.u16()
    if flags & 0x20:
        p.name = br.string()
    if flags & 0x40:
        p.clip_depth = br.u16()
    # ClipActions (0x80) intentionally not parsed -- it is always last.
    return p


def parse_place_object1(payload):
    br = BitReader(payload)
    p = Place(depth=0, move=False)
    p.char_id = br.u16()
    p.depth = br.u16()
    p.matrix = Matrix.read(br)
    if br.pos < len(payload):
        p.cxform = CXForm.read(br, has_alpha=False)
    return p


@dataclass
class Bitmap:
    id: int
    kind: str                  # "jpeg" | "argb"
    width: int
    height: int
    jpeg: bytes = None         # complete JPEG stream (kind == "jpeg")
    pixels: bytes = None       # RGBA rows, w*h*4 (kind == "argb")


def _strip_swf_jpeg(data):
    """Old SWF encoders prepend a bogus EOI+SOI pair; drop it."""
    if data[:4] == b"\xff\xd9\xff\xd8":
        return data[4:]
    return data


SOF_BASELINE = (0xC0, 0xC1)


def pad_jpeg_dimensions(data):
    """Round a JPEG's declared size up to whole MCUs, in place.

    The ESP32-P4 decoder rejects pictures whose dimensions are not divisible by
    8, and it always emits whole MCUs: it reports
    `process_h = ceil(w/mcux)*mcux` (likewise vertically) and writes rows at
    that pitch.  Declaring the MCU-rounded size makes the emitted geometry
    exactly what the descriptor says, so the device never has to guess a row
    stride -- guessing it is what turned several images into sheared noise.

    Rounding up to the MCU grid cannot change the MCU count, so the entropy
    data stays valid byte for byte; the padding pixels already exist in the
    final row/column of MCUs and are cropped again on the device.

    Returns (patched_bytes, decoded_width, decoded_height).
    """
    i = 0
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if m in SOF_BASELINE:
            h, w = struct.unpack_from(">HH", data, i + 5)
            ncomp = data[i + 9]
            max_h = max_v = 1
            for c in range(ncomp):
                sampling = data[i + 10 + c * 3 + 1]
                max_h = max(max_h, sampling >> 4)
                max_v = max(max_v, sampling & 0x0F)
            mcux, mcuy = max_h * 8, max_v * 8
            pw = -(-w // mcux) * mcux
            ph = -(-h // mcuy) * mcuy
            if pw == w and ph == h:
                return data, w, h
            out = bytearray(data)
            struct.pack_into(">HH", out, i + 5, ph, pw)
            return bytes(out), pw, ph
        if m == 0xD9:
            break
        i += 2 + struct.unpack_from(">H", data, i + 2)[0]
    # Progressive or otherwise unusual: leave it alone, the device reports it.
    w, h = jpeg_dimensions(data)
    return data, w, h


def jpeg_dimensions(data):
    i = 0
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack_from(">HH", data, i + 5)
            return w, h
        if m == 0xD9:
            break
        i += 2 + struct.unpack_from(">H", data, i + 2)[0]
    raise ValueError("no SOF marker in JPEG")


def parse_define_bits_lossless(payload, tag):
    """DefineBitsLossless(2) -> RGBA pixel buffer."""
    cid, fmt, w, h = struct.unpack_from("<HBHH", payload)
    off = 7
    ncolors = 0
    if fmt == 3:
        ncolors = payload[off] + 1
        off += 1
    raw = zlib.decompress(payload[off:])
    has_alpha = (tag == TAG_DEFINE_BITS_LOSSLESS2)
    out = bytearray(w * h * 4)
    if fmt == 3:
        psz = 4 if has_alpha else 3
        src = raw[:ncolors * psz]
        pix = raw[ncolors * psz:]
        # Expand to a full 256-entry RGBA LUT.  Indices past the declared
        # colour-table size occur in the wild (encoder padding); Flash renders
        # those as transparent, so leave the tail zeroed.
        lut = bytearray(256 * 4)
        for i in range(ncolors):
            c = i * psz
            lut[i * 4 + 0] = src[c]
            lut[i * 4 + 1] = src[c + 1]
            lut[i * 4 + 2] = src[c + 2]
            lut[i * 4 + 3] = src[c + 3] if has_alpha else 255
        lut = bytes(lut)
        stride = (w + 3) & ~3          # rows padded to 32-bit
        for y in range(h):
            row = pix[y * stride:y * stride + w]
            base = y * w * 4
            out[base:base + w * 4] = b"".join(
                lut[c * 4:c * 4 + 4] for c in row)
    elif fmt == 4:                      # 15-bit, PIX15 padded to 16 bit
        stride = ((w * 2) + 3) & ~3
        for y in range(h):
            base = y * w * 4
            for x in range(w):
                v = struct.unpack_from(">H", raw, y * stride + x * 2)[0]
                out[base + x * 4 + 0] = ((v >> 10) & 31) * 255 // 31
                out[base + x * 4 + 1] = ((v >> 5) & 31) * 255 // 31
                out[base + x * 4 + 2] = (v & 31) * 255 // 31
                out[base + x * 4 + 3] = 255
    elif fmt == 5:                      # 24/32 bit, stored as (A|pad)RGB
        stride = w * 4
        for y in range(h):
            base = y * w * 4
            for x in range(w):
                o = y * stride + x * 4
                a = raw[o] if has_alpha else 255
                # DefineBitsLossless2 fmt5 stores premultiplied ARGB
                r, g, b = raw[o + 1], raw[o + 2], raw[o + 3]
                if has_alpha and 0 < a < 255:
                    r = min(255, r * 255 // a)
                    g = min(255, g * 255 // a)
                    b = min(255, b * 255 // a)
                out[base + x * 4 + 0] = r
                out[base + x * 4 + 1] = g
                out[base + x * 4 + 2] = b
                out[base + x * 4 + 3] = a
    else:
        raise ValueError("unsupported lossless format %d" % fmt)
    return Bitmap(cid, "argb", w, h, pixels=bytes(out))


# ----------------------------------------------------------------- text/font


@dataclass
class Font:
    id: int
    glyphs: list = field(default_factory=list)   # list of edge-lists (EM units)
    codes: list = field(default_factory=list)    # parallel char codes (FontInfo)
    advances: list = field(default_factory=list)
    scale: float = 1024.0                        # EM units per em


@dataclass
class TextRun:
    font_id: int
    color: tuple
    height: int          # twips
    x: float             # twips, run origin
    y: float
    glyphs: list         # [(glyph_index, advance_twips), ...]


@dataclass
class Text:
    id: int
    bounds: tuple
    matrix: Matrix
    runs: list = field(default_factory=list)


def parse_define_font(payload):
    br = BitReader(payload)
    fid = br.u16()
    first = br.u16()
    count = first // 2
    offsets = [first] + [br.u16() for _ in range(count - 1)]
    f = Font(fid, scale=1024.0)
    for i, off in enumerate(offsets):
        gb = BitReader(payload, 2 + off)
        f.glyphs.append(parse_glyph_shape(gb))
    return f


def parse_define_font2(payload):
    br = BitReader(payload)
    fid = br.u16()
    flags = br.u8()
    wide_offsets = bool(flags & 0x08)
    wide_codes = bool(flags & 0x04)
    br.u8()                       # language code
    nlen = br.u8()
    br.take(nlen)                 # font name
    count = br.u16()
    f = Font(fid, scale=1024.0)
    if count == 0:
        return f
    tbl = br.pos
    rd = (lambda p: struct.unpack_from("<I", payload, p)[0]) if wide_offsets else \
         (lambda p: struct.unpack_from("<H", payload, p)[0])
    step = 4 if wide_offsets else 2
    offsets = [rd(tbl + i * step) for i in range(count)]
    code_off = rd(tbl + count * step)
    for off in offsets:
        f.glyphs.append(parse_glyph_shape(BitReader(payload, tbl + off)))
    cb = BitReader(payload, tbl + code_off)
    f.codes = [cb.u16() if wide_codes else cb.u8() for _ in range(count)]
    return f


def parse_define_font_info(payload):
    br = BitReader(payload)
    fid = br.u16()
    nlen = br.u8()
    br.take(nlen)
    flags = br.u8()
    wide = bool(flags & 0x01)
    codes = []
    while br.pos < len(payload):
        codes.append(br.u16() if wide else br.u8())
    return fid, codes


def parse_define_text(payload, ver):
    br = BitReader(payload)
    tid = br.u16()
    bounds = br.rect()
    matrix = Matrix.read(br)
    glyph_bits = br.u8()
    advance_bits = br.u8()
    t = Text(tid, bounds, matrix)
    font_id = None
    color = (0, 0, 0, 255)
    height = 12 * 20
    x = y = 0.0
    while True:
        flags = br.u8()
        if flags == 0:
            break
        if flags & 0x80:                      # text record type 1
            if flags & 0x08:
                font_id = br.u16()
            if flags & 0x04:
                color = br.rgba() if ver >= 2 else br.rgb()
            if flags & 0x01:
                x = br.s16()
            if flags & 0x02:
                y = br.s16()
            if flags & 0x08:
                height = br.u16()
            n = br.u8()
            glyphs = []
            for _ in range(n):
                gi = br.ub(glyph_bits)
                adv = br.sb(advance_bits)
                glyphs.append((gi, adv))
            br.align()
            if glyphs:
                t.runs.append(TextRun(font_id, color, height, x, y, glyphs))
                x += sum(g[1] for g in glyphs)
        else:
            raise ValueError("unexpected glyph record in DefineText")
    return t


# ---------------------------------------------------------------- documents


@dataclass
class Sprite:
    id: int
    frame_count: int
    frames: list = field(default_factory=list)   # list of per-frame control lists


@dataclass
class SoundStream:
    format: str
    rate: int
    sample_size: int
    channels: int
    samples_per_frame: int
    latency_seek: int = 0


@dataclass
class Swf:
    version: int = 0
    stage: tuple = (0, 0, 0, 0)
    fps: float = 0.0
    frame_count: int = 0
    background: tuple = (0, 0, 0, 255)
    shapes: dict = field(default_factory=dict)
    bitmaps: dict = field(default_factory=dict)
    sprites: dict = field(default_factory=dict)
    fonts: dict = field(default_factory=dict)
    texts: dict = field(default_factory=dict)
    edit_texts: set = field(default_factory=set)
    buttons: set = field(default_factory=set)
    frames: list = field(default_factory=list)   # main timeline control lists
    stream: SoundStream = None
    stream_blocks: list = field(default_factory=list)  # (nsamples, seek, mp3bytes)

    def char_kind(self, cid):
        if cid in self.shapes:
            return "shape"
        if cid in self.sprites:
            return "sprite"
        if cid in self.texts:
            return "text"
        if cid in self.bitmaps:
            return "bitmap"
        if cid in self.edit_texts:
            return "edittext"
        if cid in self.buttons:
            return "button"
        return "unknown"


def _iter_tags(body, pos, end):
    while pos + 2 <= end:
        tc = struct.unpack_from("<H", body, pos)[0]
        tag, ln = tc >> 6, tc & 0x3F
        pos += 2
        if ln == 0x3F:
            ln = struct.unpack_from("<I", body, pos)[0]
            pos += 4
        yield tag, pos, ln
        pos += ln
        if tag == TAG_END:
            return


def parse(path):
    raw = open(path, "rb").read()
    sig = raw[:3]
    version = raw[3]
    if sig == b"CWS":
        body = raw[:8] + zlib.decompress(raw[8:])
    elif sig == b"FWS":
        body = raw
    else:
        raise ValueError("not a SWF: %r" % sig)
    body = body[8:]

    swf = Swf(version=version)
    br = BitReader(body)
    swf.stage = br.rect()
    swf.fps = body[br.pos + 1] + body[br.pos] / 256.0
    swf.frame_count = struct.unpack_from("<H", body, br.pos + 2)[0]
    pos = br.pos + 4

    jpeg_tables = b""
    cur_frame = []
    font_info = {}

    for tag, p, ln in _iter_tags(body, pos, len(body)):
        pl = body[p:p + ln]
        if tag == TAG_SHOW_FRAME:
            swf.frames.append(cur_frame)
            cur_frame = []
        elif tag == TAG_PLACE_OBJECT2:
            cur_frame.append(parse_place_object2(pl))
        elif tag == TAG_PLACE_OBJECT:
            cur_frame.append(parse_place_object1(pl))
        elif tag == TAG_REMOVE_OBJECT2:
            cur_frame.append(Remove(struct.unpack_from("<H", pl)[0]))
        elif tag == TAG_REMOVE_OBJECT:
            cid, d = struct.unpack_from("<HH", pl)
            cur_frame.append(Remove(d, cid))
        elif tag in (TAG_DEFINE_SHAPE, TAG_DEFINE_SHAPE2, TAG_DEFINE_SHAPE3):
            ver = {TAG_DEFINE_SHAPE: 1, TAG_DEFINE_SHAPE2: 2, TAG_DEFINE_SHAPE3: 3}[tag]
            sh = parse_define_shape(pl, ver)
            swf.shapes[sh.id] = sh
        elif tag == TAG_JPEG_TABLES:
            jpeg_tables = pl
        elif tag == TAG_DEFINE_BITS:
            cid = struct.unpack_from("<H", pl)[0]
            data = _strip_swf_jpeg(jpeg_tables)[:-2] + _strip_swf_jpeg(pl[2:])[2:]
            w, h = jpeg_dimensions(data)
            swf.bitmaps[cid] = Bitmap(cid, "jpeg", w, h, jpeg=data)
        elif tag == TAG_DEFINE_BITS_JPEG2:
            cid = struct.unpack_from("<H", pl)[0]
            data = _strip_swf_jpeg(pl[2:])
            w, h = jpeg_dimensions(data)
            swf.bitmaps[cid] = Bitmap(cid, "jpeg", w, h, jpeg=data)
        elif tag in (TAG_DEFINE_BITS_LOSSLESS, TAG_DEFINE_BITS_LOSSLESS2):
            bm = parse_define_bits_lossless(pl, tag)
            swf.bitmaps[bm.id] = bm
        elif tag == TAG_DEFINE_SPRITE:
            cid, fc = struct.unpack_from("<HH", pl)
            sp = Sprite(cid, fc)
            frame = []
            for stag, sp_p, sp_ln in _iter_tags(body, p + 4, p + ln):
                spl = body[sp_p:sp_p + sp_ln]
                if stag == TAG_SHOW_FRAME:
                    sp.frames.append(frame)
                    frame = []
                elif stag == TAG_PLACE_OBJECT2:
                    frame.append(parse_place_object2(spl))
                elif stag == TAG_PLACE_OBJECT:
                    frame.append(parse_place_object1(spl))
                elif stag == TAG_REMOVE_OBJECT2:
                    frame.append(Remove(struct.unpack_from("<H", spl)[0]))
                elif stag == TAG_REMOVE_OBJECT:
                    scid, sd = struct.unpack_from("<HH", spl)
                    frame.append(Remove(sd, scid))
            while len(sp.frames) < fc:
                sp.frames.append([])
            swf.sprites[cid] = sp
        elif tag == TAG_DEFINE_FONT:
            f = parse_define_font(pl)
            swf.fonts[f.id] = f
        elif tag == TAG_DEFINE_FONT2:
            f = parse_define_font2(pl)
            swf.fonts[f.id] = f
        elif tag == TAG_DEFINE_FONT_INFO:
            fid, codes = parse_define_font_info(pl)
            font_info[fid] = codes
        elif tag in (TAG_DEFINE_TEXT, TAG_DEFINE_TEXT2):
            t = parse_define_text(pl, 1 if tag == TAG_DEFINE_TEXT else 2)
            swf.texts[t.id] = t
        elif tag == TAG_DEFINE_EDIT_TEXT:
            swf.edit_texts.add(struct.unpack_from("<H", pl)[0])
        elif tag == TAG_DEFINE_BUTTON2:
            swf.buttons.add(struct.unpack_from("<H", pl)[0])
        elif tag == TAG_SET_BACKGROUND_COLOR:
            swf.background = (pl[0], pl[1], pl[2], 255)
        elif tag in (TAG_SOUND_STREAM_HEAD, TAG_SOUND_STREAM_HEAD2):
            f = pl[1]
            swf.stream = SoundStream(
                SOUND_FORMATS.get(f >> 4, "fmt%d" % (f >> 4)),
                SOUND_RATES[(f >> 2) & 3],
                16 if f & 2 else 8,
                2 if f & 1 else 1,
                struct.unpack_from("<H", pl, 2)[0],
                struct.unpack_from("<h", pl, 4)[0] if len(pl) >= 6 else 0,
            )
        elif tag == TAG_SOUND_STREAM_BLOCK:
            ns, seek = struct.unpack_from("<Hh", pl)
            swf.stream_blocks.append((ns, seek, pl[4:], len(swf.frames)))

    for fid, codes in font_info.items():
        if fid in swf.fonts:
            swf.fonts[fid].codes = codes
    return swf
