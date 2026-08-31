#!/usr/bin/env python3
"""Anti-aliased nonzero-winding polygon rasterizer for SWF shape outlines.

Produces the alpha planes for shape regions whose outline is not a plain
axis-aligned rectangle over the bitmap.
"""

import numpy as np

SUBSAMPLES = 16         # vertical sub-scanlines per pixel row


def flatten_edges(edges, transform, tolerance=0.2):
    """Transform shape edges into raster space and flatten quadratic curves.

    `transform` maps (x, y) in the edge coordinate system to raster pixels.
    Returns an (N, 4) float array of directed segments [x0, y0, x1, y1].
    """
    segs = []
    for e in edges:
        x0, y0 = transform.apply(e.x0, e.y0)
        x1, y1 = transform.apply(e.x1, e.y1)
        if e.cx is None:
            segs.append((x0, y0, x1, y1))
            continue
        cx, cy = transform.apply(e.cx, e.cy)
        # Subdivision count from the control-polygon deviation.
        dev = abs(x0 - 2 * cx + x1) + abs(y0 - 2 * cy + y1)
        n = max(2, min(64, int((dev / max(tolerance, 1e-6)) ** 0.5) + 1))
        px, py = x0, y0
        for i in range(1, n + 1):
            t = i / n
            mt = 1.0 - t
            qx = mt * mt * x0 + 2 * mt * t * cx + t * t * x1
            qy = mt * mt * y0 + 2 * mt * t * cy + t * t * y1
            segs.append((px, py, qx, qy))
            px, py = qx, qy
    if not segs:
        return np.zeros((0, 4), dtype=np.float64)
    return np.asarray(segs, dtype=np.float64)


def rasterize(segs, width, height, subsamples=SUBSAMPLES):
    """Scanline fill with the nonzero winding rule.  Returns uint8 (H, W)."""
    acc = np.zeros((height, width), dtype=np.float32)
    if len(segs) == 0:
        return acc.astype(np.uint8)

    x0, y0, x1, y1 = segs[:, 0], segs[:, 1], segs[:, 2], segs[:, 3]
    keep = y0 != y1
    if not keep.any():
        return acc.astype(np.uint8)
    x0, y0, x1, y1 = x0[keep], y0[keep], x1[keep], y1[keep]

    direction = np.where(y1 > y0, 1, -1).astype(np.int32)
    ylo = np.minimum(y0, y1)
    yhi = np.maximum(y0, y1)

    ss = subsamples
    nrows = height * ss
    # Sub-scanline j samples at y = (j + 0.5) / ss.
    jlo = np.ceil(ylo * ss - 0.5).astype(np.int64)
    jhi = np.ceil(yhi * ss - 0.5).astype(np.int64)
    np.clip(jlo, 0, nrows, out=jlo)
    np.clip(jhi, 0, nrows, out=jhi)
    counts = jhi - jlo
    valid = counts > 0
    if not valid.any():
        return acc.astype(np.uint8)
    x0, y0, x1, y1 = x0[valid], y0[valid], x1[valid], y1[valid]
    direction, jlo, counts = direction[valid], jlo[valid], counts[valid]

    total = int(counts.sum())
    # Expand every edge into one crossing per sub-scanline it spans.
    edge_idx = np.repeat(np.arange(len(counts)), counts)
    offset = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    J = jlo[edge_idx] + offset
    yc = (J + 0.5) / ss
    ex0, ey0 = x0[edge_idx], y0[edge_idx]
    X = ex0 + (yc - ey0) * (x1[edge_idx] - ex0) / (y1[edge_idx] - ey0)
    D = direction[edge_idx]

    order = np.lexsort((X, J))
    J, X, D = J[order], X[order], D[order]

    # Running winding number.  Each sub-scanline's crossings sum to zero for
    # closed paths, so a global cumulative sum restarts correctly per row;
    # rebase explicitly so open paths degrade gracefully instead of smearing.
    w = np.cumsum(D)
    starts = np.flatnonzero(np.r_[True, J[1:] != J[:-1]])
    rebase = np.repeat(np.r_[0, w[starts[1:] - 1]], np.diff(np.r_[starts, len(w)]))
    w = w - rebase

    inside = (w != 0)
    inside[-1] = False
    same_row = np.r_[J[1:] == J[:-1], False]
    span = inside & same_row
    idx = np.flatnonzero(span)
    if len(idx) == 0:
        return acc.astype(np.uint8)

    rows = (J[idx] // ss).astype(np.int64)
    xa = np.clip(X[idx], 0.0, float(width))
    xb = np.clip(X[idx + 1], 0.0, float(width))
    good = xb > xa
    rows, xa, xb = rows[good], xa[good], xb[good]

    inv = 1.0 / ss
    for r, a, b in zip(rows.tolist(), xa.tolist(), xb.tolist()):
        ia = int(a)
        ib = int(b)
        if ib >= width:
            ib = width - 1
        if ia == ib:
            acc[r, ia] += (b - a) * inv
        else:
            acc[r, ia] += (ia + 1 - a) * inv
            if ib > ia + 1:
                acc[r, ia + 1:ib] += inv
            acc[r, ib] += (b - ib) * inv

    np.clip(acc, 0.0, 1.0, out=acc)
    return (acc * 255.0 + 0.5).astype(np.uint8)


def rasterize_edges(edges, transform, width, height, tolerance=0.2):
    return rasterize(flatten_edges(edges, transform, tolerance), width, height)
