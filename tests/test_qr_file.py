"""Finding ARCA's QR code in real files, and in files made to cause trouble."""

import ast
import io
import json
import socket
from math import ceil
from pathlib import Path

import pypdfium2
import pytest
import zxingcpp
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from invoice_guardrails import qr_file
from invoice_guardrails.qr_file import MAX_PAGES, MAX_PIXELS, read_qr
from tests.test_qr import EXAMPLE, EXAMPLE_CODE, EXAMPLE_LINK, PAYMENT, example, link


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("something tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def picture(text: str, scale: int = 4) -> Image.Image:
    drawn = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode).to_image(scale=scale)
    view = memoryview(drawn)
    height, width = view.shape[:2]
    return Image.frombytes("L", (width, height), view.tobytes())


def page_with(*texts: str) -> Image.Image:
    """A white page with these codes one below the other."""
    page = Image.new("L", (900, 700 * max(1, len(texts))), 255)
    for i, text in enumerate(texts):
        page.paste(picture(text), (60, 60 + 700 * i))
    return page


def saved(image: Image.Image, kind: str = "PNG", **options) -> bytes:
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def pdf(*pages: tuple[str, ...], side: float = 200, size=(595, 842), **options) -> bytes:
    """A PDF with these codes on each page. `side` is the size of a code, in points."""
    out = io.BytesIO()
    canvas = Canvas(out, pagesize=size, **options)
    for texts in pages:
        for i, text in enumerate(texts):
            canvas.drawImage(ImageReader(picture(text)), 40 + i * 260, 60, side, side)
        canvas.showPage()
    canvas.save()
    return out.getvalue()


# --- finding it ---------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP"])
def test_in_an_image(kind):
    assert read_qr(saved(page_with(EXAMPLE_LINK), kind)).code == EXAMPLE_CODE


@pytest.mark.parametrize("mode", ["1", "L", "P", "RGB", "RGBA", "CMYK"])
def test_in_any_colour_mode(mode):
    kind = "JPEG" if mode == "CMYK" else "PNG"
    assert read_qr(saved(page_with(EXAMPLE_LINK).convert(mode), kind)).code == EXAMPLE_CODE


@pytest.mark.parametrize("angle", [90, 180, 270, 7, 45])
def test_sideways_upside_down_or_crooked(angle):
    turned = page_with(EXAMPLE_LINK).rotate(angle, expand=True, fillcolor=255)
    assert read_qr(saved(turned)).code == EXAMPLE_CODE


def test_in_a_pdf():
    assert read_qr(pdf((EXAMPLE_LINK,))).code == EXAMPLE_CODE


def test_a_small_code_gets_a_second_try_with_more_pixels(monkeypatch):
    small = pdf((EXAMPLE_LINK,), side=34)
    assert read_qr(small).code == EXAMPLE_CODE
    monkeypatch.setattr(qr_file, "SCALES", (1,))
    assert read_qr(small).code is None


def test_on_the_last_page():
    assert read_qr(pdf((), (), (EXAMPLE_LINK,))).code == EXAMPLE_CODE


def test_original_duplicate_and_triplicate_have_the_same_code():
    assert read_qr(pdf(*[(EXAMPLE_LINK,)] * 3)).code == EXAMPLE_CODE


def test_two_invoices_in_one_file_go_to_review():
    reading = read_qr(pdf((example(),), (example(nroCmp=95),)))
    assert reading.problem == "the file has 2 different ARCA QR codes"


def test_a_payment_code_is_ignored():
    assert read_qr(pdf((PAYMENT, EXAMPLE_LINK))).code == EXAMPLE_CODE
    alone = read_qr(pdf((PAYMENT,)))
    assert alone.code is None and "no QR code opens ARCA's address" in alone.problem


def test_other_kinds_of_barcode_are_not_looked_for():
    drawn = zxingcpp.create_barcode(EXAMPLE_LINK, zxingcpp.BarcodeFormat.DataMatrix)
    view = memoryview(drawn.to_image(scale=6))
    image = Image.frombytes("L", (view.shape[1], view.shape[0]), view.tobytes())
    assert "no QR code was found" in read_qr(saved(image)).problem


