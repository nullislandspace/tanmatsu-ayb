#!/usr/bin/env python3
"""Shared front half of the AYB pipeline: simulate, then resolve assets.

Both the converter and the reference renderer start from `build_movie()`, so
the PC preview and the device replay are guaranteed to describe the same movie.
"""

import collections

import aybassets as A
import aybsim
import swfparse as S

OUT_SCALE = 1.2                       # stage pixels -> output pixels
OUT_W = OUT_H = 480
TWIPS_TO_OUT = OUT_SCALE / 20.0       # stage twips -> output pixels
STAGE_TO_OUT = S.Matrix.scale(TWIPS_TO_OUT)

# The preloader's replay button; the movie auto-plays instead.
DROP_CHARS = frozenset({181})


class Movie:
    def __init__(self, swf):
        self.swf = swf
        self.assets = []
        self.frames = []              # list of [(zkey, asset_id, matrix, cxform)]
        self.warnings = []


def _scan(swf):
    """First pass: peak on-screen scale per character, and mask relationships."""
    sim = aybsim.Simulator(swf, drop_chars=DROP_CHARS)
    max_scale = collections.defaultdict(float)
    mask_of = {}
    for _ in range(swf.frame_count):
        sim.step()
        dl = sim.draw_list()
        masks = {d.path: d for d in dl if d.is_clip}
        for d in dl:
            if d.is_clip:
                continue
            max_scale[d.char_id] = max(max_scale[d.char_id],
                                       d.matrix.max_scale())
            if d.clip_path is not None:
                m = masks.get(d.clip_path)
                if m is None:
                    continue
                rel = m.matrix.inverse() * d.matrix
                prev = mask_of.get(d.char_id)
                if prev is None:
                    mask_of[d.char_id] = (m.char_id, rel)
                else:
                    p = prev[1]
                    dev = max(abs(rel.a - p.a), abs(rel.b - p.b),
                              abs(rel.c - p.c), abs(rel.d - p.d),
                              abs(rel.tx - p.tx), abs(rel.ty - p.ty))
                    if dev > 1.0:
                        raise ValueError(
                            "mask %d over character %d is not a fixed transform "
                            "(deviation %.2f twips); it cannot be baked into the "
                            "asset" % (m.char_id, d.char_id, dev))
    return max_scale, mask_of


def _mask_arg(swf, mask_of, char_id):
    if char_id not in mask_of:
        return None
    mask_char, rel = mask_of[char_id]
    mask_shape = swf.shapes[mask_char]
    edges = [e for _fi, es in A.shape_regions(mask_shape) for e in es]
    return (("mask", mask_char), edges, rel)


MAX_NESTING = 3          # main timeline + sprite levels (AYB uses 2)


def zkey(path, part_index):
    """Stable z-order key: SWF depth path, then part order within a shape.

    Each nesting level gets a *fixed* 16-bit field.  Accumulating the path
    instead would let a nested object's key outgrow a shallower object's depth,
    sorting sprite contents on top of everything that follows them.
    """
    if len(path) > MAX_NESTING:
        raise ValueError("display path %s is nested deeper than %d levels"
                         % (path, MAX_NESTING))
    k = 0
    for i in range(MAX_NESTING):
        k = (k << 16) | ((path[i] if i < len(path) else 0) & 0xFFFF)
    return (k << 8) | (part_index & 0xFF)


def build_movie(swf, verbose=False):
    """Resolve the whole movie into per-frame absolute draw state."""
    movie = Movie(swf)
    max_scale, mask_of = _scan(swf)
    builder = A.AssetBuilder(swf)

    parts_of = {}
    for cid in sorted(max_scale):
        parts_of[cid] = builder.resolve(
            cid,
            mask=_mask_arg(swf, mask_of, cid),
            target_scale=TWIPS_TO_OUT * max(1.0, max_scale[cid]),
        )
    movie.assets = builder.order
    movie.warnings = list(builder.warnings)

    sim = aybsim.Simulator(swf, drop_chars=DROP_CHARS)
    for _ in range(swf.frame_count):
        sim.step()
        state = []
        for d in sim.draw_list():
            if d.is_clip:
                continue
            for i, (asset, a_mat) in enumerate(parts_of.get(d.char_id, ())):
                state.append((zkey(d.path, i), asset.id,
                              STAGE_TO_OUT * d.matrix * a_mat, d.cxform))
        state.sort(key=lambda s: s[0])
        movie.frames.append(state)
    return movie
