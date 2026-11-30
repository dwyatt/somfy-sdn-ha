"""Generate the integration's brand icons (custom_components/somfy_sdn/brand/).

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
        "frame": "#546E7A",
        "screen": "#F5F7F8",
        "panel": "#263238",
        "chevron": "#03A9F4",
        "picture": "#B0BEC5",
    },
    "dark_icon": {
        "frame": "#90A4AE",
        "screen": "#F5F7F8",
        "panel": "#263238",
        "chevron": "#29B6F6",
        "picture": "#B0BEC5",
    },
}


def _chevron(draw: ImageDraw.ImageDraw, cx: float, cy: float, direction: str,
             color: str, s: float) -> None:
    """Inward-pointing chevron centred on (cx, cy)."""
    half, depth, width = 22, 12, 11
    pts = {
        "down": [(cx - half, cy - depth), (cx, cy + depth), (cx + half, cy - depth)],
        "up": [(cx - half, cy + depth), (cx, cy - depth), (cx + half, cy + depth)],
        "right": [(cx - depth, cy - half), (cx + depth, cy), (cx - depth, cy + half)],
        "left": [(cx + depth, cy - half), (cx - depth, cy), (cx + depth, cy + half)],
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
        d.rounded_rectangle((x0 * s, y0 * s, x1 * s, y1 * s),
                            radius=radius * s, fill=color)

    # Screen frame (3:2), full width, vertically centred.
    rect(8, 88, 504, 424, theme["frame"], radius=40)
    # Screen surface.
    rect(32, 112, 480, 400, theme["screen"], radius=18)

    # Projected-picture hint: a play triangle in the visible area.
    tri = [(232, 222), (232, 290), (290, 256)]
    d.polygon([(x * s, y * s) for x, y in tri], fill=theme["picture"])

    # Masking panels on all four edges.
    rect(32, 112, 480, 176, theme["panel"], radius=18)   # top
    rect(32, 336, 480, 400, theme["panel"], radius=18)   # bottom
    rect(32, 112, 120, 400, theme["panel"], radius=18)   # left
    rect(392, 112, 480, 400, theme["panel"], radius=18)  # right
    # Square off the panels' inner corners against the visible screen.
    rect(32, 150, 480, 176, theme["panel"])
    rect(32, 336, 480, 362, theme["panel"])
    rect(94, 112, 120, 400, theme["panel"])
    rect(392, 112, 418, 400, theme["panel"])

    c = theme["chevron"]
    _chevron(d, 256, 144, "down", c, s)
    _chevron(d, 256, 368, "up", c, s)
    _chevron(d, 76, 256, "right", c, s)
    _chevron(d, 436, 256, "left", c, s)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        Path(__file__).resolve().parent.parent / "custom_components" / "somfy_sdn" / "brand"
    )
    out.mkdir(parents=True, exist_ok=True)
    for name, theme in THEMES.items():
        render(theme, 256).save(out / f"{name}.png", optimize=True)
        render(theme, 512).save(out / f"{name}@2x.png", optimize=True)
    print(f"wrote icons to {out}")


if __name__ == "__main__":
    main()
