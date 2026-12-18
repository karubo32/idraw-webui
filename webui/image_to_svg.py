"""Convert a raster image (PNG/JPG/...) into a plottable SVG made only of lines.

A pen plotter can't print pixels, so the image is turned black/white and then:
  outline : potrace traces the outlines of the dark shapes (good for logos, line art)
  hatch   : dark areas are shaded with parallel lines (good for filled shapes / photos)
  both    : outline + hatch

Units are millimetres. The drawing is placed at (offset_x, offset_y) from the page's top-left
corner. With `area` (the drawable area, mm) the page is that area turned to match the drawing:
a portrait drawing gets a portrait page, which pyaxidraw turns onto the machine exactly like the
"fit to the drawable area" option does at plot time.

Usage: python image_to_svg.py IN.png OUT.svg [--mode outline] [--threshold 128] ...
Prints one JSON line with stats.
"""
import argparse
import json
import sys

import numpy as np
import potrace
from PIL import Image, ImageOps


ROTATIONS = {0: None, 90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
             270: Image.Transpose.ROTATE_90}       # clockwise degrees -> PIL transpose


def load_mask(path, threshold, invert, max_px, rotate=0):
    im = ImageOps.exif_transpose(Image.open(path))
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)               # transparent -> white paper
        im = bg
    if ROTATIONS.get(int(rotate) % 360):
        im = im.transpose(ROTATIONS[int(rotate) % 360])
    g = im.convert("L")
    scale = min(1.0, max_px / max(g.size))
    if scale < 1.0:
        g = g.resize((max(1, round(g.width * scale)), max(1, round(g.height * scale))), Image.LANCZOS)
    mask = np.asarray(g) < threshold         # True = dark = ink
    if invert:
        mask = ~mask
    return mask


def _xy(p):
    return (p.x, p.y) if hasattr(p, "x") else (p[0], p[1])


def outline_paths(mask, mm_per_px, ox, oy, turd):
    bm = potrace.Bitmap(~mask)              # potracer inverts its input (True = paper)
    plist = bm.trace(turdsize=turd, alphamax=1.0, opticurve=True, opttolerance=0.2)

    def f(p):
        x, y = _xy(p)
        return f"{ox + x * mm_per_px:.3f},{oy + y * mm_per_px:.3f}"

    paths = []
    for curve in plist:
        d = [f"M{f(curve.start_point)}"]
        for seg in curve.segments:
            if seg.is_corner:
                d.append(f"L{f(seg.c)}L{f(seg.end_point)}")
            else:
                d.append(f"C{f(seg.c1)} {f(seg.c2)} {f(seg.end_point)}")
        d.append("Z")
        paths.append("".join(d))
    return paths


def hatch_paths(mask, mm_per_px, ox, oy, spacing_mm, min_len_mm=0.5):
    h, w = mask.shape
    step_px = max(spacing_mm / mm_per_px, 0.5)
    paths = []
    y = step_px / 2
    row_no = 0
    while y < h:
        row = mask[min(int(y), h - 1)]
        padded = np.concatenate(([False], row, [False]))
        edges = np.flatnonzero(padded[1:] != padded[:-1])
        runs = list(zip(edges[0::2], edges[1::2]))       # [start, end) in px
        if row_no % 2:                                    # serpentine: less pen-up travel
            runs = [(b, a) for a, b in reversed(runs)]
        ymm = oy + y * mm_per_px
        for a, b in runs:
            x0, x1 = ox + a * mm_per_px, ox + b * mm_per_px
            if abs(x1 - x0) >= min_len_mm:
                paths.append(f"M{x0:.3f},{ymm:.3f}H{x1:.3f}")
        y += step_px
        row_no += 1
    return paths


MAX_PX = 1000          # same resolution for the live preview and the final file


