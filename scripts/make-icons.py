#!/usr/bin/env python3
"""Generate Reskydive brand assets (icon.png / icon.ico / tray.png / tray@2x.png).

The design is the approved voice mark: a rounded square with a blue vertical
gradient and five white rounded bars (short, tall, short, tall, short).
Run with any Python that has Pillow (`backend/.venv/Scripts/python.exe`).
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
SIZE = 1024
MARGIN = 44
BODY = SIZE - MARGIN * 2
RADIUS = 210
TOP = (85, 180, 238)      # #55b4ee
BOTTOM = (45, 109, 224)   # #2d6de0
BARS = [
    (246, 409, 32, 206),
    (371, 294, 32, 436),
    (496, 409, 32, 206),
    (621, 294, 32, 436),
    (746, 409, 32, 206),
]


def render(size: int = SIZE) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    # Vertical blue gradient inside the rounded-square mask.
    gradient = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = gradient.load()
    top_y, bottom_y = MARGIN, MARGIN + BODY - 1
    for y in range(top_y, bottom_y + 1):
        t = (y - top_y) / (bottom_y - top_y)
        r = round(TOP[0] + (BOTTOM[0] - TOP[0]) * t)
        g = round(TOP[1] + (BOTTOM[1] - TOP[1]) * t)
        b = round(TOP[2] + (BOTTOM[2] - TOP[2]) * t)
        for x in range(MARGIN, MARGIN + BODY):
            px[x, y] = (r, g, b, 255)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [MARGIN, MARGIN, MARGIN + BODY - 1, MARGIN + BODY - 1], radius=RADIUS, fill=255
    )
    img.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(img)
    for x, y, w, h in BARS:
        draw.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=w // 2, fill=(255, 255, 255, 255))
    if size != SIZE:
        img = img.resize((size, size), Image.LANCZOS)
    return img


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    master = render(SIZE)
    master.resize((512, 512), Image.LANCZOS).save(ASSETS / "icon.png")
    master.save(
        ASSETS / "icon.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    master.resize((32, 32), Image.LANCZOS).save(ASSETS / "tray.png")
    master.resize((64, 64), Image.LANCZOS).save(ASSETS / "tray@2x.png")
    print("wrote assets/icon.png, icon.ico, tray.png, tray@2x.png")


if __name__ == "__main__":
    main()
