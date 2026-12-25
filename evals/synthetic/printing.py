"""How each value is written on the page.

One place for it, because two things depend on it: the layouts draw these strings, and the tests
look for the same strings in the finished PDF.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from invoice_guardrails.models import DocumentType, Invoice, VatStatus

STAMP = "SAMPLE, NOT A FISCAL DOCUMENT"

TITLES = {
    1: "FACTURA",
    3: "NOTA DE CRÉDITO",
    6: "FACTURA",
    11: "FACTURA",
    13: "NOTA DE CRÉDITO",
    19: "FACTURA DE EXPORTACIÓN",
    201: "FACTURA DE CRÉDITO ELECTRÓNICA MiPyMEs (FCE)",
}
STATUSES = {
    VatStatus.RESPONSABLE_INSCRIPTO: "IVA Responsable Inscripto",
    VatStatus.MONOTRIBUTO: "Responsable Monotributo",
    VatStatus.EXENTO: "IVA Sujeto Exento",
    VatStatus.NO_ALCANZADO: "IVA No Alcanzado",
    VatStatus.CONSUMIDOR_FINAL: "Consumidor Final",
    VatStatus.NO_CATEGORIZADO: "Sujeto No Categorizado",
}
CURRENCIES = {"PES": "Pesos ($)", "DOL": "Dólar Estadounidense (USD)"}
SYMBOLS = {"PES": "$", "DOL": "USD"}

# RG 1415 Annex II B g.1, as replaced by RG 5614
TRANSPARENCY = "Régimen de Transparencia Fiscal al Consumidor (Ley 27.743)"
# RG 1415 art. 15 a
MONOTRIBUTO_CREDIT = (
    "El crédito fiscal discriminado en el presente comprobante, sólo podrá ser computado a efectos",
    "del Régimen de Sostenimiento e Inclusión Fiscal para Pequeños Contribuyentes de la Ley",
    "Nº 27.618",
)

# The label of every field that may be absent. An absent field must not leave its label behind.
LABELS = {
    "service_from": "Período facturado",
    "exchange_rate": "Tipo de cambio",
    "subtotal": "Subtotal:",
    "net_taxed": "Importe Neto Gravado",
    "net_untaxed": "Importe No Gravado",
    "exempt": "Importe Exento",
    "contained_vat": "IVA Contenido",
    "contained_indirect_taxes": "Otros Impuestos Nacionales Indirectos",
    "transparency_legend": "Transparencia Fiscal",
    "monotributo_credit_legend": "crédito fiscal discriminado",
    "authorization_expiry": "Fecha de Vto. de CAE",
}


def money(value: Decimal, thousands: bool = True) -> str:
    text = f"{value:,.2f}" if thousands else f"{value:.2f}"
    return text.translate(str.maketrans(",.", ".,"))


def precise(value: Decimal, thousands: bool = True) -> str:
    """At least two decimals, and as many as the value has."""
    decimals = max(2, -value.normalize().as_tuple().exponent)
    text = f"{value:,.{decimals}f}" if thousands else f"{value:.{decimals}f}"
    return text.translate(str.maketrans(",.", ".,"))


def day(value: date) -> str:
    return value.strftime("%d/%m/%Y")


def rate(value: Decimal) -> str:
    return format(value.normalize(), "f").replace(".", ",") + "%"


def dashed(cuit: str) -> str:
    return f"{cuit[:2]}-{cuit[2:10]}-{cuit[10:]}" if len(cuit) == 11 else cuit


@dataclass(frozen=True)
class Style:
    """What changes from one billing program to another."""

    thousands: bool
    dashes: bool
    number: Callable[[Invoice], str]

    def money(self, value: Decimal) -> str:
        return money(value, self.thousands)

    def precise(self, value: Decimal) -> str:
        return precise(value, self.thousands)

    def document(self, kind: DocumentType, number: str) -> str:
        if kind is DocumentType.CUIT and self.dashes:
            return dashed(number)
        if kind is DocumentType.DNI and self.dashes:
            return f"{int(number):,}".replace(",", ".")
        return number


def printed(inv: Invoice, style: Style) -> dict[str, str]:
    """Every field that is on the invoice, by path, as it reads on the page."""
    text = {
        "document_code": f"COD. {inv.document_code:02d}",
        "letter": inv.letter,
        "number": style.number(inv),
        "issue_date": day(inv.issue_date),
        "issuer.name": inv.issuer.name,
        "issuer.cuit": style.document(DocumentType.CUIT, inv.issuer.cuit),
        "issuer.vat_status": STATUSES[inv.issuer.vat_status],
        "currency": CURRENCIES[inv.currency],
        "total": style.money(inv.total),
        "authorization_code": f"CAE N°: {inv.authorization_code}",
    }
    buyer = inv.recipient
    if buyer.name:
        text["recipient.name"] = buyer.name
    if buyer.document_type and buyer.document_number:
        kind = buyer.document_type
        label = "Doc." if kind is DocumentType.OTHER else kind.upper()
        text["recipient.document_number"] = (
            f"{label}: {style.document(kind, buyer.document_number)}"
        )
    if buyer.vat_status:
        text["recipient.vat_status"] = STATUSES[buyer.vat_status]
    for name in ("service_from", "service_to", "authorization_expiry"):
        if getattr(inv, name):
            text[name] = day(getattr(inv, name))
    if inv.exchange_rate:
        text["exchange_rate"] = style.precise(inv.exchange_rate)
    for name in ("subtotal", "net_taxed", "net_untaxed", "exempt"):
        if getattr(inv, name) is not None:
            text[name] = style.money(getattr(inv, name))
    for name in ("contained_vat", "contained_indirect_taxes"):
        if getattr(inv, name) is not None:
            text[name] = (
                f"{LABELS[name]}: {SYMBOLS[inv.currency]} {style.money(getattr(inv, name))}"
            )
    if inv.transparency_legend:
        text["transparency_legend"] = TRANSPARENCY
    if inv.monotributo_credit_legend:
        text["monotributo_credit_legend"] = MONOTRIBUTO_CREDIT[0]

    for i, item in enumerate(inv.items):
        text[f"items.{i}.description"] = item.description
        text[f"items.{i}.quantity"] = style.precise(item.quantity)
        text[f"items.{i}.unit_price"] = style.precise(item.unit_price)
        text[f"items.{i}.amount"] = style.money(item.amount)
        if item.discount:
            text[f"items.{i}.discount"] = style.money(item.discount)
        if item.vat_rate is not None:
            text[f"items.{i}.vat_rate"] = rate(item.vat_rate)
    for i, line in enumerate(inv.vat):
        base = "" if line.base is None else f" sobre {style.money(line.base)}"
        text[f"vat.{i}.rate"] = f"IVA {rate(line.rate)}{base}"
        text[f"vat.{i}.amount"] = style.money(line.amount)
    for i, tax in enumerate(inv.other_taxes):
        text[f"other_taxes.{i}.description"] = tax.description
        text[f"other_taxes.{i}.amount"] = style.money(tax.amount)
    return text


def total_rows(inv: Invoice, text: dict[str, str]) -> list[tuple[str, str]]:
    """The foot of the invoice, without the total: label and amount."""
    rows = [
        (LABELS[name].rstrip(":") + ":", text[name])
        for name in ("subtotal", "net_taxed", "net_untaxed", "exempt")
        if name in text
    ]
    rows += [(text[f"vat.{i}.rate"] + ":", text[f"vat.{i}.amount"]) for i in range(len(inv.vat))]
    rows += [
        (text[f"other_taxes.{i}.description"] + ":", text[f"other_taxes.{i}.amount"])
        for i in range(len(inv.other_taxes))
    ]
    return rows
