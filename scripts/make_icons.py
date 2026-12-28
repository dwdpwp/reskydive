"""Generate Reskydive brand icons (app icon, tray icon) with Pillow.

Usage: uv run --with pillow python scripts/make_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ASSETS.mkdir(exist_ok=True)

SIZE = 2048
MINT = (45, 212, 191, 255)  # #2DD4BF
EMERALD = (16, 185, 129, 255)  # #10B981
GRAPHITE = (17, 19, 21, 255)  # #111315
RIM = (42, 47, 52, 255)


def chevron(cx: float, cy: float, width: float, depth: float) -> list[tuple[float, float]]:
    return [(cx - width / 2, cy), (cx, cy + depth), (cx + width / 2, cy)]


def thick_polyline(draw: ImageDraw.ImageDraw, points: list[tuple[float, float]], color, width: float) -> None:
    radius = width / 2
    for x, y in points:
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        dx, dy = x1 - x0, y1 - y0
        length = (dx * dx + dy * dy) ** 0.5
        nx, ny = -dy / length * radius, dx / length * radius
        draw.polygon(
            [(x0 + nx, y0 + ny), (x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)],
            fill=color,
        )


def draw_mark(draw: ImageDraw.ImageDraw, *, width: float, stroke: float, y_top: float, y_bottom: float, depth: float) -> None:
    thick_polyline(draw, chevron(SIZE / 2, SIZE * y_top, SIZE * width, SIZE * depth), MINT, SIZE * stroke)
    thick_polyline(draw, chevron(SIZE / 2, SIZE * y_bottom, SIZE * width, SIZE * depth), EMERALD, SIZE * stroke)


def app_icon() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = int(SIZE * 0.02)
    radius = int(SIZE * 0.235)
    draw.rounded_rectangle(
        [margin, margin, SIZE - margin, SIZE - margin],
        radius=radius,
        fill=GRAPHITE,
        outline=RIM,
        width=int(SIZE * 0.012),
    )
    draw_mark(draw, width=0.5, stroke=0.105, y_top=0.33, y_bottom=0.5, depth=0.15)
    return img.resize((512, 512), Image.LANCZOS)


def tray_icon() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw_mark(draw, width=0.62, stroke=0.135, y_top=0.31, y_bottom=0.53, depth=0.18)
    return img


icon = app_icon()
icon.save(ASSETS / "icon.png")
icon.save(
    ASSETS / "icon.ico",
    sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)],
)

tray = tray_icon()
tray.resize((32, 32), Image.LANCZOS).save(ASSETS / "tray.png")
tray.resize((64, 64), Image.LANCZOS).save(ASSETS / "tray@2x.png")

print("icons written to", ASSETS)
