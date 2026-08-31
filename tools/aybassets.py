#!/usr/bin/env python3
"""Resolve AYB's SWF characters into flat, device-ready drawing assets.

A *part* is the atomic thing the device draws: one pixel source plus an affine
matrix placing it in the character's coordinate space.  Everything the SWF
expresses through shape outlines, fill matrices, palettes, masks and glyph
records is collapsed here, so the runtime only ever blits parts.
"""

import collections
import struct

import numpy as np

import raster
import swfparse as S

# Asset payload types (mirrored by the firmware).
A_JPEG = 0        # JPEG bytes, hardware-decoded on device
A_RGBA = 1        # raw RGBA8888 rows, zlib'd (ROM tinfl inflates it)

MAX_RASTER = 1024        # cap on a generated raster's largest dimension


class Asset:
    __slots__ = ("key", "id", "type", "width", "height", "payload", "alpha",
                 "origin")

    def __init__(self, key, type_, width, height, payload,
                 alpha=None, origin=""):
        self.key = key
        self.id = -1
        self.type = type_
        self.width = width
        self.height = height
        self.payload = payload
        self.alpha = alpha            # optional uint8 (H, W) coverage plane
        self.origin = origin

    def __repr__(self):
        return "Asset(%s %s %dx%d payload=%dB alpha=%s)" % (
            self.origin, ("jpeg", "rgba")[self.type], self.width,
            self.height, len(self.payload), self.alpha is not None)


def _reversed_edge(e):
    """Same edge walked the other way, so its fill lands on the right."""
    return S.Edge(e.x1, e.y1, e.x0, e.y0, e.cx, e.cy,
                  fill0=e.fill1, fill1=e.fill0, line=e.line)


def shape_regions(shape):
    """Group a shape's edges by fill style index, oriented consistently.

    A SWF edge names the fill on each side: fill1 to its right, fill0 to its
    left.  Winding only works once every edge of a region is walked with that
    region's fill on the same side, so fill0 edges are reversed here.  Getting
    this wrong silently fills in holes -- shape 166's window is the only place
    in AYB where fill0 is used, and it is what the closing text shows through.
    """
    g = collections.defaultdict(list)
    for e in shape.edges:
        if e.fill1:
            g[e.fill1].append(e)
        if e.fill0:
            g[e.fill0].append(_reversed_edge(e))
    return sorted(g.items())


def _rect_of(edges):
    xs = {e.x0 for e in edges} | {e.x1 for e in edges}
    ys = {e.y0 for e in edges} | {e.y1 for e in edges}
    if len(xs) != 2 or len(ys) != 2:
        return None
    if any(e.cx is not None for e in edges) or len(edges) != 4:
        return None
    if not all(abs(e.x0 - e.x1) < 1e-9 or abs(e.y0 - e.y1) < 1e-9 for e in edges):
        return None
    x0, x1 = sorted(xs)
    y0, y1 = sorted(ys)
    return (x0, y0, x1, y1)


