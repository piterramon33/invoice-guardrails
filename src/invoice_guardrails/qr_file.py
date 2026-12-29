"""Finds ARCA's QR code in a PDF or a photo.

A decoder does the reading, without Claude and without a network. Whatever goes wrong with the file
comes back as a reason, never as an exception: an invoice whose code can't be read goes to review.
"""

from __future__ import annotations

import io
from collections.abc import Collection
from math import ceil, sqrt
from threading import Lock

import pypdfium2
import zxingcpp
from PIL import Image

from invoice_guardrails.qr import ADDRESSES, QrReading, is_from_arca, read_codes

# An invoice of a few pages, three times over: original, duplicate and triplicate.
MAX_PAGES = 20
# Above what phones take (48 million). A small file can unpack to far more than this.
MAX_PIXELS = 50_000_000
# Pixels per PDF point. 3 reads all the samples, which stop being readable at 1.5. The second try is
# for smaller codes, and only runs if the first finds nothing.
SCALES = (3, 6)
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")  # what the extraction takes

# PDFium can't be used from two threads at once.
_pdfium = Lock()


class _Unusable(Exception):
    """The file can't be looked at."""


def read_qr(file: bytes, *, addresses: Collection[str] = ADDRESSES) -> QrReading:
    """ARCA's code in this file, or why there is none."""
    try:
        if not file.startswith(b"%PDF-"):
            return read_codes(_in_image(file), addresses)
        texts: list[str] = []
        for scale in SCALES:
            texts += _in_pdf(file, scale)
            if any(is_from_arca(text, addresses) for text in texts):
                break
        return read_codes(texts, addresses)
    except _Unusable as error:
        return QrReading(problem=f"the QR code can't be looked for: {error}")


def _decode(image: Image.Image) -> list[str]:
    # Only QR codes: left to look for anything, the decoder "finds" other barcodes in the text.
    # It can also return codes it found and couldn't read, but on the samples that says nothing:
    # it reports some on perfect pages, and none where a stain or a blur hides the real one.
    found = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    return [code.text for code in found]


def _fitting(size: tuple[float, float], scale: float) -> float:
    """This scale, or a smaller one if the page would have too many pixels. It can be any size."""
    width, height = size
    if width * height > 0:
        # A little below the limit, because drawing rounds each side up to a whole pixel.
        scale = min(scale, 0.99 * sqrt(MAX_PIXELS / (width * height)))
    if ceil(width * scale) * ceil(height * scale) > MAX_PIXELS:
        raise _Unusable("the PDF has a page too long to draw")
    return scale


def _in_pdf(file: bytes, scale: float) -> list[str]:
    texts: list[str] = []
    with _pdfium:
        try:
            document = pypdfium2.PdfDocument(file)
        except pypdfium2.PdfiumError as error:
            raise _Unusable("the PDF is damaged, or it has a password") from error
        try:
            if len(document) > MAX_PAGES:
                raise _Unusable(f"the PDF has {len(document)} pages, and the limit is {MAX_PAGES}")
            for page in document:
                bitmap = page.render(scale=_fitting(page.get_size(), scale), grayscale=True)
                texts += _decode(bitmap.to_pil())
                bitmap.close()
                page.close()
        except (pypdfium2.PdfiumError, ValueError, OverflowError, MemoryError) as error:
            raise _Unusable("a page of the PDF can't be drawn") from error
        finally:
            document.close()
    return texts


def _in_image(file: bytes) -> list[str]:
    try:
        # Opening reads the size and nothing else. The pixels are only unpacked by convert().
        with Image.open(io.BytesIO(file), formats=IMAGE_FORMATS) as image:
            width, height = image.size
            pixels = None if width * height > MAX_PIXELS else image.convert("L")
    except Exception as error:
        # Each format fails in its own way, and there is only Pillow in this block.
        raise _Unusable("the image is damaged, too big or of another type") from error
    if pixels is None:
        raise _Unusable(f"the image has {width} x {height} pixels, too many")
    return _decode(pixels)
