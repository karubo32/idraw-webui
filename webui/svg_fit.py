"""Scale an SVG page to fill the drawable area (minus a margin) before plotting.

Used by app.py (preview / estimate) and plot_job.py, so the animation, the time estimate and
the real plot all use the same geometry.

The output page is the drawable area (limit_x x limit_y mm), turned to match the page: a portrait
page gets a portrait area, so pyaxidraw rotates it onto the machine the same way as an unfitted
page. Only the size changes: the page is scaled uniformly to fit inside the area minus `margin`
on every side, top-left aligned.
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


def fit_text(txt, area_w, area_h, margin):
    """Return (new_svg_text, info) with the page scaled to fill the drawable area minus the margin.

    Only the size changes, never the direction: a portrait page gets a portrait copy of the area
    (area_h x area_w) and pyaxidraw turns it onto the machine exactly as it does without fitting."""
    m = _root(txt)
    tag = m.group(0)
    vx, vy, vw, vh = page_box(tag)
    if vh > vw:                                    # portrait page -> portrait area
        area_w, area_h = min(area_w, area_h), max(area_w, area_h)
    else:
        area_w, area_h = max(area_w, area_h), min(area_w, area_h)
    aw, ah = area_w - 2 * margin, area_h - 2 * margin
    if aw <= 0 or ah <= 0:
        raise ValueError("余白が大きすぎて描ける場所がありません")
    s = min(aw / vw, ah / vh)
    tf = f"translate({margin:g},{margin:g}) scale({s:.6g}) translate({-vx:g},{-vy:g})"
    size = (vw * s, vh * s)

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
    info = {"scale": round(s, 4), "portrait": vh > vw,
            "size_mm": [round(size[0], 1), round(size[1], 1)], "margin_mm": margin}
    return out, info


def fit_file(src, dst, area_w, area_h, margin):
    with open(src, encoding="utf-8", errors="replace") as fh:
        txt = fh.read()
    out, info = fit_text(txt, area_w, area_h, margin)
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write(out)
    return info