def _rectilinear_rects(edges):
    """Decompose an axis-aligned rectilinear region into disjoint rectangles.

    Solid regions in AYB are mattes (a border with a rectangular window), which
    a raster would represent with megabytes of constant-colour pixels.  Cutting
    them into rectangles instead is exact and costs a handful of 1x1 parts.
    Returns None if any edge is curved or diagonal.
    """
    for e in edges:
        if e.cx is not None:
            return None
        if abs(e.x0 - e.x1) > 1e-9 and abs(e.y0 - e.y1) > 1e-9:
            return None
    verticals = [e for e in edges if abs(e.x0 - e.x1) <= 1e-9 and e.y0 != e.y1]
    if not verticals:
        return None
    ys = sorted({e.y0 for e in edges} | {e.y1 for e in edges})
    bands = []
    for lo, hi in zip(ys, ys[1:]):
        if hi - lo <= 0:
            continue
        mid = (lo + hi) / 2.0
        crossings = []
        for e in verticals:
            if min(e.y0, e.y1) < mid < max(e.y0, e.y1):
                crossings.append((e.x0, 1 if e.y1 > e.y0 else -1))
        crossings.sort()
        spans = []
        wind = 0
        start = None
        for x, d in crossings:
            was_inside = wind != 0
            wind += d
            if not was_inside and wind != 0:
                start = x
            elif was_inside and wind == 0 and start is not None:
                if x > start:
                    spans.append((start, x))
                start = None
        bands.append((lo, hi, spans))

    # Merge vertically adjacent bands that share an identical span set.
    rects = []
    for lo, hi, spans in bands:
        for x0, x1 in spans:
            for r in rects:
                if r[1] == lo and r[0] == x0 and r[2] == x1:
                    r[1] = hi
                    break
            else:
                rects.append([x0, lo, x1, hi])
    return [(r[0], r[1], r[2], r[3]) for r in rects] or None


def _covers_bitmap(edges, fill, bitmap, tol=1.5):
    """True if the region outline is exactly the bitmap's full rectangle
    (possibly under a rotated fill matrix)."""
    if len(edges) != 4 or any(e.cx is not None for e in edges):
        return False
    try:
        inv = fill.matrix.inverse()
    except ValueError:
        return False
    pts = []
    for e in edges:
        pts.append(inv.apply(e.x0, e.y0))
        pts.append(inv.apply(e.x1, e.y1))
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if len({round(x, 1) for x in xs}) != 2 or len({round(y, 1) for y in ys}) != 2:
        return False
    return (abs(min(xs)) < tol and abs(max(xs) - bitmap.width) < tol
            and abs(min(ys)) < tol and abs(max(ys) - bitmap.height) < tol)


