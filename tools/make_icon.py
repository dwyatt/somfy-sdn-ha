"""Generate the integration's brand icons (custom_components/somfy_sdn_rs485/brand/).

Three roller shades lowered to different heights, each headrail wired up to a shared bus line:
motorized shades on one SDN (RS485) bus. Deliberately generic: no Somfy logo or brand marks.

Home Assistant 2026.3+ loads icon.png / dark_icon.png (and @2x variants)
from a custom integration's brand/ folder.

Dev-only dependency: Pillow (pip install pillow).

    python tools/make_icon.py [output_dir]
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

SS = 4  # supersampling factor for anti-aliasing
UNIT = 512  # design grid; all coordinates below are in this space

THEMES = {
    "icon": {
        "rail": "#546E7A",
        "fabric": "#263238",
        "bar": "#546E7A",
        "bus": "#03A9F4",
        "chevron": "#03A9F4",
    },
    "dark_icon": {
        "rail": "#90A4AE",
        "fabric": "#37474F",
        "bar": "#90A4AE",
        "bus": "#29B6F6",
        "chevron": "#29B6F6",
    },
}

# (left, right, fabric bottom) for each shade
SHADES = [(24, 160, 392), (188, 324, 300), (352, 488, 456)]
BUS_Y = 52
RAIL_TOP, RAIL_BOTTOM = 112, 160


def _chevron(draw: ImageDraw.ImageDraw, cx: float, cy: float, direction: str, color: str, s: float) -> None:
    half, depth, width = 24, 13, 12
    pts = {
        "down": [(cx - half, cy - depth), (cx, cy + depth), (cx + half, cy - depth)],
        "up": [(cx - half, cy + depth), (cx, cy - depth), (cx + half, cy + depth)],
    }[direction]
    scaled = [(x * s, y * s) for x, y in pts]
    draw.line(scaled, fill=color, width=round(width * s), joint="curve")
    r = width * s / 2
    for x, y in (scaled[0], scaled[-1]):
        draw.ellipse((x - r, y - r, x + r, y + r), fill=color)


def render(theme: dict[str, str], size: int) -> Image.Image:
    big = size * SS
    s = big / UNIT
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def rect(x0, y0, x1, y1, color, radius=0):
        d.rounded_rectangle((x0 * s, y0 * s, x1 * s, y1 * s), radius=radius * s, fill=color)

    def circle(cx, cy, r, color):
        d.ellipse(((cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s), fill=color)

    # Bus line along the top, with a node above each shade wired down to its headrail (the motor).
    rect(24, BUS_Y - 9, 488, BUS_Y + 9, theme["bus"], radius=9)
    for x0, x1, _bottom in SHADES:
        cx = (x0 + x1) / 2
        rect(cx - 7, BUS_Y, cx + 7, RAIL_TOP + 4, theme["bus"], radius=6)
        circle(cx, BUS_Y, 22, theme["bus"])

    for x0, x1, bottom in SHADES:
        # Fabric hanging from the headrail, then the bottom bar.
        rect(x0 + 10, RAIL_BOTTOM - 10, x1 - 10, bottom, theme["fabric"], radius=6)
        rect(x0 + 4, bottom - 18, x1 - 4, bottom + 6, theme["bar"], radius=10)
        # Headrail (roller tube housing).
        rect(x0, RAIL_TOP, x1, RAIL_BOTTOM, theme["rail"], radius=22)

    # Up/down chevrons on the middle shade.
    x0, x1, bottom = SHADES[1]
    cx = (x0 + x1) / 2
    _chevron(d, cx, 200, "up", theme["chevron"], s)
    _chevron(d, cx, 250, "down", theme["chevron"], s)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        Path(__file__).resolve().parent.parent / "custom_components" / "somfy_sdn_rs485" / "brand"
    )
    out.mkdir(parents=True, exist_ok=True)
    for name, theme in THEMES.items():
        render(theme, 256).save(out / f"{name}.png", optimize=True)
        render(theme, 512).save(out / f"{name}@2x.png", optimize=True)
    print(f"wrote icons to {out}")


if __name__ == "__main__":
    main()
