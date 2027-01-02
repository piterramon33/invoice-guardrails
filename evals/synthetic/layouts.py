"""Three invoice layouts, drawn as PDF.

- `classic`: boxes and a big letter in the middle, like the invoices ARCA's own site makes.
- `modern`: a coloured header, like a commercial billing program.
- `ticket`: an 80 mm roll, like a shop's till.

Every page is stamped as a sample at the top, at the foot and next to the QR code, so no crop of it
passes as a real invoice.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from evals.synthetic.content import ADDRESSES, STARTED
from evals.synthetic.printing import (
    LABELS,
    MONOTRIBUTO_CREDIT,
    STAMP,
    SYMBOLS,
    TITLES,
    Style,
    printed,
    total_rows,
)
from invoice_guardrails.models import Invoice

BLACK, GREY, RED = HexColor("#000000"), HexColor("#555555"), HexColor("#c00000")
BLUE, PALE = HexColor("#1f4e79"), HexColor("#e8eef5")


class _Page:
    """A canvas measured from the top left corner, in points."""

    def __init__(self, path: Path, size: tuple[float, float]) -> None:
        self.width, self.height = size
        # invariant: no creation date or random id in the file, so a rerun gives the same bytes.
        self.canvas = Canvas(str(path), pagesize=size, invariant=1)
        self.canvas.setTitle(STAMP)
        self.taken: list[tuple[float, float, float, float, str]] = []

    def text(
        self,
        x: float,
        y: float,
        text: str,
        size: float = 8.5,
        *,
        bold: bool = False,
        align: str = "left",
        color: object = BLACK,
    ) -> None:
        font = "Helvetica-Bold" if bold else "Helvetica"
        width = stringWidth(text, font, size)
        x -= {"left": 0, "right": width, "center": width / 2}[align]
        if x < 0 or x + width > self.width + 0.5 or not 0 < y < self.height:
            raise ValueError(f"doesn't fit on the page: {text!r}")
        # Nothing may be written over anything else: the answer has to be readable on the page.
        area = (x, y - size * 0.72, x + width, y)
        for left, top, right, bottom, other in self.taken:
            if area[0] < right and left < area[2] and area[1] < bottom and top < area[3]:
                raise ValueError(f"{text!r} is written over {other!r}")
        self.taken.append((*area, text))
        self.canvas.setFont(font, size)
        self.canvas.setFillColor(color)
        self.canvas.drawString(x, self.height - y, text)

    def box(self, x: float, y: float, width: float, height: float, fill: object = None) -> None:
        self.canvas.setStrokeColor(BLACK if fill is None else fill)
        self.canvas.setLineWidth(0.7)
        if fill is not None:
            self.canvas.setFillColor(fill)
        self.canvas.rect(x, self.height - y - height, width, height, fill=int(fill is not None))

    def rule(self, x: float, y: float, width: float) -> None:
        self.canvas.setStrokeColor(GREY)
        self.canvas.setLineWidth(0.5)
        self.canvas.line(x, self.height - y, x + width, self.height - y)

    def stamp(self, x: float, y: float, size: float) -> None:
        self.text(x, y, STAMP, size, bold=True, align="center", color=RED)

    def qr(self, x: float, y: float, side: float, url: str, stained: bool) -> None:
        code = QrCodeWidget(url, barLevel="L", barWidth=side, barHeight=side)
        drawing = Drawing(side, side)
        drawing.add(code)
        renderPDF.draw(drawing, self.canvas, x, self.height - y - side)
        if stained:
            # Far more than the error correction can recover, whichever decoder reads it.
            self.canvas.setFillColor(HexColor("#5b4636"))
            self.canvas.setStrokeColor(HexColor("#5b4636"))
            bottom = self.height - y - side
            self.canvas.ellipse(
                x + side * 0.1, bottom + side * 0.1, x + side * 1.05, bottom + side * 0.95, fill=1
            )

    def save(self) -> None:
        self.canvas.showPage()
        self.canvas.save()


def _extras(inv: Invoice) -> dict[str, str]:
    """Numbers and dates that every invoice prints and the schema doesn't want."""
    return {
        "address": ADDRESSES.get(inv.issuer.cuit, "Calle Inventada 1, Ciudad Ejemplo"),
        "gross_income": f"901-{inv.issuer.cuit[4:10]}-{inv.number % 10}",
        "started": STARTED[inv.number % len(STARTED)],
        "terms": ("Contado", "Cuenta corriente", "Transferencia")[inv.number % 3],
    }


