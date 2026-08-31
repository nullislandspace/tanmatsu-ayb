#!/usr/bin/env python3
"""Generate the launcher icons for AYB.

Original artwork: blocky "AYB" initials on a dark CRT-style panel, using the
orange from the movie's own palette.  Drawn per size from pixel matrices rather
than downscaled from one image, so every size stays crisp at its own
resolution.

    tools/make_icons.py -o metadata
"""

import argparse
import os

from PIL import Image, ImageDraw

BG = (14, 12, 18)
ORANGE = (255, 102, 0)          # the movie's own orange
ORANGE_DIM = (150, 58, 0)
GLOW = (255, 160, 60)

# 3x5 and 5x7 pixel matrices for the three letters we need.
FONT_3x5 = {
    "A": [".#.", "#.#", "###", "#.#", "#.#"],
    "Y": ["#.#", "#.#", ".#.", ".#.", ".#."],
    "B": ["##.", "#.#", "##.", "#.#", "##."],
}
FONT_5x7 = {
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "Y": ["#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."],
    "B": ["####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."],
}


def draw_text(img, font, text, scale, x0, y0, colour, spacing):
    d = ImageDraw.Draw(img)
    gw = len(font[text[0]][0])
    x = x0
    for ch in text:
        rows = font[ch]
        for ry, row in enumerate(rows):
            for rx, c in enumerate(row):
                if c == "#":
                    d.rectangle([x + rx * scale, y0 + ry * scale,
                                 x + (rx + 1) * scale - 1, y0 + (ry + 1) * scale - 1],
                                fill=colour)
        x += gw * scale + spacing


def text_width(font, text, scale, spacing):
    gw = len(font[text[0]][0])
    return len(text) * gw * scale + (len(text) - 1) * spacing


def make_icon(size):
    img = Image.new("RGBA", (size, size), BG + (255,))
    d = ImageDraw.Draw(img)

    if size >= 64:
        font, scale, spacing = FONT_5x7, 3, 3
        border = 3
    elif size >= 32:
        font, scale, spacing = FONT_3x5, 2, 2
        border = 2
    else:
        font, scale, spacing = FONT_3x5, 1, 1
        border = 1

    # Panel border, brighter at the corners like an arcade bezel.
    d.rectangle([0, 0, size - 1, size - 1], outline=ORANGE_DIM, width=border)

    rows = len(next(iter(font.values())))
    w = text_width(font, "AYB", scale, spacing)
    h = rows * scale
    x0 = (size - w) // 2
    y0 = (size - h) // 2

    if size >= 64:
        # A soft glow pass under the letters.
        draw_text(img, font, "AYB", scale, x0 - 1, y0, ORANGE_DIM, spacing)
        draw_text(img, font, "AYB", scale, x0 + 1, y0, ORANGE_DIM, spacing)
        draw_text(img, font, "AYB", scale, x0, y0 - 1, ORANGE_DIM, spacing)
        draw_text(img, font, "AYB", scale, x0, y0 + 1, ORANGE_DIM, spacing)

    draw_text(img, font, "AYB", scale, x0, y0, ORANGE, spacing)

    if size >= 64:
        # Highlight the top row of each glyph, and add CRT scanlines.
        px = img.load()
        for y in range(border + 1, size - border - 1, 3):
            for x in range(border + 1, size - border - 1):
                r, g, b, a = px[x, y]
                px[x, y] = (int(r * 0.78), int(g * 0.78), int(b * 0.78), a)
        d.line([border + 1, border + 1, size - border - 2, border + 1], fill=GLOW)
    return img


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--outdir", default="metadata")
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)
    for size in (16, 32, 64):
        path = os.path.join(args.outdir, "icon%d.png" % size)
        make_icon(size).save(path)
        print("wrote %s (%dx%d)" % (path, size, size))


if __name__ == "__main__":
    main()
