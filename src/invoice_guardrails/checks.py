"""Every check an invoice has to pass, in plain code.

Nothing here calls a model, reads a clock or touches a database: today's date and the invoices
already loaded are arguments, so the same input always gives the same report.

Two rules hold throughout:
- Missing data is a failure, never a pass. A check whose input isn't there is skipped only
  because another one (usually `required_fields`) has already failed for it.
- Nothing is corrected. A check says what doesn't add up and which fields are involved. That
  includes the QR code: what it says is compared, and never used to fill in a field.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from pydantic import BaseModel

from invoice_guardrails import rules
from invoice_guardrails.cuit import is_valid_cuit
from invoice_guardrails.models import (
    AuthorizationType,
    CheckReport,
    CheckResult,
    DocumentType,
    Invoice,
    LineItem,
    Outcome,
    VatStatus,
    Verdict,
)
from invoice_guardrails.qr import QrReading
from invoice_guardrails.source import ILLEGIBLE, supports

ZERO = Decimal(0)
HUNDRED = Decimal(100)
ROWS_INCOMPLETE = "part of a line is missing, and required_fields says which"


class InvoiceKey(NamedTuple):
    """What makes an invoice unique.

    Numbering restarts for each point of sale and each document type, so A 0001-00000005 and
    B 0001-00000005 from the same issuer are two different invoices.
    """

    issuer_cuit: str
    point_of_sale: int
    document_code: int
    number: int


def invoice_key(invoice: Invoice) -> InvoiceKey | None:
    """The duplicate key, or None if any part of it is missing."""
    parts = (
        invoice.issuer.cuit,
        invoice.point_of_sale,
        invoice.document_code,
        invoice.number,
    )
    return None if None in parts else InvoiceKey(*parts)


@dataclass(frozen=True)
class _Context:
    invoice: Invoice
    letter: str  # from the document code, which `type_letter` compares with the printed letter
    today: date
    known_keys: Collection[InvoiceKey]
    qr: QrReading | None


@dataclass
class _Findings:
    """Problems found by one check, with the fields each one involves."""

    problems: list[str]
    fields: list[str]

    @classmethod
    def none(cls) -> _Findings:
        return cls([], [])

    def add(self, problem: str, *fields: str) -> None:
        self.problems.append(problem)
        self.fields.extend(f for f in fields if f not in self.fields)

    def result(self, check: str, passed: str) -> CheckResult:
        if self.problems:
            return CheckResult(
                check=check,
                outcome=Outcome.FAILED,
                message="; ".join(self.problems),
                fields=self.fields,
            )
        return CheckResult(check=check, outcome=Outcome.PASSED, message=passed)


def _skipped(check: str, why: str) -> CheckResult:
    return CheckResult(check=check, outcome=Outcome.SKIPPED, message=why)


def _unverified(check: str, why: str, *fields: str) -> CheckResult:
    return CheckResult(check=check, outcome=Outcome.UNVERIFIED, message=why, fields=list(fields))


# --- amounts shared by several checks ----------------------------------------------------------


def _off(actual: Decimal, expected: Decimal, cents: int = 1) -> bool:
    """Whether two amounts differ by more than one cent per rounded figure behind them."""
    return abs(actual - expected) > rules.CENT * cents


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


def _net(inv: Invoice) -> Decimal | None:
    parts = [p for p in (inv.net_taxed, inv.net_untaxed, inv.exempt) if p is not None]
    return sum(parts, ZERO) if parts else None


def _vat_total(inv: Invoice) -> Decimal:
    if inv.vat:
        return sum((line.amount or ZERO for line in inv.vat), ZERO)
    return inv.contained_vat or ZERO


def _missing_in_rows(inv: Invoice) -> list[str]:
    """What a line, a VAT line or another tax lacks. Without it no sum means anything."""
    needed = [
        *((f"items[{i}]", row, ("description", "amount")) for i, row in enumerate(inv.items)),
        *((f"vat[{i}]", row, ("rate", "amount")) for i, row in enumerate(inv.vat)),
        *(
            (f"other_taxes[{i}]", row, ("description", "amount"))
            for i, row in enumerate(inv.other_taxes)
        ),
    ]
    return [
        f"{path}.{name}"
        for path, row, names in needed
        for name in names
        if getattr(row, name) in (None, "")
    ]


def _before_other_taxes(inv: Invoice, letter: str) -> tuple[Decimal, str] | None:
    """What the line items must add up to, and the name of the field it came from.

    On an A the lines are before VAT. On a B they are final prices, so VAT is already in them. A C
    has no VAT at all.
    """
    if letter == "A":
        net = _net(inv)
        return None if net is None else (net, "net_taxed")
    if inv.subtotal is not None:
        return inv.subtotal, "subtotal"
    net = _net(inv)
    if letter == "B" and net is not None:
        return net + _vat_total(inv), "net_taxed"
    return None


# --- the checks --------------------------------------------------------------------------------


def _required_fields(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    required = {
        "letter": inv.letter,
        "point_of_sale": inv.point_of_sale,
        "number": inv.number,
        "issue_date": inv.issue_date,
        "issuer.name": inv.issuer.name,
        "issuer.cuit": inv.issuer.cuit,
        "issuer.vat_status": inv.issuer.vat_status,
        "recipient.vat_status": inv.recipient.vat_status,
        "currency": inv.currency,
        "items": inv.items,
        "total": inv.total,
        "authorization_type": inv.authorization_type,
        "authorization_code": inv.authorization_code,
        "authorization_expiry": inv.authorization_expiry,
    }
    if inv.currency is not None and inv.currency != rules.LOCAL_CURRENCY:
        required["exchange_rate"] = inv.exchange_rate
    if _before_other_taxes(inv, ctx.letter) is None:
        required["net_taxed" if ctx.letter == "A" else "subtotal"] = None

    missing = [name for name, value in required.items() if value in (None, "", [])]
    missing += _missing_in_rows(inv)
    findings = _Findings.none()
    if missing:
        findings.add(f"missing or unreadable: {', '.join(missing)}", *missing)
    return findings.result("required_fields", "every required field is there")


def _values(node: BaseModel, path: str = "", field: str = "") -> Iterator[tuple[str, str, object]]:
    """Every single value of an invoice: its path in `source_text`, its field name, and it."""
    for name in type(node).model_fields:
        value = getattr(node, name)
        here, shown = f"{path}{name}", f"{field}{name}"
        if name == "source_text":
            continue
        if isinstance(value, list):
            for i, row in enumerate(value):
                yield from _values(row, f"{here}.{i}.", f"{shown}[{i}].")
        elif isinstance(value, BaseModel):
            yield from _values(value, f"{here}.", f"{shown}.")
        else:
            yield here, shown, value


# What a line that has no VAT rate says in its place. Having no value is then the right reading.
_NO_RATE = re.compile(r"\(?(iva\s+)?(exent[oa]|no\s+gravad[oa])\)?", re.IGNORECASE)


def _source_text(ctx: _Context) -> CheckResult:
    """Every value is the one its source text says, and every text gave a value."""
    source = ctx.invoice.source_text
    if source is None:
        return _skipped("source_text", "the invoice wasn't read from a page")
    findings = _Findings.none()
    for path, field, value in _values(ctx.invoice):
        text = source.get(path)
        if value is None or value is False:
            if text and not (path.endswith(".vat_rate") and _NO_RATE.fullmatch(text.strip())):
                findings.add(f"{field} can't be read from {text!r}", field)
        elif text is None:
            # A line without a discount has a zero that nobody read.
            if not (path.endswith(".discount") and value == 0):
                findings.add(f"{field} is {value}, and no text says so", field)
        # The currency is ARCA's code, 060 for euros, and the page prints a name or a symbol.
        elif ILLEGIBLE in text or (path != "currency" and not supports(text, value)):
            findings.add(f"{field} is {value}, and its text says {text!r}", field)
    return findings.result("source_text", "every value is what its text says")


def _type_letter(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    if inv.letter is None:
        return _skipped("type_letter", "no letter to compare")
    findings = _Findings.none()
    if inv.letter.strip().upper() != ctx.letter:
        findings.add(
            f"code {inv.document_code} is an invoice {ctx.letter}, but the letter is {inv.letter}",
            "letter",
            "document_code",
        )
    return findings.result("type_letter", f"letter and code both say {ctx.letter}")


def _numbering(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    if inv.point_of_sale is None or inv.number is None:
        return _skipped("numbering", "point of sale or number missing")
    findings = _Findings.none()
    if not 1 <= inv.point_of_sale <= rules.MAX_POINT_OF_SALE:
        findings.add(f"point of sale {inv.point_of_sale} is out of range", "point_of_sale")
    if not 1 <= inv.number <= rules.MAX_NUMBER:
        findings.add(f"number {inv.number} is out of range", "number")
    return findings.result("numbering", "point of sale and number are in range")


def _type_parties(ctx: _Context) -> CheckResult:
    """Whether this issuer can give this recipient this type of invoice."""
    inv = ctx.invoice
    issuer, recipient = inv.issuer.vat_status, inv.recipient.vat_status
    findings = _Findings.none()
    if issuer is not None and issuer not in rules.ISSUERS[ctx.letter]:
        findings.add(f"a {issuer} issuer can't issue a {ctx.letter}", "issuer.vat_status")

    allowed = rules.RECIPIENTS.get(ctx.letter)
    old_monotributo_rule = recipient is VatStatus.MONOTRIBUTO and (
        inv.issue_date is None or inv.issue_date < rules.MONOTRIBUTO_GETS_A_FROM
    )
    if recipient is not None and allowed and recipient not in allowed and not old_monotributo_rule:
        findings.add(f"a {recipient} recipient can't get a {ctx.letter}", "recipient.vat_status")

    if not findings.problems and None in (issuer, recipient):
        return _skipped("type_parties", "VAT status of the issuer or the recipient missing")
    return findings.result("type_parties", f"issuer and recipient fit a {ctx.letter}")


def _type_vat(ctx: _Context) -> CheckResult:
    """What each type must, or must not, show about VAT."""
    inv = ctx.invoice
    findings = _Findings.none()
    if ctx.letter == "A":
        if inv.net_taxed and not inv.vat:
            findings.add("an A must show the VAT rate and amount", "vat")
        if (
            inv.recipient.vat_status is VatStatus.MONOTRIBUTO
            and inv.issue_date is not None
            and inv.issue_date >= rules.MONOTRIBUTO_GETS_A_FROM
            and not inv.monotributo_credit_legend
        ):
            findings.add(
                "an A to a Monotributo buyer must carry the Law 27.618 legend",
                "monotributo_credit_legend",
            )
    elif ctx.letter == "C":
        if any(line.amount for line in inv.vat):
            findings.add("a C can't show VAT", "vat")
        if inv.contained_vat:
            findings.add("a C can't show contained VAT", "contained_vat")
        if any(item.vat_rate for item in inv.items):
            findings.add("a C can't show a VAT rate on its lines", "items")
        if inv.net_untaxed or inv.exempt:
            findings.add("a C has no untaxed or exempt amounts", "net_untaxed", "exempt")
    else:
        return _skipped("type_vat", "a B is covered by transparency")
    return findings.result("type_vat", f"VAT is shown the way a {ctx.letter} requires")


def _has_no_taxed_sale(inv: Invoice) -> bool:
    """Whether the invoice itself says nothing on it is subject to VAT."""
    if inv.net_taxed is not None:
        return inv.net_taxed == 0
    untaxed = (inv.net_untaxed or ZERO) + (inv.exempt or ZERO)
    if untaxed and inv.subtotal is not None:
        return untaxed == inv.subtotal
    return bool(inv.items) and all(item.vat_rate == 0 for item in inv.items)


def _transparency(ctx: _Context) -> CheckResult:
    """The VAT inside a B's prices, shown to whoever can't take it as credit (RG 5614)."""
    name = "transparency"
    inv = ctx.invoice
    status = inv.recipient.vat_status
    if ctx.letter != "B":
        return _skipped(name, "applies to type B only")
    if inv.issue_date is None or status is None:
        return _skipped(name, "issue date or recipient's VAT status missing")
    if inv.issue_date < rules.TRANSPARENCY_FROM:
        return _skipped(name, "not mandatory for every issuer before 1 April 2025")
    if status not in (VatStatus.CONSUMIDOR_FINAL, VatStatus.EXENTO, VatStatus.NO_ALCANZADO):
        return _skipped(name, f"the rule doesn't name {status} recipients")

    findings = _Findings.none()
    to_consumer = status is VatStatus.CONSUMIDOR_FINAL
    if to_consumer and not inv.transparency_legend:
        findings.add("the consumer tax transparency legend is missing", "transparency_legend")
    # The label "IVA Contenido" is spelled out for consumers. Others need the VAT, however shown.
    vat_shown = inv.contained_vat is not None or (bool(inv.vat) and not to_consumer)
    no_taxed_sale = _has_no_taxed_sale(inv)
    if not vat_shown and not no_taxed_sale:
        findings.add("the VAT contained in the price is missing", "contained_vat")
    if not findings.problems:
        if not vat_shown:
            return _unverified(
                name, "no VAT line, and the rule doesn't say if a zero is shown", "contained_vat"
            )
        if to_consumer and inv.contained_indirect_taxes is None:
            return _unverified(
                name,
                "no line for other national indirect taxes, and the rule doesn't say if a zero "
                "is shown",
                "contained_indirect_taxes",
            )
    return findings.result(name, "the VAT contained in the price is shown")


def _not_negative(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    amounts: list[tuple[str, Decimal | None]] = [
        (name, getattr(inv, name))
        for name in (
            "subtotal",
            "net_taxed",
            "net_untaxed",
            "exempt",
            "total",
            "contained_vat",
            "contained_indirect_taxes",
        )
    ]
    amounts += [(f"vat[{i}].base", line.base) for i, line in enumerate(inv.vat)]
    amounts += [(f"vat[{i}].amount", line.amount) for i, line in enumerate(inv.vat)]
    amounts += [(f"other_taxes[{i}].amount", tax.amount) for i, tax in enumerate(inv.other_taxes)]
    findings = _Findings.none()
    for name, value in amounts:
        if value is not None and value < 0:
            findings.add(f"{name} is negative", name)
    return findings.result("not_negative", "no amount is negative")


def _line_amounts(ctx: _Context) -> CheckResult:
    """Quantity times unit price, less the discount, is each line's amount."""
    name = "line_amounts"
    findings = _Findings.none()
    checked = 0
    for i, item in enumerate(ctx.invoice.items):
        if item.quantity is None or item.unit_price is None or item.amount is None:
            continue
        checked += 1
        expected = item.quantity * item.unit_price - item.discount
        if abs(item.amount - expected) > _line_tolerance(item.quantity, item.unit_price):
            findings.add(
                f"line {i + 1} should be {_money(expected)} and says {_money(item.amount)}",
                f"items[{i}]",
            )
    if not checked:
        return _skipped(name, "no line shows quantity, unit price and amount")
    return findings.result(name, f"{checked} line(s) match quantity and price")