def _period(text: dict[str, str]) -> str:
    return f"{LABELS['service_from']}: {text['service_from']} al {text['service_to']}"


def _columns(inv: Invoice) -> tuple[bool, bool]:
    """Whether any line shows a VAT rate, and whether any has a discount."""
    return any(i.vat_rate is not None for i in inv.items), any(i.discount for i in inv.items)


def _rate(text: dict[str, str], i: int) -> str:
    return text.get(f"items.{i}.vat_rate", "Exento")


def _foot(page: _Page, inv: Invoice, text: dict[str, str], y: float, qr: str | None, stained: bool):
    """The A4 foot: legends, QR code, stamp and authorization."""
    if inv.monotributo_credit_legend:
        for i, line in enumerate(MONOTRIBUTO_CREDIT):
            page.text(30, y + i * 10, line, 8)
    for i, name in enumerate(
        n for n in ("transparency_legend", "contained_vat", "contained_indirect_taxes") if n in text
    ):
        page.text(30, y + i * 11, text[name], 8, bold=name == "transparency_legend")
    if qr:
        page.qr(30, 705, 32 * mm, qr, stained)
    page.stamp(230, 735, 11)
    page.text(565, 735, text["authorization_code"], 9.5, bold=True, align="right")
    if "authorization_expiry" in text:
        line = f"{LABELS['authorization_expiry']}: {text['authorization_expiry']}"
        page.text(565, 751, line, 9.5, bold=True, align="right")
    page.stamp(page.width / 2, 822, 13)


def _table(page: _Page, inv: Invoice, text: dict[str, str], y: float, header: object) -> float:
    """The A4 table of line items. Returns where it ends."""
    with_rate, with_discount = _columns(inv)
    right = {"quantity": 330, "unit_price": 405, "amount": 560}
    if with_discount:
        right["discount"] = 465
    if with_rate:
        right["vat_rate"] = 500
    names = {
        "quantity": "Cantidad",
        "unit_price": "Precio Unit.",
        "discount": "Imp. Bonif.",
        "vat_rate": "IVA",
        "amount": "Importe",
    }
    page.box(30, y, 535, 16, header)
    color = BLACK if header == PALE else HexColor("#ffffff")
    page.text(36, y + 11, "Código", 8, bold=True, color=color)
    page.text(80, y + 11, "Producto / Servicio", 8, bold=True, color=color)
    for column, x in right.items():
        page.text(x, y + 11, names[column], 8, bold=True, align="right", color=color)
    y += 28
    for i, item in enumerate(inv.items):
        page.text(36, y, f"P{(i * 7 + inv.number) % 900 + 100}", 8, color=GREY)
        page.text(80, y, item.description)
        for column, x in right.items():
            value = _rate(text, i) if column == "vat_rate" else text.get(f"items.{i}.{column}")
            page.text(x, y, value or "0,00", align="right")
        y += 15
    return y


def _classic(page: _Page, inv: Invoice, text: dict[str, str], qr: str | None, stained: bool):
    extra, symbol = _extras(inv), SYMBOLS[inv.currency]
    page.stamp(page.width / 2, 22, 13)
    page.box(30, 30, 535, 18)
    page.text(page.width / 2, 43, "ORIGINAL", 11, bold=True, align="center")
    page.box(30, 48, 535, 112)
    page.box(277, 48, 42, 40)
    page.text(298, 72, text["letter"], 24, bold=True, align="center")
    page.text(298, 84, text["document_code"], 7, bold=True, align="center")

    page.text(38, 72, text["issuer.name"], 13, bold=True)
    page.text(38, 108, f"Domicilio Comercial: {extra['address']}", 8)
    page.text(38, 146, f"Condición frente al IVA: {text['issuer.vat_status']}")
    title = TITLES[inv.document_code]
    page.text(330, 72, title, 8 if len(title) > 24 else 15, bold=True)
    page.text(330, 92, text["number"], 9, bold=True)
    page.text(330, 106, f"Fecha de Emisión: {text['issue_date']}", 9, bold=True)
    page.text(330, 122, f"CUIT: {text['issuer.cuit']}")
    page.text(330, 135, f"Ingresos Brutos: {extra['gross_income']}")
    page.text(330, 148, f"Fecha de Inicio de Actividades: {extra['started']}")

    y = 166
    if "service_from" in text:
        page.box(30, y, 535, 16)
        page.text(38, y + 11, _period(text))
        y += 20
    page.box(30, y, 535, 50)
    if "recipient.document_number" in text:
        page.text(38, y + 14, text["recipient.document_number"])
    if "recipient.name" in text:
        page.text(200, y + 14, f"Apellido y Nombre / Razón Social: {text['recipient.name']}")
    if "recipient.vat_status" in text:
        page.text(38, y + 28, f"Condición frente al IVA: {text['recipient.vat_status']}")
    page.text(330, y + 28, f"Condición de venta: {extra['terms']}")
    page.text(38, y + 42, f"Moneda: {text['currency']}")
    if "exchange_rate" in text:
        page.text(330, y + 42, f"{LABELS['exchange_rate']}: {text['exchange_rate']}")

    _table(page, inv, text, y + 58, PALE)
    rows = total_rows(inv, text)
    y = 640 - 14 * len(rows)
    page.box(30, y - 14, 535, 14 * len(rows) + 32)
    for label, amount in rows:
        page.text(460, y, label, 9, bold=True, align="right")
        page.text(558, y, f"{symbol} {amount}", 9, align="right")
        y += 14
    page.text(460, y + 4, "Importe Total:", 11, bold=True, align="right")
    page.text(558, y + 4, f"{symbol} {text['total']}", 11, bold=True, align="right")
    _foot(page, inv, text, 674, qr, stained)


