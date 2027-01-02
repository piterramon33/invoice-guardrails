"""A value is only accepted if its source text says it."""

from datetime import date
from decimal import Decimal

import pytest

from evals.synthetic.dataset import build
from evals.synthetic.layouts import STYLES
from evals.synthetic.printing import printed
from invoice_guardrails.models import DocumentType, Invoice
from invoice_guardrails.source import dates_in, numbers_in, supports
from tests.cases import check_read, load


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("12.100,00", Decimal("12100.00")),
        ("12100,00", Decimal("12100")),
        ("12,100.00", Decimal("12100")),
        ("$ 1.234.567,89", Decimal("1234567.89")),
        ("1 234,50", Decimal("1234.5")),
        ("0,33333", Decimal("0.33333")),
        ("1.234", Decimal("1234")),
        ("1.234", Decimal("1.234")),
        ("1.234.567", Decimal("1234567")),
        ("IVA 10,5% sobre 2.000,00", Decimal("10.5")),
        ("IVA 10,5% sobre 2.000,00", Decimal("2000")),
        ("-150,00", Decimal("-150")),
        ("(150,00)", Decimal("-150")),
        ("COD. 01", 1),
        ("0003-00001234", 3),
        ("0003-00001234", 1234),
        ("15/12/2026", date(2026, 12, 15)),
        ("15-12-26", date(2026, 12, 15)),
        ("2026-12-15", date(2026, 12, 15)),
        ("01/11/2026 al 30/11/2026", date(2026, 11, 30)),
        ("CUIT: 30-00000000-7", "30000000007"),
        ("DNI: 30.000.000", "30000000"),
        ("Doc.: EX0000001", "EX0000001"),
        ("CUIT", DocumentType.CUIT),
        ("CUIT 30-00000014-7 | IVA Responsable Inscripto", "30000000147"),
        ("DNI 30 000 000", "30000000"),
        ("CAE 99999887425940 20/12/2026", "99999887425940"),
        ("Ferretería (Casa Central) S.A.", "Ferretería (Casa Central) S.A."),
    ],
)
def test_a_value_its_text_says(text, value):
    assert supports(text, value)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("12.100,00", Decimal("12010.00")),
        ("12.100,00", Decimal("12.1")),
        ("12.100,00", Decimal("1210000")),
        ("12.1?0,00", Decimal("12100")),
        ("2?0,00", Decimal("0")),
        ("0003-0000?234", 3),
        ("Ferreter?a Ficticia", "Ferreter?a Ficticia"),
        ("150,00", Decimal("-150")),
        ("total", Decimal("0")),
        ("0003-00001234", 1243),
        ("03/04/2026", date(2026, 3, 4)),
        ("31/02/2026", date(2026, 2, 28)),
        ("CAE N°: 9999912345678", "99999123456780"),
        ("30-00000000-7", "30000000006"),
        ("30-00000000-7", "3000000000"),
        ("12,00", "1"),
        ("12,00", "sNaN"),
        ("12,00", "\0"),
    ],
)
def test_a_value_its_text_does_not_say(text, value):
    assert not supports(text, value)


def test_nothing_is_read_into_text_without_it():
    assert numbers_in("sin cargo") == set() and dates_in("a convenir") == set()


def as_read(case) -> Invoice:
    """The sample as a perfect reading of its page would give it."""
    text = printed(case.invoice, STYLES[case.layout])
    text["point_of_sale"] = text["number"]
    text["authorization_type"] = "CAE N°"
    if "recipient.document_number" in text:
        text["recipient.document_type"] = text["recipient.document_number"]
    for i, line in enumerate(case.invoice.vat):
        if line.base is not None:
            text[f"vat.{i}.base"] = text[f"vat.{i}.rate"]
    return case.invoice.model_copy(update={"source_text": text})


@pytest.mark.parametrize("case", build(), ids=lambda c: c.id)
def test_a_perfect_reading_of_every_sample_agrees_with_its_text(case):
    """Mistakes on the page included: this check judges the reading, not the invoice."""
    report = check_read(as_read(case))
    outcomes = {r.check: (r.outcome, r.message) for r in report.results}
    if case.verdict != "unsupported":
        assert outcomes["source_text"][0] == "passed", outcomes["source_text"]


def test_an_invoice_that_was_not_read_from_a_page_is_not_judged():
    (result,) = [r for r in check_read(load("a_two_rates")).results if r.check == "source_text"]
    assert result.outcome == "skipped"


@pytest.mark.parametrize(
    ("text", "passes"),
    [
        ("Exento", True),
        ("EXENTA", True),
        ("No Gravado", True),
        ("IVA Exento", True),
        ("(Exento)", True),
        ("(21%)", False),
        ("2?", False),
        ("21%", False),
        ("10,5", False),
        ("Exento 21%", False),
        ("s/d", False),
    ],
)
def test_a_line_may_say_why_it_has_no_rate(text, passes):
    """The first paid run stopped five invoices here, and had read them right."""
    case = next(c for c in build() if c.id == "clean-a_dollars-modern")
    invoice = as_read(case)
    (i,) = [i for i, item in enumerate(invoice.items) if item.vat_rate is None]
    invoice.source_text[f"items.{i}.vat_rate"] = text
    assert check_read(invoice).failed == ([] if passes else ["source_text"])


def test_a_currency_code_does_not_have_to_be_printed():
    case = next(c for c in build() if c.id == "clean-a_dollars-modern")
    euros = as_read(case).model_copy(update={"currency": "060"})
    euros.source_text["currency"] = "Euro"
    assert check_read(euros).failed == []


def test_a_wrong_total_fixed_in_silence_is_caught():
    """The page says one thing and the value another that adds up. Only the text gives it away."""
    case = next(c for c in build() if c.id == "trap-total_swapped")
    honest = as_read(case)
    assert check_read(honest).failed == ["total"]
    parts = [honest.net_taxed, *(line.amount for line in honest.vat)]
    fixed = honest.model_copy(update={"total": sum(parts)})
    assert check_read(fixed).failed == ["source_text"]