def _line_tolerance(quantity: Decimal, unit_price: Decimal) -> Decimal:
    """One cent, plus what rounding the printed unit price can move once multiplied.

    1,000 units at 0.33 can honestly say 333.33: the real price was 0.33333.
    """
    exponent = unit_price.normalize().as_tuple().exponent
    decimals = max(2, -exponent) if isinstance(exponent, int) else 2
    return rules.CENT + abs(quantity) * Decimal(5).scaleb(-decimals - 1)


def _line_sum(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    expected = _before_other_taxes(inv, ctx.letter)
    if expected is None or not inv.items:
        return _skipped("line_sum", "no lines, or nothing to compare them with")
    if _missing_in_rows(inv):
        return _skipped("line_sum", ROWS_INCOMPLETE)
    target, field = expected
    found = sum((item.amount for item in inv.items), ZERO)
    findings = _Findings.none()
    if _off(found, target, cents=len(inv.items)):
        findings.add(
            f"the lines add up to {_money(found)}, not {_money(target)}",
            "items",
            field,
        )
    return findings.result("line_sum", f"the lines add up to {_money(target)}")


def _total(ctx: _Context) -> CheckResult:
    """The printed parts add up to the total (WSFEv1 10048)."""
    inv = ctx.invoice
    expected = _before_other_taxes(inv, ctx.letter)
    if inv.total is None or expected is None:
        return _skipped("total", "total or its parts missing")
    if _missing_in_rows(inv):
        return _skipped("total", ROWS_INCOMPLETE)
    findings = _Findings.none()
    other = sum((tax.amount for tax in inv.other_taxes), ZERO)
    net = _net(inv)

    def compare(before_other: Decimal, *fields: str) -> None:
        if _off(inv.total, before_other + other):
            findings.add(
                f"the parts add up to {_money(before_other + other)}, "
                f"and the total says {_money(inv.total)}",
                *fields,
                "other_taxes",
                "total",
            )

    if ctx.letter == "A":
        compare(net + _vat_total(inv), "net_taxed", "net_untaxed", "exempt", "vat")
        if inv.subtotal is not None and _off(inv.subtotal, net):
            findings.add(
                f"the subtotal {_money(inv.subtotal)} isn't the net amount {_money(net)}",
                "subtotal",
                "net_taxed",
            )
    else:
        compare(*expected)
        # A B may print the breakdown as well as the final price. Then both have to hold.
        if ctx.letter == "B" and inv.subtotal is not None and inv.net_taxed is not None:
            compare(net + _vat_total(inv), "net_taxed", "net_untaxed", "exempt", "vat")
        if ctx.letter == "C" and inv.net_taxed is not None and _off(inv.net_taxed, expected[0]):
            findings.add(
                f"the net amount {_money(inv.net_taxed)} isn't the subtotal {_money(expected[0])}",
                "net_taxed",
                "subtotal",
            )
    return findings.result("total", f"the parts add up to {_money(inv.total)}")


def _vat_rates(ctx: _Context) -> CheckResult:
    inv = ctx.invoice
    findings = _Findings.none()
    rates = [(f"vat[{i}].rate", line.rate) for i, line in enumerate(inv.vat)]
    rates += [(f"items[{i}].vat_rate", item.vat_rate) for i, item in enumerate(inv.items)]
    if all(rate is None for _, rate in rates):
        return _skipped("vat_rates", "no VAT rate is shown")
    for name, rate in rates:
        if rate is not None and rate not in rules.VAT_RATES:
            findings.add(f"{rate}% isn't a VAT rate", name)
    printed = [line.rate for line in inv.vat if line.rate is not None]
    if len(set(printed)) < len(printed):
        findings.add("the same VAT rate appears twice", "vat")
    return findings.result("vat_rates", "every VAT rate exists")


def _net_amount(item: LineItem, letter: str) -> Decimal:
    if letter == "B" and item.vat_rate:
        return item.amount * HUNDRED / (HUNDRED + item.vat_rate)
    return item.amount


def _bases_from_lines(ctx: _Context) -> dict[Decimal, Decimal] | None:
    """Net amount per VAT rate, from the lines. None if they don't explain the taxed amount."""
    inv = ctx.invoice
    bases: dict[Decimal, Decimal] = {}
    for item in inv.items:
        if item.vat_rate is not None:
            net = _net_amount(item, ctx.letter)
            bases[item.vat_rate] = bases.get(item.vat_rate, ZERO) + net
    if not bases:
        return None
    if inv.net_taxed is None:
        # A B may print no net amount. Its lines are enough if every one shows its rate.
        every_line_rated = all(item.vat_rate is not None for item in inv.items)
        return bases if ctx.letter == "B" and every_line_rated else None
    # A line at 0% may be taxed at zero or exempt, and invoices print both the same way.
    everything = sum(bases.values(), ZERO)
    candidates = (everything, everything - bases.get(ZERO, ZERO))
    if all(_off(c, inv.net_taxed, cents=len(inv.items)) for c in candidates):
        return None
    return bases


def _vat_amounts(ctx: _Context) -> CheckResult:
    """Each VAT amount is its rate applied to its base (WSFEv1 AlicIVA).

    Invoices often print one VAT amount per rate and a single net amount, with no base per rate.
    The base then comes from the lines, or from the net amount if only one rate was charged. If
    neither gives it, the amount can't be checked and the invoice fails.
    """
    name = "vat_amounts"
    inv = ctx.invoice
    if not inv.vat or ctx.letter == "C":
        return _skipped(name, "no VAT lines to check")
    if _missing_in_rows(inv):
        return _skipped(name, ROWS_INCOMPLETE)

    findings = _Findings.none()
    lines = max(1, len(inv.items))
    from_lines = _bases_from_lines(ctx)
    charged = [line for line in inv.vat if line.amount] or inv.vat
    for i, vat in enumerate(inv.vat):
        if vat.base is not None:
            base = vat.base
        elif from_lines is not None:
            base = from_lines.get(vat.rate, ZERO)
        elif len(charged) == 1 and inv.net_taxed is not None:
            base = inv.net_taxed if vat is charged[0] else ZERO
        else:
            findings.add(f"no base to check the VAT at {vat.rate}% against", f"vat[{i}]")
            continue
        expected = base * vat.rate / HUNDRED
        # VAT may have been rounded on every line before being added up.
        if _off(vat.amount, expected, cents=lines):
            findings.add(
                f"{vat.rate}% of {_money(base)} is {_money(expected)}, not {_money(vat.amount)}",
                f"vat[{i}]",
            )

    shown = {line.rate for line in inv.vat}
    for rate, base in (from_lines or {}).items():
        if rate and base and rate not in shown:
            findings.add(f"there are lines at {rate}% but no VAT at that rate", "vat", "items")

    bases = [line.base for line in inv.vat if line.base is not None]
    if inv.net_taxed is not None and len(bases) == len(inv.vat):
        if _off(sum(bases, ZERO), inv.net_taxed, cents=len(bases)):
            findings.add(
                f"the VAT bases add up to {_money(sum(bases, ZERO))}, "
                f"not to the taxed net {_money(inv.net_taxed)}",
                "vat",
                "net_taxed",
            )
    return findings.result(name, "every VAT amount matches its base")


def _contained_vat(ctx: _Context) -> CheckResult:
    """The VAT said to be inside the price is possible, and exact when the rates are known."""
    name = "contained_vat"
    inv = ctx.invoice
    if inv.contained_vat is None or ctx.letter == "C":
        return _skipped(name, "no contained VAT to check")
    if _missing_in_rows(inv):
        return _skipped(name, ROWS_INCOMPLETE)
    findings = _Findings.none()
    contained = inv.contained_vat + (inv.contained_indirect_taxes or ZERO)
    if inv.total is not None and contained > inv.total:
        findings.add(
            f"the contained taxes, {_money(contained)}, are more than the total",
            "contained_vat",
            "contained_indirect_taxes",
            "total",
        )
    if inv.vat and _off(inv.contained_vat, sum((v.amount for v in inv.vat), ZERO), len(inv.vat)):
        findings.add("contained VAT isn't the sum of the VAT lines", "contained_vat", "vat")
    if ctx.letter == "B" and inv.items:
        if all(item.vat_rate is not None for item in inv.items):
            expected = sum((i.amount - _net_amount(i, "B") for i in inv.items), ZERO)
            if _off(inv.contained_vat, expected, cents=len(inv.items)):
                findings.add(
                    f"the lines contain {_money(expected)} of VAT, not {_money(inv.contained_vat)}",
                    "contained_vat",
                    "items",
                )
        else:
            # Without rates only the ceiling is known: every line at the highest rate.
            price = sum((item.amount for item in inv.items), ZERO)
            ceiling = price * rules.MAX_VAT_RATE / (HUNDRED + rules.MAX_VAT_RATE)
            if inv.contained_vat > ceiling + rules.CENT * len(inv.items):
                findings.add(
                    f"{_money(inv.contained_vat)} is more VAT than {_money(price)} can contain",
                    "contained_vat",
                    "items",
                )
    return findings.result(name, "the contained VAT fits the prices")


def _issuer_cuit(ctx: _Context) -> CheckResult:
    cuit = ctx.invoice.issuer.cuit
    if cuit is None:
        return _skipped("issuer_cuit", "no CUIT to check")
    findings = _Findings.none()
    if not is_valid_cuit(cuit):
        findings.add("the issuer's CUIT doesn't match its check digit", "issuer.cuit")
    return findings.result("issuer_cuit", "the issuer's CUIT matches its check digit")


def _recipient_cuit(ctx: _Context) -> CheckResult:
    recipient = ctx.invoice.recipient
    has_check_digit = recipient.document_type in (DocumentType.CUIT, DocumentType.CUIL)
    if not has_check_digit or recipient.document_number is None:
        return _skipped("recipient_cuit", "the recipient has no CUIT or CUIL to check")
    findings = _Findings.none()
    if not is_valid_cuit(recipient.document_number):
        findings.add(
            f"the recipient's {recipient.document_type.upper()} doesn't match its check digit",
            "recipient.document_number",
        )
    return findings.result("recipient_cuit", "the recipient's number matches its check digit")


def _recipient_id(ctx: _Context) -> CheckResult:
    """Who has to be identified, and how (RG 1415 Annex II A II)."""
    name = "recipient_id"
    inv = ctx.invoice
    recipient = inv.recipient
    findings = _Findings.none()
    if recipient.vat_status is None:
        return _skipped(name, "recipient's VAT status missing")
    if recipient.vat_status is not VatStatus.CONSUMIDOR_FINAL:
        if recipient.document_type is not DocumentType.CUIT or not recipient.document_number:
            findings.add(
                f"a {recipient.vat_status} recipient needs a CUIT",
                "recipient.document_type",
                "recipient.document_number",
            )
        if not recipient.name:
            findings.add("the recipient's name is missing", "recipient.name")
        return findings.result(name, "the recipient is identified")

    if inv.issue_date is None or inv.total is None:
        return _skipped(name, "issue date or total missing")
    if inv.issue_date < rules.CONSUMER_ID_FROM:
        return _skipped(name, "the threshold before 1 July 2026 isn't covered")
    rate = Decimal(1) if inv.currency == rules.LOCAL_CURRENCY else inv.exchange_rate
    if rate is None:
        return _skipped(name, "exchange rate missing")
    if inv.total * rate >= rules.CONSUMER_ID_THRESHOLD and not recipient.document_number:
        findings.add(
            f"a consumer must be identified from {_money(rules.CONSUMER_ID_THRESHOLD)} pesos",
            "recipient.document_number",
            "total",
        )
    return findings.result(name, "the recipient is identified as far as the amount requires")


def _dates(ctx: _Context) -> CheckResult:
    """The issue date is one ARCA could have authorized by today (RG 4291 art. 9).

    An invoice can be dated a few days after it was authorized, so "not in the future" would
    reject good ones. The window is 5 days within the same month, or 10 days for services.
    """
    inv = ctx.invoice
    findings = _Findings.none()
    if inv.service_from and inv.service_to and inv.service_from > inv.service_to:
        findings.add("the service period ends before it starts", "service_from", "service_to")
    if inv.issue_date is None:
        if findings.problems:
            return findings.result("dates", "")
        return _skipped("dates", "no issue date")

    ahead = (inv.issue_date - ctx.today).days
    is_service = inv.service_from is not None or inv.service_to is not None
    limit = rules.MAX_DAYS_AHEAD_SERVICES if is_service else rules.MAX_DAYS_AHEAD
    same_month = (inv.issue_date.year, inv.issue_date.month) == (ctx.today.year, ctx.today.month)
    if ahead > limit:
        findings.add(
            f"the issue date is {ahead} days ahead, and the limit is {limit}", "issue_date"
        )
    elif ahead > 0 and not is_service and not same_month:
        findings.add("the issue date is ahead and in another month", "issue_date")
    return findings.result("dates", "the dates are possible")


def _authorization_code(ctx: _Context) -> CheckResult:
    code = ctx.invoice.authorization_code
    if code is None:
        return _skipped("authorization_code", "no authorization code")
    findings = _Findings.none()
    if not (code.isascii() and code.isdigit() and len(code) == rules.AUTHORIZATION_CODE_DIGITS):
        findings.add(f"a CAE has {rules.AUTHORIZATION_CODE_DIGITS} digits", "authorization_code")
    return findings.result("authorization_code", "the code has the right format")


def _authorization_expiry(ctx: _Context) -> CheckResult:
    """The CAE doesn't expire before the invoice is issued.

    This is the project's own rule. ARCA's documents don't say what the expiry date requires, but
    an earlier one is far more likely to be a misread date than a real invoice.
    """
    name = "authorization_expiry"
    inv = ctx.invoice
    if inv.authorization_expiry is None or inv.issue_date is None:
        return _skipped(name, "expiry or issue date missing")
    findings = _Findings.none()
    if inv.authorization_expiry < inv.issue_date:
        findings.add(
            f"the CAE expires on {inv.authorization_expiry}, before the invoice's date "
            f"{inv.issue_date}",
            "authorization_expiry",
            "issue_date",
        )
    return findings.result(name, "the CAE doesn't expire before the invoice's date")


def _shown(value: object) -> object:
    """A value for a message: figures with two decimals, or more only if they mean something."""
    if value is None:
        return "missing"
    if not isinstance(value, Decimal):
        return value
    whole, _, decimals = f"{value:f}".partition(".")
    return f"{whole}.{decimals.rstrip('0'):0<2}"


def _same_id(printed: str | None, number: int) -> bool:
    """Whether an id on the page is this number. The code's JSON can't hold leading zeros."""
    return printed is not None and printed.lstrip("0") == str(number)


def _qr_code(ctx: _Context) -> CheckResult:
    """The page agrees with its QR code (QR specification, version 1).

    A difference is a misread, a mistake or a changed invoice, and nothing here can tell which. A
    field missing on the page counts as one: the code has it, so the page should too.
    """
    name = "qr_code"
    inv = ctx.invoice
    findings = _Findings.none()
    if ctx.qr is None:
        if inv.source_text is None:
            return _skipped(name, "no file was given, so there is no QR code to compare")
        findings.add("the invoice was read from a file, and nobody looked for its QR code")
        return findings.result(name, "")
    code = ctx.qr.code
    if code is None:
        findings.add(ctx.qr.problem)
        return findings.result(name, "")

    def compare(field: str, page: object, in_code: object, same: bool | None = None) -> None:
        if not (page == in_code if same is None else same):
            findings.add(
                f"{field} is {_shown(page)}, and the QR code says {_shown(in_code)}", field
            )

    def compare_id(field: str, page: str | None, in_code: int) -> None:
        compare(field, page, in_code, _same_id(page, in_code))

    compare("issue_date", inv.issue_date, code.issue_date)
    compare_id("issuer.cuit", inv.issuer.cuit, code.issuer_cuit)
    compare("point_of_sale", inv.point_of_sale, code.point_of_sale)
    compare("document_code", inv.document_code, code.document_code)
    compare("number", inv.number, code.number)
    compare("total", inv.total, code.total)
    compare("currency", inv.currency, code.currency)
    rate = inv.exchange_rate
    if rate is None and inv.currency == rules.LOCAL_CURRENCY:
        rate = Decimal(1)  # invoices in pesos don't print it, and the code must say 1
    compare("exchange_rate", rate, code.exchange_rate)
    compare("authorization_type", inv.authorization_type, code.authorization_type)
    compare_id("authorization_code", inv.authorization_code, code.authorization_code)

    # The specification has the recipient only "where it applies", and doesn't say when that is. If
    # one side names one and the other doesn't, a person looks.
    kind, number = "recipient.document_type", "recipient.document_number"
    recipient = inv.recipient
    if code.recipient is not None:
        code_kind, code_number = code.recipient
        in_code = rules.DOCUMENT_TYPES.get(code_kind, DocumentType.OTHER)
        compare(kind, recipient.document_type, in_code)
        compare_id(number, recipient.document_number, code_number)
    elif recipient.document_number:
        findings.add(f"{number} is {recipient.document_number}, and the QR code has none", number)
    return findings.result(name, "the page agrees with its QR code")


def _duplicate(ctx: _Context) -> CheckResult:
    key = invoice_key(ctx.invoice)
    if key is None:
        return _skipped("duplicate", "part of the invoice's identity is missing")
    findings = _Findings.none()
    if key in ctx.known_keys:
        findings.add(
            "this invoice was already loaded",
            "issuer.cuit",
            "point_of_sale",
            "document_code",
            "number",
        )
    return findings.result("duplicate", "not loaded before")


CHECKS: tuple[Callable[[_Context], CheckResult], ...] = (
    _required_fields,
    _source_text,
    _type_letter,
    _numbering,
    _type_parties,
    _type_vat,
    _transparency,
    _not_negative,
    _line_amounts,
    _line_sum,
    _total,
    _vat_rates,
    _vat_amounts,
    _contained_vat,
    _issuer_cuit,
    _recipient_cuit,
    _recipient_id,
    _dates,
    _authorization_code,
    _authorization_expiry,
    _qr_code,
    _duplicate,
)


def _document_type(inv: Invoice) -> tuple[Verdict, CheckResult]:
    """Whether these checks know this kind of document. If not, none of the others mean much."""
    name = "document_type"
    code = inv.document_code
    letter = (inv.letter or "").strip().upper()
    if inv.authorization_type is AuthorizationType.CAI:
        why = "a pre-printed invoice (CAI) isn't an electronic one"
    elif code in rules.SUPPORTED_CODES:
        return Verdict.PASSED, CheckResult(
            check=name, outcome=Outcome.PASSED, message=f"invoice {rules.SUPPORTED_CODES[code]}"
        )
    elif code is not None:
        why = f"code {code} is not supported: {rules.UNSUPPORTED_NAMES.get(code, 'other document')}"
    elif letter and letter not in rules.SUPPORTED_CODES.values():
        why = f"type {letter} is not supported"
    else:
        # The letter alone can't tell an invoice from a credit note.
        return Verdict.FAILED, CheckResult(
            check=name,
            outcome=Outcome.FAILED,
            message="the document code is missing, so its type is unknown",
            fields=["document_code"],
        )
    return Verdict.UNSUPPORTED, CheckResult(
        check=name, outcome=Outcome.SKIPPED, message=why, fields=["document_code", "letter"]
    )


def check_invoice(
    invoice: Invoice,
    *,
    today: date,
    known_keys: Collection[InvoiceKey] = frozenset(),
    qr: QrReading | None = None,
) -> CheckReport:
    """Run every check. An invoice may be saved without a person only if `needs_review` is False.

    `qr` is what `read_qr` found in the invoice's file. Without it nothing was cross-checked: an
    invoice typed by hand can still get the verdict `passed`, but it needs review. One that was read
    from a file fails, because then somebody forgot to look for the code.
    """
    verdict, document_type = _document_type(invoice)
    if verdict is not Verdict.PASSED:
        return CheckReport(verdict=verdict, results=[document_type])

    letter = rules.SUPPORTED_CODES[invoice.document_code]
    ctx = _Context(invoice=invoice, letter=letter, today=today, known_keys=known_keys, qr=qr)
    results = [document_type, *(check(ctx) for check in CHECKS)]
    failed = any(r.outcome is Outcome.FAILED for r in results)
    return CheckReport(verdict=Verdict.FAILED if failed else Verdict.PASSED, results=results)
