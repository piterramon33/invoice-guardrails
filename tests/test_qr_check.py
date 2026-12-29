"""The invoice against its QR code, field by field, and then every sample from its file."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from evals.synthetic.dataset import build
from invoice_guardrails.checks import check_invoice, invoice_key
from invoice_guardrails.models import AuthorizationType, DocumentType, Outcome, Verdict
from invoice_guardrails.qr import QrReading, read_codes
from invoice_guardrails.qr_file import read_qr
from tests.cases import TODAY, VALID, agreeing, check_read, load
from tests.test_source import as_read

CASES = build()
BY_ID = {case.id: case for case in CASES}
SAMPLES = {"https://sample.invalid/fe/qr"}  # allowed here, and rejected by default
# The invoice's field for each one in the code. Written here, so the tests don't ask the check.
FIELDS = {
    "fecha": "issue_date",
    "cuit": "issuer.cuit",
    "ptoVta": "point_of_sale",
    "tipoCmp": "document_code",
    "nroCmp": "number",
    "importe": "total",
    "moneda": "currency",
    "ctz": "exchange_rate",
    "tipoDocRec": "recipient.document_type",
    "nroDocRec": "recipient.document_number",
    "tipoCodAut": "authorization_type",
    "codAut": "authorization_code",
}


def result(report, name="qr_code"):
    return next(r for r in report.results if r.check == name)


def sample(case_id="clean-a_dollars-modern"):
    """A perfect reading, and what its own QR code says."""
    case = BY_ID[case_id]
    return as_read(case), read_codes([case.qr_url], SAMPLES)


def changed(invoice, path: str, value):
    """The invoice with one field misread, by dotted path."""
    parent, _, name = path.rpartition(".")
    if not parent:
        return invoice.model_copy(update={name: value})
    part = getattr(invoice, parent).model_copy(update={name: value})
    return invoice.model_copy(update={parent: part})


# --- a file nobody looked at --------------------------------------------------------------------


@pytest.mark.parametrize("name", VALID)
def test_an_invoice_typed_by_hand_says_it_was_not_cross_checked(name):
    report = check_invoice(load(name), today=TODAY)
    assert report.verdict is Verdict.PASSED and result(report).outcome is Outcome.SKIPPED
    assert not report.cross_checked and report.needs_review


def test_an_invoice_read_from_a_file_cannot_pass_if_its_code_was_forgotten():
    invoice, _ = sample()
    report = check_invoice(invoice, today=TODAY)
    assert report.failed == ["qr_code"] and report.needs_review
    assert "nobody looked" in result(report).message


def test_only_agreeing_with_the_code_lets_it_through():
    invoice, reading = sample()
    report = check_invoice(invoice, today=TODAY, qr=reading)
    assert report.verdict is Verdict.PASSED and report.cross_checked and not report.needs_review


def test_a_file_without_a_usable_code_gives_the_readers_reason():
    invoice, _ = sample()
    report = check_invoice(invoice, today=TODAY, qr=QrReading(problem="why not"))
    assert report.failed == ["qr_code"] and result(report).message == "why not"


def test_agreeing_does_not_make_up_for_another_check():
    invoice = as_read(BY_ID["trap-total_swapped"])
    report = check_read(invoice)
    assert report.cross_checked and report.failed == ["total"] and report.needs_review


def test_an_unsupported_document_is_not_cross_checked():
    report = check_read(as_read(BY_ID["unsupported-credit_note_a"]))
    assert report.verdict is Verdict.UNSUPPORTED
    assert not report.cross_checked and report.needs_review


# --- one field at a time ------------------------------------------------------------------------

MISREAD = {
    "issue_date": date(2026, 12, 1),
    "issuer.cuit": "30000000007",
    "point_of_sale": 8,
    "document_code": 11,
    "number": 7,
    "total": Decimal("1.00"),
    "currency": "060",
    "exchange_rate": Decimal("1.5"),
    "recipient.document_type": DocumentType.CUIL,
    "recipient.document_number": "20000000001",
    "authorization_type": AuthorizationType.CAEA,
    "authorization_code": "99999999999999",
}


def test_every_field_of_the_code_is_misread_once():
    assert set(MISREAD) == set(FIELDS.values())


@pytest.mark.parametrize("field", MISREAD)
def test_a_misread_field_is_caught_and_named(field):
    invoice, reading = sample()
    report = check_invoice(changed(invoice, field, MISREAD[field]), today=TODAY, qr=reading)
    assert result(report).outcome is Outcome.FAILED and result(report).fields == [field]
    assert report.needs_review


@pytest.mark.parametrize("field", MISREAD)
def test_a_missing_field_is_not_filled_in_from_the_code(field):
    invoice, reading = sample()
    invoice = changed(invoice, field, None)
    before = invoice.model_dump()
    report = check_invoice(invoice, today=TODAY, qr=reading)
    assert report.needs_review and invoice.model_dump() == before
    if field != "document_code":  # without it no other check runs
        assert result(report).fields == [field]
        assert f"{field} is missing" in result(report).message


@pytest.mark.parametrize("case_id", ["clean-a_dollars-modern", "clean-a_long-classic"])
@pytest.mark.parametrize("field", ["number", "point_of_sale", "total", "authorization_code"])
def test_any_single_misread_digit_is_caught(case_id, field):
    invoice, reading = sample(case_id)
    value = getattr(invoice, field)
    text = str(value)
    for i, old in enumerate(text):
        for new in "0123456789":
            if old.isdigit() and new != old:
                wrong = type(value)(text[:i] + new + text[i + 1 :])
                report = check_invoice(changed(invoice, field, wrong), today=TODAY, qr=reading)
                assert field in result(report).fields, wrong


def test_what_no_other_check_can_catch():
    """The README's list. Without the code, each of these would have been saved."""
    invoice, reading = sample()
    swapped = {"point_of_sale": invoice.number, "number": invoice.point_of_sale}
    for wrong in (
        changed(invoice, "authorization_code", "99999999999999"),
        changed(invoice, "exchange_rate", invoice.exchange_rate + 90),
        changed(invoice, "issue_date", date(2026, 12, 1)),
        changed(invoice, "number", invoice.number + 1),
        changed(invoice, "point_of_sale", invoice.point_of_sale + 1),
        changed(invoice, "currency", "060"),
        invoice.model_copy(update=swapped),
    ):
        # As if its text said the same, which is what a misread of both looks like.
        blind = wrong.model_copy(update={"source_text": None})
        assert check_invoice(blind, today=TODAY).failed == []
        assert check_invoice(blind, today=TODAY, qr=reading).failed == ["qr_code"]