class AssetBuilder:
    def __init__(self, swf, verbose=False):
        self.swf = swf
        self.assets = {}          # key -> Asset
        self.order = []
        self.warnings = []
        self.verbose = verbose

    def _add(self, asset):
        if asset.key not in self.assets:
            asset.id = len(self.order)
            self.assets[asset.key] = asset
            self.order.append(asset)
        return self.assets[asset.key]

    # ------------------------------------------------------------- sources

    def bitmap_asset(self, bitmap_id, mask=None):
        """Pixel source for a SWF bitmap, optionally with a baked-in mask.

        `mask` is (mask_key, uint8 coverage plane in this bitmap's pixel space).
        """
        mask_key = mask[0] if mask else None
        key = ("bmp", bitmap_id, mask_key)
        if key in self.assets:
            return self.assets[key]
        bm = self.swf.bitmaps[bitmap_id]
        alpha = mask[1] if mask else None
        if bm.kind == "jpeg":
            a = Asset(key, A_JPEG, bm.width, bm.height, bm.jpeg, alpha=alpha,
                      origin="bitmap %d" % bitmap_id)
        else:
            px = np.frombuffer(bm.pixels, dtype=np.uint8).reshape(
                bm.height, bm.width, 4)
            a = self._rgba(key, px, alpha, "bitmap %d" % bitmap_id)
        return self._add(a)

    @staticmethod
    def _rgba(key, rgba, alpha, origin):
        h, w = rgba.shape[:2]
        return Asset(key, A_RGBA, w, h, rgba.tobytes(), alpha=alpha,
                     origin=origin)

    def solid_asset(self, color):
        """A solid colour as a 1x1 texture, stretched by the part matrix."""
        key = ("solid", color)
        if key in self.assets:
            return self.assets[key]
        px = np.array([[list(color)]], dtype=np.uint8)
        return self._add(self._rgba(key, px, None, "solid %s" % (color,)))

    def polygon_asset(self, shape_id, fill_index, edges, color, target_scale):
        """Rasterise a non-rectangular solid region into its own texture."""
        key = ("poly", shape_id, fill_index)
        if key in self.assets:
            return self.assets[key]
        xs = []
        ys = []
        for e in edges:
            xs += [e.x0, e.x1]
            ys += [e.y0, e.y1]
            if e.cx is not None:
                xs.append(e.cx)
                ys.append(e.cy)
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        s = target_scale
        w = max(1, min(MAX_RASTER, int(round((x1 - x0) * s))))
        h = max(1, min(MAX_RASTER, int(round((y1 - y0) * s))))
        sx = w / (x1 - x0)
        sy = h / (y1 - y0)
        to_px = S.Matrix(sx, 0, 0, sy, -x0 * sx, -y0 * sy)
        cov = raster.rasterize_edges(edges, to_px, w, h)
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[..., 0] = color[0]
        rgba[..., 1] = color[1]
        rgba[..., 2] = color[2]
        rgba[..., 3] = (cov.astype(np.uint16) * color[3] // 255).astype(np.uint8)
        a = self._rgba(key, rgba, None,
                       "shape %d fill %d" % (shape_id, fill_index))
        a.origin += " poly"
        self._add(a)
        # asset pixel space -> shape twips
        a_mat = S.Matrix(1.0 / sx, 0, 0, 1.0 / sy, x0, y0)
        return a, a_mat

    # ---------------------------------------------------------------- text

    def text_asset(self, text_id, target_scale):
        key = ("text", text_id)
        if key in self.assets:
            return self.assets[key], self._text_matrix[text_id]
        t = self.swf.texts[text_id]
        x0, x1, y0, y1 = t.bounds
        if x1 <= x0 or y1 <= y0:
            self.warnings.append("text %d has an empty bounds rect" % text_id)
            x1, y1 = x0 + 20, y0 + 20
        s = target_scale
        w = max(1, min(MAX_RASTER, int(round((x1 - x0) * s))))
        h = max(1, min(MAX_RASTER, int(round((y1 - y0) * s))))
        sx = w / (x1 - x0)
        sy = h / (y1 - y0)
        char_to_px = S.Matrix(sx, 0, 0, sy, -x0 * sx, -y0 * sy)

        acc = np.zeros((h, w, 4), dtype=np.float32)
        for run in t.runs:
            font = self.swf.fonts.get(run.font_id)
            if font is None:
                self.warnings.append(
                    "text %d references missing font %s" % (text_id, run.font_id))
                continue
            pen = run.x
            scale = run.height / font.scale
            for gi, adv in run.glyphs:
                if 0 <= gi < len(font.glyphs):
                    edges = font.glyphs[gi]
                    if edges:
                        g2c = t.matrix * S.Matrix(scale, 0, 0, scale, pen, run.y)
                        cov = raster.rasterize_edges(edges, char_to_px * g2c, w, h)
                        self._blend_into(acc, cov, run.color)
                pen += adv
        out = np.zeros((h, w, 4), dtype=np.uint8)
        a = acc[..., 3]
        nz = a > 1e-6
        for c in range(3):
            # acc holds premultiplied colour and alpha both on a 0..255 scale,
            # so recovering straight colour needs the alpha *fraction*.
            ch = np.zeros((h, w), dtype=np.float32)
            ch[nz] = acc[..., c][nz] * 255.0 / a[nz]
            out[..., c] = np.clip(ch, 0, 255).astype(np.uint8)
        out[..., 3] = np.clip(a, 0, 255).astype(np.uint8)
        asset = self._rgba(key, out, None, "text %d" % text_id)
        self._add(asset)
        a_mat = S.Matrix(1.0 / sx, 0, 0, 1.0 / sy, x0, y0)
        self._text_matrix[text_id] = a_mat
        return asset, a_mat

    _text_matrix = {}

    @staticmethod
    def _blend_into(acc, cov, color):
        """Source-over one glyph's coverage, keeping colour premultiplied."""
        a = cov.astype(np.float32)
        keep = 1.0 - a / 255.0
        for c in range(3):
            acc[..., c] = acc[..., c] * keep + a * (color[c] / 255.0)
        acc[..., 3] = acc[..., 3] * keep + a * (color[3] / 255.0)

    # --------------------------------------------------------- resolution

    def _outline_alpha(self, edges, fill, bitmap):
        """Coverage of a bitmap region's outline, in that bitmap's pixel space.

        Returns None when the outline is exactly the bitmap rectangle, which is
        the case for every drawn region in AYB and lets the JPEG go through
        untouched.
        """
        if _covers_bitmap(edges, fill, bitmap):
            return None
        return raster.rasterize_edges(edges, fill.matrix.inverse(),
                                      bitmap.width, bitmap.height)

    @staticmethod
    def _mask_alpha(mask, part_matrix, width, height):
        """Rasterise a clip shape into a part's own pixel space.

        `mask` is (key, edges, rel) where `rel` maps the masked character's
        coordinate space into the mask character's space.  That relationship is
        constant over time for every mask in AYB, which is what makes baking
        the mask into the asset valid.
        """
        _key, edges, rel = mask
        to_px = (rel * part_matrix).inverse()
        return raster.rasterize_edges(edges, to_px, width, height)

    @staticmethod
    def _combine(a, b):
        if a is None:
            return b
        if b is None:
            return a
        return ((a.astype(np.uint16) * b.astype(np.uint16) + 127) // 255
                ).astype(np.uint8)

    def resolve(self, char_id, mask=None, target_scale=0.06):
        """Resolve a character into drawable parts.

        Returns a list of (Asset, matrix) in z-order, where the matrix maps the
        asset's pixel space into the character's coordinate space (twips).
        """
        if char_id in self.swf.texts:
            asset, a_mat = self.text_asset(char_id, target_scale)
            return [(asset, a_mat)]
        shape = self.swf.shapes.get(char_id)
        if shape is None:
            self.warnings.append("character %d is not drawable (%s)"
                                 % (char_id, self.swf.char_kind(char_id)))
            return []
        parts = []
        for fi, edges in shape_regions(shape):
            fill = shape.fills[fi - 1]
            if fill.is_bitmap:
                bm = self.swf.bitmaps.get(fill.bitmap_id)
                if bm is None:
                    self.warnings.append(
                        "shape %d fill %d references undefined bitmap %d"
                        % (char_id, fi, fill.bitmap_id))
                    continue
                alpha = self._outline_alpha(edges, fill, bm)
                if mask is not None:
                    alpha = self._combine(
                        alpha, self._mask_alpha(mask, fill.matrix,
                                                bm.width, bm.height))
                asset = self.bitmap_asset(
                    fill.bitmap_id,
                    mask=((mask[0] if mask else None, id(alpha)), alpha)
                    if alpha is not None else None)
                parts.append((asset, fill.matrix))
            elif fill.type == S.FILL_SOLID:
                rect = _rect_of(edges)
                if rect is not None:
                    x0, y0, x1, y1 = rect
                    asset = self.solid_asset(fill.color)
                    a_mat = S.Matrix(x1 - x0, 0, 0, y1 - y0, x0, y0)
                    if mask is not None:
                        self.warnings.append(
                            "shape %d: masked solid rect is not bakeable" % char_id)
                    parts.append((asset, a_mat))
                    continue
                tiles = _rectilinear_rects(edges)
                if tiles is not None:
                    asset = self.solid_asset(fill.color)
                    for x0, y0, x1, y1 in tiles:
                        parts.append((asset,
                                      S.Matrix(x1 - x0, 0, 0, y1 - y0, x0, y0)))
                else:
                    asset, a_mat = self.polygon_asset(
                        char_id, fi, edges, fill.color, target_scale)
                    parts.append((asset, a_mat))
            else:
                self.warnings.append(
                    "shape %d fill %d: unsupported fill type 0x%02x"
                    % (char_id, fi, fill.type))
        return parts
