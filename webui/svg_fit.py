"""Scale an SVG page to fill the drawable area (minus a margin) before plotting.

Used by app.py (preview / estimate) and plot_job.py, so the animation, the time estimate and
the real plot all use the same geometry.

The output page is exactly the drawable area (limit_x x limit_y mm, landscape like the machine),
so pyaxidraw never auto-rotates it. The original page (its viewBox, or its width/height) is
scaled uniformly to fit inside the area minus `margin` on every side, top-left aligned; it is
turned by the chosen angle (fit_rotate), or 90 degrees when that makes it larger if none is chosen.
"""
import re

UNIT_MM = {"mm": 1.0, "cm": 10.0, "in": 25.4, "pt": 25.4 / 72, "pc": 25.4 / 6, "px": 25.4 / 96, "": 25.4 / 96}


def _root(txt):
    m = re.search(r"<svg\b[^>]*>", txt, re.S)
    if not m:
        raise ValueError("SVG のルート要素が見つかりません")
    return m


def _attr(tag, name):
    a = re.search(rf'\s{name}\s*=\s*"([^"]*)"', tag)
    return a.group(1) if a else None


def _len_mm(v):
    a = re.fullmatch(r"\s*([\d.]+)\s*([a-z]*)\s*", v or "")
    if not a or a.group(2) not in UNIT_MM:
        return None
    return float(a.group(1)) * UNIT_MM[a.group(2)]


def page_box(tag):
    """(min_x, min_y, width, height) of the page in user units."""
    vb = _attr(tag, "viewBox")
    if vb:
        p = [float(v) for v in re.split(r"[ ,]+", vb.strip())]
        if len(p) == 4 and p[2] > 0 and p[3] > 0:
            return p
    w, h = _len_mm(_attr(tag, "width")), _len_mm(_attr(tag, "height"))
    if w and h:                                   # no viewBox: user units are px (1/96 in)
        return [0.0, 0.0, w / UNIT_MM["px"], h / UNIT_MM["px"]]
    raise ValueError("SVG のページサイズ（viewBox / width・height）がわかりません")


ROTATIONS = (0, 90, 180, 270)      # clockwise, as seen in the preview


def fit_text(txt, area_w, area_h, margin, rotate=None):
    """Return (new_svg_text, info) with the page fitted into area_w x area_h mm.

    rotate: 0 / 90 / 180 / 270 degrees clockwise. None = turn 90 only when that draws larger."""
    m = _root(txt)
    tag = m.group(0)
    vx, vy, vw, vh = page_box(tag)
    aw, ah = area_w - 2 * margin, area_h - 2 * margin
    if aw <= 0 or ah <= 0:
        raise ValueError("余白が大きすぎて描ける場所がありません")
    if rotate is None:
        rotate = 90 if min(aw / vh, ah / vw) > min(aw / vw, ah / vh) * 1.001 else 0
    rotate = int(rotate) % 360
    if rotate not in ROTATIONS:
        raise ValueError("向きは 0 / 90 / 180 / 270 度のどれかです")
    rw, rh = (vh, vw) if rotate in (90, 270) else (vw, vh)     # page size after turning
    s = min(aw / rw, ah / rh)
    turn = {0: "", 90: f"translate({vh:g},0) rotate(90) ", 180: f"translate({vw:g},{vh:g}) rotate(180) ",
            270: f"translate(0,{vw:g}) rotate(270) "}[rotate]
    tf = f"translate({margin:g},{margin:g}) scale({s:.6g}) {turn}translate({-vx:g},{-vy:g})"
    size = (rw * s, rh * s)
    rotated = rotate != 0

    new_tag = tag
    for name in ("width", "height", "viewBox", "preserveAspectRatio"):
        new_tag = re.sub(rf'\s{name}\s*=\s*"[^"]*"', "", new_tag)
    new_tag = re.sub(r"\s*/?>$", "", new_tag)
    new_tag += f' width="{area_w:g}mm" height="{area_h:g}mm" viewBox="0 0 {area_w:g} {area_h:g}">'

    end = txt.rfind("</svg>")
    if end < 0:
        raise ValueError("SVG が閉じていません")
    inner = txt[m.end():end]
    # pyaxidraw's resume record must stay a direct child of the root
    inner = re.sub(r"<(?:svg:)?plotdata\b[^>]*/>", "", inner)
    out = txt[:m.start()] + new_tag + f'<g id="fit-to-area" transform="{tf}">' + inner + "</g></svg>" + txt[end + 6:]
    info = {"scale": round(s, 4), "rotated": rotated, "rotate": rotate,
            "size_mm": [round(size[0], 1), round(size[1], 1)], "margin_mm": margin}
    return out, info


def fit_file(src, dst, area_w, area_h, margin, rotate=None):
    with open(src, encoding="utf-8", errors="replace") as fh:
        txt = fh.read()
    out, info = fit_text(txt, area_w, area_h, margin, rotate)
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write(out)
    return info