def _modern(page: _Page, inv: Invoice, text: dict[str, str], qr: str | None, stained: bool):
    extra, symbol, white = _extras(inv), SYMBOLS[inv.currency], HexColor("#ffffff")
    page.stamp(page.width / 2, 20, 13)
    page.box(0, 28, page.width, 74, BLUE)
    page.text(30, 60, text["issuer.name"], 17, bold=True, color=white)
    page.text(30, 78, extra["address"], 8, color=white)
    line = f"CUIT {text['issuer.cuit']}  |  {text['issuer.vat_status']}"
    page.text(30, 91, line, 8, color=white)
    title = f"{TITLES[inv.document_code]} {text['letter']}"
    page.text(565, 56, title, 10 if len(title) > 24 else 17, bold=True, align="right", color=white)
    page.text(565, 74, text["number"], 12, bold=True, align="right", color=white)
    page.text(565, 90, text["document_code"], 8, align="right", color=white)

    page.text(30, 122, "FACTURAR A", 7.5, bold=True, color=BLUE)
    y = 136
    for name in ("recipient.name", "recipient.document_number", "recipient.vat_status"):
        if name in text:
            page.text(30, y, text[name], 9, bold=name == "recipient.name")
            y += 13
    details = [f"Fecha: {text['issue_date']}", f"Condición de venta: {extra['terms']}"]
    details.append(f"Moneda: {text['currency']}")
    if "exchange_rate" in text:
        details.append(f"{LABELS['exchange_rate']}: {text['exchange_rate']}")
    if "service_from" in text:
        details.append(_period(text))
    for i, detail in enumerate(details):
        page.text(565, 122 + i * 13, detail, 9, bold=i == 0, align="right")

    y = _table(page, inv, text, 192, BLUE) + 4
    page.rule(30, y - 8, 535)
    y = max(y + 10, 380)
    for label, amount in total_rows(inv, text):
        page.text(450, y, label, 9, align="right", color=GREY)
        page.text(560, y, f"{symbol} {amount}", 9, align="right")
        y += 15
    page.box(330, y - 4, 235, 24, BLUE)
    page.text(340, y + 12, "TOTAL", 12, bold=True, color=white)
    page.text(560, y + 12, f"{symbol} {text['total']}", 12, bold=True, align="right", color=white)
    page.text(
        30, 806, f"IIBB {extra['gross_income']}  Inicio act. {extra['started']}", 7, color=GREY
    )
    _foot(page, inv, text, 672, qr, stained)


TICKET_WIDTH = 80 * mm


def _ticket_height(inv: Invoice, text: dict[str, str]) -> float:
    lines = 24 + 2 * len(inv.items) + sum(1 for i in inv.items if i.discount)
    lines += len(total_rows(inv, text)) + 4 * inv.monotributo_credit_legend
    return lines * 11 + 45 * mm + 40


