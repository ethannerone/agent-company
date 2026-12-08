"""Design files: a worker writes an SVG, code checks it and renders the print-ready PNG.

The SVG is the master (vector, so it re-renders at any size); the PNG is what gets uploaded to the
print provider. Rendering uses resvg with only the bundled OFL fonts (assets/fonts), so a design
looks the same on every machine and every font is cleared for commercial use.
"""
from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path

FONT_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
FONTS = ("Pacifico", "Dancing Script", "Playfair Display", "Montserrat", "Bebas Neue", "Caveat")
GENERIC = {"serif", "sans-serif", "cursive", "fantasy", "monospace"}
BANNED_TAGS = {"script", "image", "foreignObject", "iframe", "audio", "video"}


@dataclass(frozen=True)
class Spec:
    width: int
    height: int
    label: str
    source: str        # where the size comes from; "" = not verified yet
    transparent: bool  # tees print only the ink, so no background fill
    embroidered: bool = False  # thread, not ink: solid colours only, no gradients


SPECS = {
    # The print area Printify's API reports for the owner's mug (Ceramic Mug blueprint 478, provider 99, 11oz
    # variant 65216, placeholder "front"), read 2026-12-01. The first designs used 2700x1100 from Printify's
    # general size guide (mission #413), which is wider than this provider's area.
    # Transparent since 2026-12-03 (owner): the print area doesn't reach all the way round the mug, so a coloured
    # background leaves a white sliver by the handle. Ink only on the white mug has no seam.
    "mug": Spec(2475, 1155, "11oz white mug wraparound, 300 DPI",
                "https://api.printify.com/v1/catalog/blueprints/478/print_providers/99/variants.json", transparent=True),
    # Front print area of the Gildan 5000 tee (blueprint 6) and Gildan 18000 sweatshirt (blueprint 49) at most
    # providers (Stakes Manufacturing, Textildruck Europa, Stacked Commerce), read 2026-12-01. Other providers are
    # a little smaller; Printify scales a transparent PNG to fit.
    "tee": Spec(4500, 5100, "tee or sweatshirt front print, 15 x 17 in at 300 DPI",
                "https://api.printify.com/v1/catalog/blueprints/6/print_providers/52/variants.json", transparent=True),
    # Embroidered dad hat front (blueprint 1729, providers Printful and Printify Choice), read 2026-12-01.
    "hat": Spec(1650, 600, "embroidered hat front, 5.5 x 2 in",
                "https://api.printify.com/v1/catalog/blueprints/1729/print_providers/99/variants.json",
                transparent=True, embroidered=True),
    # Coloured 11oz mug (owner 2026-12-04): Traditional Ceramic Mug, blueprint 10725, provider 99 (Printify Choice),
    # 11 solid body colours, read from the catalog API 2026-12-04. The mug itself is coloured, so there's no white
    # sliver: ink only, and the ink must stand out on the chosen mug colour(s) (`contrast_problem`).
    "mug_color": Spec(4725, 1725, "11oz coloured mug wraparound (the mug body is the colour)",
                      "https://api.printify.com/v1/catalog/blueprints/10725/print_providers/99/variants.json",
                      transparent=True),
    # Shop logo / Etsy shop icon (owner 2026-12-03: name and logo change). Square, any background; never sent to
    # Printify. Size not checked against Etsy's guide yet; a square scales down cleanly.
    "logo": Spec(1500, 1500, "square shop logo / Etsy shop icon", "", transparent=False),
}


# Body colours of the coloured mug (variant names from Printify's catalog). Hex values are approximate (the API
# gives names only); they are used only to check that the ink contrasts with the mug.
MUG_COLORS = {"Almond": "#EFDECD", "Black": "#1A1A1A", "Wedgewood Blue": "#5B7FA6", "Burgundy": "#7A1F33",
              "Bright Yellow": "#FFD500", "Purple": "#5B2C83", "Cobalt": "#0047AB", "Forest Green": "#1F5130",
              "Navy Blue": "#1F2A44", "Red": "#C8102E", "Orange": "#F57C00"}
NAMED = {"white": "#FFFFFF", "black": "#000000"}


def _hex(c: str) -> str | None:
    c = (c or "").strip().lower()
    c = NAMED.get(c, c)
    if re.fullmatch(r"#[0-9a-f]{3}", c):
        c = "#" + "".join(ch * 2 for ch in c[1:])
    return c.upper() if re.fullmatch(r"#[0-9a-f]{6}", c) else None


def _lum(h: str) -> float:
    def ch(i):
        v = int(h[i:i + 2], 16) / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(1) + 0.7152 * ch(3) + 0.0722 * ch(5)


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #RRGGBB colours (1 = same, 21 = black on white)."""
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _paint(el: ET.Element, prop: str) -> str | None:
    m = re.search(rf"(?:^|;)\s*{prop}\s*:\s*([^;]+)", el.get("style", ""))
    return (m.group(1) if m else el.get(prop))