def test_the_message_has_both_values():
    invoice, reading = sample()
    report = check_invoice(changed(invoice, "total", Decimal("12.5")), today=TODAY, qr=reading)
    message = result(report).message
    assert "total is 12.50, and the QR code says " in message
    assert f"{invoice.total:f}" in message


# --- pesos and the recipient --------------------------------------------------------------------


def with_code(reading, **changes) -> QrReading:
    return QrReading(code=replace(reading.code, **changes))


@pytest.mark.parametrize(
    ("printed", "in_code", "agrees"),
    [
        (None, "1", True),
        ("1", "1", True),
        ("1.00", "1.000000", True),
        (None, "1465.5", False),
        ("1465.5", "1", False),
        ("0", "1", False),
    ],
)
def test_an_invoice_in_pesos_has_rate_one(printed, in_code, agrees):
    invoice, reading = sample("clean-a_simple-classic")
    invoice = changed(invoice, "exchange_rate", printed and Decimal(printed))
    reading = with_code(reading, exchange_rate=Decimal(in_code))
    found = result(check_invoice(invoice, today=TODAY, qr=reading))
    assert found.fields == ([] if agrees else ["exchange_rate"])


def test_an_invoice_in_dollars_needs_its_rate():
    invoice, reading = sample()
    invoice = changed(invoice, "exchange_rate", None)
    reading = with_code(reading, exchange_rate=Decimal(1))
    assert result(check_invoice(invoice, today=TODAY, qr=reading)).fields == ["exchange_rate"]


@pytest.mark.parametrize(
    ("kind", "number", "in_code", "fields"),
    [
        (None, None, None, []),
        ("dni", "30000000", (96, 30000000), []),
        ("dni", "030000000", (96, 30000000), []),
        ("passport", "123456", (94, 123456), []),
        ("other", "123456", (91, 123456), []),
        # Only one side names a recipient: a person looks.
        ("dni", "30000000", None, ["number"]),
        (None, None, (96, 30000000), ["type", "number"]),
        # The same person can't have two documents here.
        ("dni", "30000000", (96, 30000001), ["number"]),
        ("cuit", "30000000", (96, 30000000), ["type"]),
        ("other", "123456", (94, 123456), ["type"]),
        ("passport", "AB123456", (94, 123456), ["number"]),
    ],
)
def test_the_recipients_document(kind, number, in_code, fields):
    invoice, reading = sample("clean-b_consumer-modern")
    invoice = changed(invoice, "recipient.document_type", kind and DocumentType(kind))
    invoice = changed(invoice, "recipient.document_number", number)
    found = result(check_invoice(invoice, today=TODAY, qr=with_code(reading, recipient=in_code)))
    assert found.fields == [f"recipient.document_{name}" for name in fields]


@pytest.mark.parametrize("text", ["9" * 6000, "", "0", "x", "-1", "1e9", "\u0663", "\0"])
def test_strange_ids_never_break_the_comparison(text):
    invoice, reading = sample()
    for field in ("issuer.cuit", "recipient.document_number", "authorization_code"):
        report = check_invoice(changed(invoice, field, text), today=TODAY, qr=reading)
        assert field in result(report).fields


def test_a_code_that_agrees_with_an_invoice_agrees_with_no_other():
    clean = [case for case in CASES if case.kind == "clean"]
    codes = [agreeing(case.invoice) for case in clean]
    for i, case in enumerate(clean):
        for j, reading in enumerate(codes):
            report = check_invoice(case.invoice, today=TODAY, qr=reading)
            assert report.cross_checked is (i == j)


# --- every sample, from its file ----------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_sample_ends_as_its_answer_says(case, sample_file):
    """The real file, with the expected answer in place of Claude's reading."""
    reading = read_qr(sample_file(case).read_bytes(), addresses=SAMPLES)
    known = {invoice_key(BY_ID[case.duplicate_of].invoice)} if case.duplicate_of else set()
    report = check_invoice(as_read(case), today=TODAY, known_keys=known, qr=reading)

    assert report.needs_review is (case.outcome == "review")
    if case.qr in ("missing", "unreadable"):
        assert reading.problem == "no QR code was found: it's missing, or it can't be read"
    else:
        assert reading.code == read_codes([case.qr_url], SAMPLES).code is not None
    if case.verdict == "unsupported":
        assert report.verdict is Verdict.UNSUPPORTED
        return
    by_qr = {"qr_code"} if case.qr != "match" else set()
    assert set(report.failed) == set(case.failed_checks) | by_qr
    assert set(result(report).fields) == {FIELDS[name] for name in case.qr_differs}


def test_the_samples_are_not_taken_for_arcas_by_default(sample_file):
    case = BY_ID["clean-a_mixed-modern"]
    reading = read_qr(sample_file(case).read_bytes())
    assert reading.code is None and "sample.invalid" in reading.problem
