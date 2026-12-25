"""Turns a PDF page into what a phone would take of it: tilted, uneven light, blur and noise."""

from __future__ import annotations

import math
from pathlib import Path
from random import Random

import pypdfium2
from PIL import Image, ImageChops, ImageFilter

LONG_SIDE = 2600  # pixels, below what a phone gives but enough for the QR code


def _page(pdf: Path) -> Image.Image:
    document = pypdfium2.PdfDocument(pdf)
    try:
        page = document[0]
        scale = LONG_SIDE / max(page.get_size())
        return page.render(scale=scale).to_pil().convert("RGB")
    finally:
        document.close()


def _noise(rng: Random, size: tuple[int, int], strength: int) -> Image.Image:
    grain = Image.frombytes("L", size, rng.randbytes(size[0] * size[1]))
    return grain.point(lambda v: v * strength // 255).convert("RGB")


def photograph(pdf: Path, path: Path, rng: Random) -> None:
    sheet = _page(pdf)
    margin = max(sheet.size) // 14
    width, height = sheet.width + 2 * margin, sheet.height + 2 * margin
    table = Image.new("RGB", (width, height), rng.choice(("#6b5a48", "#4a4f55", "#8a8478")))
    table.paste(sheet, (margin, margin))

    # Tilt it, and pull each corner a little, as when the phone isn't parallel to the table.
    angle = math.radians(rng.choice((-1, 1)) * rng.uniform(0.8, 2.6))
    pull = margin // 4
    corners = []
    for x, y in ((0, 0), (0, height), (width, height), (width, 0)):
        dx, dy = x - width / 2, y - height / 2
        corners += [
            width / 2 + dx * math.cos(angle) - dy * math.sin(angle) + rng.randint(-pull, pull),
            height / 2 + dx * math.sin(angle) + dy * math.cos(angle) + rng.randint(-pull, pull),
        ]
    photo = table.transform(
        (width, height), Image.Transform.QUAD, corners, Image.Resampling.BICUBIC, fillcolor="#333"
    )

    # A shadow that grows towards one edge.
    shade = Image.linear_gradient("L").rotate(rng.choice((0, 90, 180, 270)))
    dark = photo.point(lambda v: v * 6 // 10)
    photo = Image.composite(dark, photo, shade.resize(photo.size).point(lambda v: v * 7 // 10))

    photo = photo.filter(ImageFilter.GaussianBlur(rng.uniform(0.5, 1.2)))
    strength = rng.randint(14, 34)
    photo = ImageChops.add(photo, _noise(rng, photo.size, strength), 1, -strength // 2)
    photo.save(path, quality=rng.randint(70, 88))