def convert(src, mode="outline", threshold=128, invert=False, width_mm=150.0,
            offset_x=10.0, offset_y=10.0, spacing=1.0, max_px=MAX_PX, turd=4, rotate=0, area=None):
    """Return (svg_text, info, mask). Used by the CLI below and by the web UI's live preview.
    rotate: 0/90/180/270 degrees clockwise, applied before everything else."""
    mask = load_mask(src, int(threshold), bool(invert), int(max_px), rotate)
    h_px, w_px = mask.shape
    mm_per_px = width_mm / w_px
    w_mm, h_mm = width_mm, h_px * mm_per_px

    paths = []
    if mode in ("outline", "both"):
        paths += outline_paths(mask, mm_per_px, offset_x, offset_y, turd)
    if mode in ("hatch", "both"):
        paths += hatch_paths(mask, mm_per_px, offset_x, offset_y, spacing)

    portrait = h_mm > w_mm
    page_w = offset_x + w_mm + 1
    page_h = offset_y + h_mm + 1
    area_mm = None
    if area:                            # page = drawable area, portrait for a portrait drawing
        s_, l_ = sorted(float(v) for v in area)
        area_mm = [s_, l_] if portrait else [l_, s_]
        page_w, page_h = max(page_w, area_mm[0]), max(page_h, area_mm[1])
    if portrait:
        page_h = max(page_h, page_w + 0.01)    # keep it portrait so pyaxidraw turns it
    else:
        page_w = max(page_w, page_h)

    body = "\n".join(f'  <path d="{d}"/>' for d in paths)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{page_w:.3f}mm" height="{page_h:.3f}mm" '
        f'viewBox="0 0 {page_w:.3f} {page_h:.3f}">\n'
        f'<g fill="none" stroke="#000" stroke-width="0.3" stroke-linecap="round" stroke-linejoin="round">\n'
        f"{body}\n</g>\n</svg>\n"
    )
    info = {"paths": len(paths), "width_mm": round(w_mm, 1), "height_mm": round(h_mm, 1),
            "page_mm": [round(page_w, 2), round(page_h, 2)], "portrait": portrait, "area_mm": area_mm,
            "bbox_mm": [round(offset_x, 2), round(offset_y, 2), round(offset_x + w_mm, 2), round(offset_y + h_mm, 2)],
            "ink_ratio": round(float(mask.mean()), 3), "px": [w_px, h_px]}
    return svg, info, mask


def mask_png(mask):
    """Black/white image of what counts as ink, as PNG bytes (for the preview)."""
    import io
    im = Image.fromarray(np.where(mask, 0, 255).astype(np.uint8), "L")
    buf = io.BytesIO()
    im.convert("1").save(buf, "PNG", optimize=True)
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--mode", choices=["outline", "hatch", "both"], default="outline")
    ap.add_argument("--threshold", type=int, default=128)
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--width-mm", type=float, default=150.0)
    ap.add_argument("--offset-x", type=float, default=10.0)
    ap.add_argument("--offset-y", type=float, default=10.0)
    ap.add_argument("--spacing", type=float, default=1.0, help="hatch line spacing (mm)")
    ap.add_argument("--max-px", type=int, default=MAX_PX)
    ap.add_argument("--turd", type=int, default=4, help="ignore specks smaller than this (px)")
    ap.add_argument("--rotate", type=int, default=0, choices=[0, 90, 180, 270], help="clockwise degrees")
    ap.add_argument("--area", type=float, nargs=2, metavar=("X_MM", "Y_MM"), help="drawable area")
    a = ap.parse_args()

    svg, info, _ = convert(a.src, a.mode, a.threshold, a.invert, a.width_mm,
                           a.offset_x, a.offset_y, a.spacing, a.max_px, a.turd, a.rotate, a.area)
    with open(a.dst, "w", encoding="utf-8") as fh:
        fh.write(svg)
    print(json.dumps(info))
    if not info["paths"]:
        print("warning: nothing to draw (try another threshold or invert)", file=sys.stderr)


if __name__ == "__main__":
    main()