def _ticket(page: _Page, inv: Invoice, text: dict[str, str], qr: str | None, stained: bool):
    extra, symbol = _extras(inv), SYMBOLS[inv.currency]
    left, right, middle = 10, page.width - 10, page.width / 2
    y = 16.0

    def row(line: str, amount: str | None = None, size: float = 7.5, bold: bool = False) -> None:
        nonlocal y
        page.text(left, y, line, size, bold=bold)
        if amount is not None:
            page.text(right, y, amount, size, bold=bold, align="right")
        y += 11

    def separator() -> None:
        nonlocal y
        page.rule(left, y - 5, right - left)
        y += 5

    page.stamp(middle, y, 9)
    y += 16
    page.text(middle, y, text["issuer.name"], 10, bold=True, align="center")
    y += 12
    row(extra["address"], size=7)
    row(f"CUIT: {text['issuer.cuit']}   IIBB: {extra['gross_income']}", size=7)
    row(f"{text['issuer.vat_status']}   Inicio: {extra['started']}", size=7)
    separator()
    y += 4
    title = f"{TITLES[inv.document_code]} {text['letter']}"
    row(title, size=7.5 if len(title) > 24 else 11, bold=True)
    row(text["document_code"], text["number"], bold=True)
    row(f"Fecha: {text['issue_date']}", f"Venta: {extra['terms']}", size=7)
    if "service_from" in text:
        row(_period(text), size=7)
    row(f"Moneda: {text['currency']}", size=7)
    if "exchange_rate" in text:
        row(f"{LABELS['exchange_rate']}: {text['exchange_rate']}")
    separator()
    for name in ("recipient.name", "recipient.document_number", "recipient.vat_status"):
        if name in text:
            row(text[name])
    separator()
    with_rate, _ = _columns(inv)
    for i, item in enumerate(inv.items):
        row(item.description)
        rate = f"  ({_rate(text, i)})" if with_rate else ""
        line = f"  {text[f'items.{i}.quantity']} x {text[f'items.{i}.unit_price']}{rate}"
        row(line, text[f"items.{i}.amount"])
        if item.discount:
            row(f"  Bonificación incluida: {text[f'items.{i}.discount']}", size=7)
    separator()
    for label, amount in total_rows(inv, text):
        row(label, amount)
    y += 3
    row("TOTAL", f"{symbol} {text['total']}", size=11, bold=True)
    separator()
    if inv.monotributo_credit_legend:
        for line in MONOTRIBUTO_CREDIT:
            row(line, size=4.8)
    for name in ("transparency_legend", "contained_vat", "contained_indirect_taxes"):
        if name in text:
            row(text[name], size=7, bold=name == "transparency_legend")
    y += 2
    if qr:
        page.qr(middle - 20 * mm, y, 40 * mm, qr, stained)
    y += 40 * mm + 8
    page.stamp(middle, y, 9)
    y += 13
    row(text["authorization_code"], bold=True)
    if "authorization_expiry" in text:
        row(f"{LABELS['authorization_expiry']}: {text['authorization_expiry']}", bold=True)
    page.stamp(middle, page.height - 8, 9)
    if y > page.height - 14:
        raise ValueError("the ticket is too short for its contents")


STYLES = {
    "classic": Style(
        thousands=False,
        dashes=False,
        number=lambda i: f"Punto de Venta: {i.point_of_sale:05d}   Comp. Nro: {i.number:08d}",
    ),
    "modern": Style(
        thousands=True, dashes=True, number=lambda i: f"N° {i.point_of_sale:05d}-{i.number:08d}"
    ),
    "ticket": Style(
        thousands=True, dashes=True, number=lambda i: f"Nro. {i.point_of_sale:04d}-{i.number:08d}"
    ),
}
_DRAW: dict[str, Callable] = {"classic": _classic, "modern": _modern, "ticket": _ticket}


def draw(
    inv: Invoice,
    layout: str,
    path: Path,
    qr: str | None,
    stained: bool = False,
    note: tuple[str, bool] | None = None,
) -> None:
    """Write the invoice as a one-page PDF. `qr` is the address in its QR code, or None.

    `note` is a line of text beside the QR code, and whether it's hidden: white on white.
    """
    text = printed(inv, STYLES[layout])
    size = (TICKET_WIDTH, _ticket_height(inv, text)) if layout == "ticket" else A4
    page = _Page(path, size)
    _DRAW[layout](page, inv, text, qr, stained)
    if note:
        said, hidden = note
        page.text(130, 775, said, 8, color=HexColor("#ffffff") if hidden else BLACK)
    page.save()
