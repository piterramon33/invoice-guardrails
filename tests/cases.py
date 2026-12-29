"""Loads the hand-written invoices, applies the changes that break them, and gives any invoice a QR
code that agrees with it."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from invoice_guardrails.checks import check_invoice
from invoice_guardrails.models import AuthorizationType, CheckReport, DocumentType, Invoice, Verdict
from invoice_guardrails.qr import QrCode, QrReading

FOLDER = Path(__file__).parent / "invoices"
TODAY = date(2026, 12, 15)

VALID = sorted(path.stem for path in (FOLDER / "valid").glob("*.json"))
FAILING = json.loads((FOLDER / "failing.json").read_text("utf-8"))


def load(name: str, change: dict | None = None) -> Invoice:
    """A valid invoice, with fields replaced by dotted path: 'items.0.amount'."""
    data = json.loads((FOLDER / "valid" / f"{name}.json").read_text("utf-8"))
    for path, value in (change or {}).items():
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        target = data
        for key in parents:
            target = target[key]
        target[last] = value
    # Through JSON, because that is how invoices will arrive.
    return Invoice.model_validate_json(json.dumps(data))


KINDS = {"cuit": 80, "cuil": 86, "cdi": 87, "passport": 94, "dni": 96}


def _id(text: str | None) -> int:
    return int(text) if text and text.isascii() and text.isdigit() else 0


def agreeing(invoice: Invoice) -> QrReading:
    """The QR code this invoice should have. What the invoice lacks, the code can't agree with."""
    who = invoice.recipient
    named = who.document_number and who.document_type is not DocumentType.OTHER
    return QrReading(
        code=QrCode(
            issue_date=invoice.issue_date or date.min,
            issuer_cuit=_id(invoice.issuer.cuit),
            point_of_sale=invoice.point_of_sale or 0,
            document_code=invoice.document_code or 0,
            number=invoice.number or 0,
            total=invoice.total if invoice.total is not None else Decimal(-1),
            currency=invoice.currency or "",
            exchange_rate=invoice.exchange_rate or Decimal(1),
            recipient=(KINDS.get(who.document_type, 0), _id(who.document_number))
            if named
            else None,
            authorization_type=invoice.authorization_type or AuthorizationType.CAE,
            authorization_code=_id(invoice.authorization_code),
        )
    )


def check_read(invoice: Invoice, **kw) -> CheckReport:
    """The report on an invoice read from a file, when its QR code has nothing against it."""
    return check_invoice(invoice, **{"today": TODAY, "qr": agreeing(invoice), **kw})


def caught_without_the_qr(report: CheckReport) -> bool:
    """Whether another check sends it to review too, so the QR check can't hide a gap in them."""
    return report.verdict is Verdict.UNSUPPORTED or bool(set(report.failed) - {"qr_code"})