def contrast_problem(svg: str, mug_colors: list[str]) -> str | None:
    """Why the ink won't show on one of the chosen mug colours, or None. Text needs a contrast of 3 (readable);
    any other colour under 1.5 would all but vanish into the mug."""
    if not mug_colors:
        return f"name the mug colour(s) this design is for in mug_colors, from: {', '.join(MUG_COLORS)}"
    bad = [c for c in mug_colors if c not in MUG_COLORS]
    if bad:
        return f"unknown mug colour(s) {bad}; use: {', '.join(MUG_COLORS)}"
    problems: list[str] = []

    def flag(what: str, raw: str | None, need: float):
        if h := _hex(raw or ""):
            problems.extend(f"{what} {h} on the {n} mug" for n in mug_colors if contrast(h, MUG_COLORS[n]) < need)

    def walk(el: ET.Element, fill: str):
        tag = _local(el.tag)
        own = _paint(el, "fill")
        fill = own or fill                       # fill is inherited; SVG's default is black
        if tag in ("text", "tspan", "textPath"):
            if (el.text or "").strip() or any((c.tail or "").strip() for c in el):
                flag("text", fill, 3.0)          # letters drawn in this element's own fill
        elif own:
            flag("fill", own, 1.5)
        flag("stroke", _paint(el, "stroke"), 1.5)
        if tag == "stop":
            flag("gradient stop", _paint(el, "stop-color"), 1.5)
        for child in el:
            walk(child, fill)

    walk(ET.fromstring(svg), "#000000")
    if problems:
        uniq = list(dict.fromkeys(problems))
        return ("the ink doesn't stand out on the mug colour (" + "; ".join(uniq[:4]) + "). Use ink that contrasts "
                "with every chosen colour, e.g. light ink on dark mugs, dark ink on Almond or Bright Yellow, or pick "
                "different mug colours.")
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _font_families(el: ET.Element) -> list[str]:
    vals = [el.get("font-family", "")]
    vals += re.findall(r"font-family\s*:\s*([^;\"}]+)", el.get("style", ""))
    if _local(el.tag) == "style":
        vals += re.findall(r"font-family\s*:\s*([^;\"}]+)", el.text or "")
    return [f.strip().strip("'\"") for v in vals for f in v.split(",") if f.strip()]


def check(svg: str, product: str) -> str | None:
    """Why this SVG can't be used, or None. Safe to call on untrusted model output."""
    spec = SPECS.get(product)
    if spec is None:
        return f"unknown product {product!r}; use one of {sorted(SPECS)}"
    if re.search(r"<!(DOCTYPE|ENTITY)", svg, re.I):
        return "no DOCTYPE or ENTITY declarations"
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as e:
        return f"not valid XML: {e}"
    if _local(root.tag) != "svg":
        return "the root element must be <svg>"
    try:
        _, _, w, h = (float(x) for x in (root.get("viewBox") or "").replace(",", " ").split())
    except ValueError:
        return 'the <svg> needs viewBox="0 0 W H"'
    if w <= 0 or h <= 0 or abs((w / h) / (spec.width / spec.height) - 1) > 0.01:
        return f"viewBox must have the print area's shape, {spec.width}:{spec.height} (e.g. 0 0 {spec.width} {spec.height})"
    if spec.transparent and background(svg):
        return "transparent background: remove the full-canvas background shape; only the ink prints"
    for el in root.iter():
        tag = _local(el.tag)
        if spec.embroidered and tag in ("linearGradient", "radialGradient", "filter"):
            return f"<{tag}> can't be embroidered: use a few solid colours"
        if tag in BANNED_TAGS:
            return f"<{tag}> is not allowed: draw everything with shapes, paths and text"
        for k, v in el.attrib.items():
            if _local(k) == "href" and not v.startswith("#"):
                return "links may only point inside the file (href=\"#id\")"
            if _local(k).startswith("on"):
                return "event attributes are not allowed"
        css = (el.text or "") if tag == "style" else el.get("style", "")
        if "@import" in css or re.search(r"url\(\s*['\"]?(?!#)", css):
            return "no external resources in CSS"
        for fam in _font_families(el):
            if fam not in FONTS and fam.lower() not in GENERIC:
                return f"font {fam!r} is not available; use only: {', '.join(FONTS)}"
    return None


