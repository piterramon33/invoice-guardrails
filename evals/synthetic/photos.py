"""Turns a PDF page into what a phone would take of it: tilted, uneven light, blur and noise.

`photograph` is a careful photo. `hard_photograph` is a bad one that a person can still read.
"""

from __future__ import annotations

import math
from pathlib import Path
from random import Random

import pypdfium2
from PIL import Image, ImageChops, ImageDraw, ImageFilter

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


# --- bad photos ---------------------------------------------------------------------------------

CONDITIONS = ("focus", "motion", "creases", "dark", "perspective")
# In pixels of a page 2600 high, where a digit is about 20 high. Chosen by eye: a person can still
# read every number.
FOCUS_BLUR = 2.3
SHAKE = (8, 5)


def _shaken(photo: Image.Image, dx: int, dy: int, steps: int) -> Image.Image:
    """The average of the photo along the path the hand moved while the shutter was open."""
    result = photo
    for i in range(1, steps):
        moved = ImageChops.offset(photo, round(dx * i / steps), round(dy * i / steps))
        result = Image.blend(result, moved, 1 / (i + 1))
    return result


def _folded(sheet: Image.Image, rng: Random) -> Image.Image:
    """Folded in four and opened again: each part catches the light its own way."""
    width, height = sheet.size
    across, down = (round(side * rng.uniform(0.46, 0.54)) for side in (height, width))
    light = Image.new("L", sheet.size, 255)
    draw = ImageDraw.Draw(light)
    for box in ((0, 0, down, across), (down, 0, width, across)):
        draw.rectangle(box, fill=rng.randint(205, 250))
    for box in ((0, across, down, height), (down, across, width, height)):
        draw.rectangle(box, fill=rng.randint(170, 215))
    fold = max(sheet.size) // 220
    for line in ((0, across, width, across), (down, 0, down, height)):
        draw.line(line, fill=95, width=fold)
    # A few smaller wrinkles that start at a fold.
    for _ in range(7):
        x, y = rng.randint(0, width), across + rng.randint(-height // 3, height // 3)
        end = (x + rng.randint(-width // 4, width // 4), y + rng.randint(-height // 9, height // 9))
        draw.line((x, y, *end), fill=rng.randint(130, 175), width=fold // 2)
    light = light.filter(ImageFilter.GaussianBlur(fold * 0.8))
    creased = ImageChops.multiply(sheet, light.convert("RGB"))
    # The lower half slides a little, so a row of text that crosses the fold is broken but legible.
    lower = creased.crop((0, across, width, height))
    creased.paste(lower, (rng.choice((-1, 1)) * fold // 3, across))
    return creased


def _seen_from_below(photo: Image.Image, table: str, rng: Random) -> Image.Image:
    """Taken from the foot of the page, leaning: the far edge is much smaller."""
    width, height = photo.size
    far, lean = rng.uniform(0.30, 0.36), rng.choice((-1, 1)) * rng.uniform(0.05, 0.09)
    # The corners of the photo, as points of the flat page: the far ones fall outside it.
    corners = (
        ((-far + lean) * width, -0.10 * height),
        ((1 + far + lean) * width, -0.10 * height),
        (width, height),
        (0.0, height),
    )
    # From a rectangle to any four points (Heckbert, 1989).
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = corners
    dx1, dx2, sx = x1 - x2, x3 - x2, x0 - x1 + x2 - x3
    dy1, dy2, sy = y1 - y2, y3 - y2, y0 - y1 + y2 - y3
    scale = dx1 * dy2 - dx2 * dy1
    g, h = (sx * dy2 - dx2 * sy) / scale, (dx1 * sy - sx * dy1) / scale
    matrix = (
        (x1 - x0 + g * x1) / width,
        (x3 - x0 + h * x3) / height,
        x0,
        (y1 - y0 + g * y1) / width,
        (y3 - y0 + h * y3) / height,
        y0,
        g / width,
        h / height,
    )
    return photo.transform(
        photo.size,
        Image.Transform.PERSPECTIVE,
        matrix,
        Image.Resampling.BICUBIC,
        fillcolor=table,
    )


def hard_photograph(pdf: Path, path: Path, rng: Random, condition: str) -> None:
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition: {condition}")
    sheet = _page(pdf)
    if condition == "creases":
        sheet = _folded(sheet, rng)
    margin = max(sheet.size) // 16
    color = rng.choice(("#6b5a48", "#4a4f55", "#8a8478"))
    size = (sheet.width + 2 * margin, sheet.height + 2 * margin)
    photo = Image.new("RGB", size, color)
    photo.paste(sheet, (margin, margin))
    photo = photo.rotate(
        rng.choice((-1, 1)) * rng.uniform(1.5, 3.5), Image.Resampling.BICUBIC, fillcolor=color
    )
    if condition == "perspective":
        photo = _seen_from_below(photo, color, rng)

    photo = photo.filter(ImageFilter.GaussianBlur(FOCUS_BLUR if condition == "focus" else 0.9))
    if condition == "motion":
        photo = _shaken(photo, rng.choice((-1, 1)) * SHAKE[0], SHAKE[1], 7)

    strength = 26
    if condition == "dark":
        # Little light, a yellow lamp on one side, and the grain of a sensor pushed to its limit.
        lamp = Image.linear_gradient("L").rotate(rng.choice((90, 270))).resize(photo.size)
        dim = [photo.point(lambda v, k=k: 14 + v * k // 100) for k in (20, 46)]
        photo = Image.composite(dim[1], dim[0], lamp)
        photo = ImageChops.multiply(photo, Image.new("RGB", photo.size, (255, 226, 176)))
        strength = 46
    photo = ImageChops.add(photo, _noise(rng, photo.size, strength), 1, -strength // 2)
    photo.save(path, quality=68)