def test_a_code_with_another_address_is_not_arcas():
    text = link(json.dumps(EXAMPLE), "https://sample.invalid/fe/qr/?p=")
    assert "https://sample.invalid/fe/qr" in read_qr(pdf((text,))).problem
    assert read_qr(pdf((text,)), addresses={"https://sample.invalid/fe/qr"}).code == EXAMPLE_CODE


@pytest.mark.parametrize("file", [pdf(()), saved(page_with())], ids=["PDF", "image"])
def test_a_page_without_a_code(file):
    assert read_qr(file).problem == "no QR code was found: it's missing, or it can't be read"


# --- files made to cause trouble ----------------------------------------------------------------

GOOD_PDF, GOOD_JPEG = pdf((EXAMPLE_LINK,)), saved(page_with(EXAMPLE_LINK), "JPEG")


@pytest.mark.parametrize(
    "file",
    [
        b"",
        b"hello",
        b"%PDF-",
        b"%PDF-1.7\n" + b"\x00" * 500,
        GOOD_PDF[:300],
        GOOD_JPEG[:200],
        GOOD_JPEG[: len(GOOD_JPEG) // 2],
        b"\xff\xd8\xff" + b"\x00" * 100,
        b"\x89PNG\r\n\x1a\n" + b"\xff" * 100,
        b"RIFF\x10\x00\x00\x00WEBPVP8 ",
        saved(page_with(EXAMPLE_LINK), "GIF"),
        saved(page_with(EXAMPLE_LINK), "TIFF"),
    ],
)
def test_a_file_that_cannot_be_read_gives_a_reason(file):
    reading = read_qr(file)
    assert reading.code is None and "can't be looked for" in reading.problem


def test_any_cut_or_changed_byte_gives_a_reading_or_a_reason():
    """Whatever comes out, it isn't an exception, and never another invoice's data."""
    for good in (GOOD_PDF, GOOD_JPEG):
        for i in range(0, len(good), max(1, len(good) // 25)):
            for bad in (good[:i], good[:i] + b"\xff\x00" + good[i + 2 :]):
                assert read_qr(bad).code in (None, EXAMPLE_CODE)


def test_a_pdf_with_a_password():
    assert "password" in read_qr(pdf((EXAMPLE_LINK,), encrypt="secret")).problem


def test_a_pdf_with_too_many_pages():
    assert read_qr(pdf(*[()] * (MAX_PAGES - 1), (EXAMPLE_LINK,))).code == EXAMPLE_CODE
    reading = read_qr(pdf(*[()] * MAX_PAGES, (EXAMPLE_LINK,)))
    assert f"{MAX_PAGES + 1} pages" in reading.problem


@pytest.mark.parametrize(
    "size",
    [(14400, 14400), (200000, 200000), (300000, 5), (0.1, 0.1), (30_000_000, 0.01), (0.01, 9e8)],
)
def test_a_page_of_any_size_is_drawn_within_the_limit(size, monkeypatch):
    """Also a sliver: drawing rounds each side up, so its area in points says little."""
    asked = []

    def render(page, scale, **_kwargs):
        asked.append(ceil(page.get_width() * scale) * ceil(page.get_height() * scale))
        raise ValueError("measured, not drawn")

    monkeypatch.setattr(pypdfium2.PdfPage, "render", render)
    assert read_qr(pdf((), size=size)).code is None
    assert all(pixels <= MAX_PIXELS for pixels in asked), asked


@pytest.mark.parametrize("side", [7200, 14000])
def test_a_small_file_that_unpacks_to_a_huge_image(side):
    bomb = saved(Image.new("1", (side, side)))
    assert len(bomb) < 100_000 and side * side > MAX_PIXELS
    assert "can't be looked for" in read_qr(bomb).problem


def test_the_document_is_closed_and_the_next_file_can_be_read():
    for _ in range(3):
        assert read_qr(b"%PDF-1.7 broken").code is None
        assert read_qr(GOOD_PDF).code == EXAMPLE_CODE
    assert not qr_file._pdfium.locked()


def test_the_reader_knows_neither_the_samples_nor_claude():
    tree = ast.parse(Path(qr_file.__file__).read_text("utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert names == {
        "__future__",
        "PIL",
        "collections.abc",
        "invoice_guardrails.qr",
        "io",
        "math",
        "pypdfium2",
        "threading",
        "zxingcpp",
    }