def background(svg: str) -> str | None:
    """The solid colour of the first shape covering the whole canvas, as #RRGGBB, or None (e.g. a transparent
    tee). The owner matches the mug's own colour to it in the print provider for a seamless look."""
    root = ET.fromstring(svg)
    try:
        _, _, w, h = (float(x) for x in (root.get("viewBox") or "").replace(",", " ").split())
    except ValueError:
        return None
    for el in root.iter():
        if _local(el.tag) != "rect":
            continue
        try:
            full = (float(el.get("x", 0)) <= 0 and float(el.get("y", 0)) <= 0
                    and float(el.get("width", "0").rstrip("%") or 0) >= w and float(el.get("height", "0").rstrip("%") or 0) >= h)
        except ValueError:
            full = el.get("width") == "100%" and el.get("height") == "100%"
        if el.get("width") == "100%" and el.get("height") == "100%":
            full = True
        fill = (el.get("fill") or "").strip()
        if full and re.fullmatch(r"#[0-9a-fA-F]{6}", fill):
            return fill.upper()
        if full and re.fullmatch(r"#[0-9a-fA-F]{3}", fill):
            return "#" + "".join(c * 2 for c in fill[1:]).upper()
    return None


def rgb(hex_color: str) -> str:
    return ", ".join(str(int(hex_color[i:i + 2], 16)) for i in (1, 3, 5))


def words(text: str) -> list[str]:
    return re.findall(r"[\w']+", (text or "").lower())


def text_of(svg: str) -> str:
    """All text drawn in the SVG, lower-case words joined by spaces (tspans split words anywhere)."""
    return " ".join(words(" ".join(ET.fromstring(svg).itertext())))


def render(svg: str, product: str) -> bytes:
    """The print-ready PNG at the product's print size. Raises ValueError if it comes out blank."""
    import resvg_py

    spec = SPECS[product]
    png = bytes(resvg_py.svg_to_bytes(svg_string=svg, width=spec.width, height=spec.height,
                                      skip_system_fonts=True, font_dirs=[str(FONT_DIR)]))
    if not _has_ink(png):
        raise ValueError("the design rendered blank (nothing visible)")
    return png


def preview(svg: str, product: str, width: int = 1200, on: str | None = None) -> bytes:
    """A small PNG for a reviewer to look at (the full print file is too big to send to a model). `on` paints a
    background colour behind the ink, e.g. the coloured mug's body, so light ink is visible."""
    import resvg_py

    spec = SPECS[product]
    if on:
        svg = re.sub(r"(<svg\b[^>]*>)", rf'\1<rect width="100%" height="100%" fill="{on}"/>', svg, count=1)
    return bytes(resvg_py.svg_to_bytes(svg_string=svg, width=width, height=round(width * spec.height / spec.width),
                                       skip_system_fonts=True, font_dirs=[str(FONT_DIR)]))


def _has_ink(png: bytes) -> bool:
    """True if any pixel is not fully transparent black. resvg writes 8-bit RGBA; filtered rows of an
    all-zero image are all zero whatever the filter, so any non-zero data byte means something is drawn."""
    i, data, width = 8, b"", 0
    while i < len(png):
        n, kind = struct.unpack(">I4s", png[i:i + 8])
        if kind == b"IHDR":
            width = struct.unpack(">I", png[i + 8:i + 12])[0]
        elif kind == b"IDAT":
            data += png[i + 8:i + 8 + n]
        i += 12 + n
    raw = zlib.decompress(data)
    stride = width * 4 + 1
    filters = sum(1 for k in range(0, len(raw), stride) if raw[k])   # non-zero filter-type bytes, one per row
    return len(raw.translate(None, b"\0")) > filters


def prompt_for(product: str, mug_colors: list[str] | None = None) -> str:
    spec = SPECS[product]
    if product == "mug_color":
        return (f"Canvas: {spec.label}. Use viewBox=\"0 0 {spec.width} {spec.height}\". Keep important content at "
                f"least 5% in from every edge. The mug is {', '.join(mug_colors or []) or 'a solid colour'}: no "
                "background shape, the mug colour shows through; only the ink prints. Every colour must stand out on "
                "each of those mug colours (code checks the contrast): light ink on dark mugs, dark ink on light ones.\n"
                f"Fonts available (use only these, one weight each): {', '.join(FONTS)}.\nAllowed: shapes, paths, "
                "gradients, text. Not allowed: images, scripts, external links or fonts.")
    bg = ("Transparent background: no full-size background shape; only the ink prints on the item"
          + (" (a white mug: use dark or saturated colours, never white or pale text)." if product == "mug" else ".")
          if spec.transparent else "A background colour is fine; the whole area prints.")
    if spec.embroidered:
        bg += (" This is embroidered in thread: at most 4 solid colours, no gradients or shadows, bold shapes, "
               "short text in thick letters (no letter strokes thinner than about 2% of the canvas height).")
    return (f"Canvas: {spec.label}. Use viewBox=\"0 0 {spec.width} {spec.height}\". Keep important content at least "
            f"5% in from every edge. {bg}\nFonts available (use only these, one weight each; get emphasis from size, "
            f"colour or stroke): {', '.join(FONTS)}.\nAllowed: shapes, paths, gradients, text. Not allowed: images, "
            "scripts, external links or fonts.")
