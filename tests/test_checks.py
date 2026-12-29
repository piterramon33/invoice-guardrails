from datetime import date
from decimal import Decimal

import pytest

from invoice_guardrails.checks import CHECKS, InvoiceKey, check_invoice, invoice_key
from invoice_guardrails.models import Outcome, Verdict
from invoice_guardrails.rules import VAT_RATES
from tests.cases import FAILING, TODAY, VALID, load


def check(name: str, change: dict | None = None, **kw):
    return check_invoice(load(name, change), **{"today": TODAY, **kw})


def outcome(report, name: str) -> Outcome:
    return next(r.outcome for r in report.results if r.check == name)


# --- the hand-written invoices ------------------------------------------------------------------


@pytest.mark.parametrize("name", VALID)
def test_valid_invoice_passes(name):
    report = check(name)
    assert report.failed == []
    assert report.verdict is Verdict.PASSED
    # Typed by hand, so there is no file with a QR code. It passes, and it can't be saved like that.
    assert report.needs_review and not report.cross_checked


@pytest.mark.parametrize("case", FAILING, ids=lambda c: c["name"])
def test_broken_invoice_fails_only_the_check_it_breaks(case):
    report = check(case["base"], case["change"])
    assert report.failed == case["fails"]
    assert report.verdict is Verdict.FAILED
    assert report.needs_review
    for result in report.results:
        if result.outcome is Outcome.FAILED:
            assert result.fields, f"{result.check} doesn't say which fields are involved"


def test_every_check_has_an_invoice_that_fails_it():
    covered = {name for case in FAILING for name in case["fails"]}
    checks = {f.__name__.lstrip("_") for f in CHECKS}
    # `duplicate` needs invoices already loaded, so it is tested below. `source_text` needs an
    # invoice read from a page, so it is tested in test_source.py and test_extract.py. `qr_code`
    # needs its file, so it is tested in test_qr_check.py.
    assert checks - covered == {"duplicate", "source_text", "qr_code"}


# --- unsupported documents ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"document_code": 3},  # credit note A
        {"document_code": 2},  # debit note A
        {"document_code": 8, "letter": "B"},
        {"document_code": 13, "letter": "C"},
        {"document_code": 19, "letter": "E"},
        {"document_code": 51},  # A subject to withholding
        {"document_code": 201},  # credit invoice (FCE): same letter A, other rules
        {"document_code": None, "letter": "M"},
        {"document_code": None, "letter": "E"},
        {"authorization_type": "cai"},
    ],
    ids=str,
)
def test_other_documents_are_unsupported_not_failed(change):
    # The total is wrong too: an unsupported document isn't judged by rules that aren't its own.
    report = check("a_two_rates", {**change, "total": "1.00"})
    assert report.verdict is Verdict.UNSUPPORTED
    assert report.failed == []
    assert report.needs_review
    assert [r.check for r in report.results] == ["document_type"]


# --- duplicates ---------------------------------------------------------------------------------


def test_duplicate_is_caught():
    invoice = load("a_two_rates")
    report = check_invoice(invoice, today=TODAY, known_keys={invoice_key(invoice)})
    assert report.failed == ["duplicate"]


def test_same_number_on_another_type_is_not_a_duplicate():
    a, b = load("a_two_rates"), load("b_to_consumer")
    assert (a.issuer.cuit, a.point_of_sale, a.number) == (b.issuer.cuit, b.point_of_sale, b.number)
    assert check_invoice(b, today=TODAY, known_keys={invoice_key(a)}).verdict is Verdict.PASSED


@pytest.mark.parametrize(
    "key",
    [
        InvoiceKey("20000000001", 3, 1, 1289),
        InvoiceKey("30000000007", 4, 1, 1289),
        InvoiceKey("30000000007", 3, 1, 1290),
    ],
)
def test_another_issuer_point_of_sale_or_number_is_not_a_duplicate(key):
    assert check("a_two_rates", known_keys={key}).verdict is Verdict.PASSED


def test_separators_in_the_cuit_do_not_hide_a_duplicate():
    dashes = load("a_two_rates", {"issuer.cuit": "30-00000000-7"})
    plain = load("a_two_rates", {"issuer.cuit": "30000000007"})
    assert invoice_key(dashes) == invoice_key(plain)


# --- rounding -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "passes"),
    [("150000.01", True), ("149999.99", True), ("150000.02", False), ("149999.98", False)],
)
def test_total_may_be_off_by_one_cent(total, passes):
    assert (check("c_services", {"total": total}).verdict is Verdict.PASSED) is passes


@pytest.mark.parametrize(("net", "passes"), [("100.03", True), ("100.04", False)])
def test_line_sum_may_be_off_by_one_cent_per_line(net, passes):
    lines = [{"description": f"Item {i}", "amount": a} for i, a in enumerate(("33.33",) * 2)]
    lines.append({"description": "Item 3", "amount": "33.34"})
    report = check("c_services", {"items": lines, "subtotal": net, "total": net})
    assert (outcome(report, "line_sum") is Outcome.PASSED) is passes


@pytest.mark.parametrize(
    ("vat", "total", "passes"),
    [("21.00", "120.99", True), ("20.99", "120.98", True), ("21.02", "121.01", False)],
)
def test_vat_on_one_line_may_be_off_by_one_cent(vat, total, passes):
    report = check("a_to_monotributo", {"vat.0.amount": vat, "total": total})
    assert (outcome(report, "vat_amounts") is Outcome.PASSED) is passes


@pytest.mark.parametrize(("amount", "passes"), [("333.33", True), ("335.02", False)])
def test_line_amount_allows_for_a_rounded_unit_price(amount, passes):
    # 1,000 units at a real price of 0.33333, printed as 0.33.
    lines = [{"description": "Arandela", "quantity": 1000, "unit_price": "0.33", "amount": amount}]
    report = check("c_services", {"items": lines, "subtotal": amount, "total": amount})
    assert (outcome(report, "line_amounts") is Outcome.PASSED) is passes


def test_line_discount_is_taken_off():
    change = {"items.0.discount": "15000.00", "items.0.amount": "135000.00"}
    change |= {"subtotal": "135000.00", "total": "135000.00"}
    assert check("c_services", change).verdict is Verdict.PASSED


# --- VAT ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("rate", sorted(VAT_RATES))
def test_every_official_rate_is_accepted(rate):
    vat = Decimal(1000) * rate / 100
    change = {
        "items": [{"description": "Item", "vat_rate": str(rate), "amount": "1000.00"}],
        "subtotal": "1000.00",
        "net_taxed": "1000.00",
        "vat": [{"rate": str(rate), "base": "1000.00", "amount": str(vat)}],
        "total": str(1000 + vat),
    }
    assert check("a_to_monotributo", change).verdict is Verdict.PASSED


def test_b_that_also_prints_its_breakdown_must_match_it():
    breakdown = {"net_taxed": "10000.00", "vat": [{"rate": 21, "amount": "2100.00"}]}
    assert check("b_to_consumer", breakdown).verdict is Verdict.PASSED
    wrong = {**breakdown, "net_taxed": "1000.00"}
    assert "total" in check("b_to_consumer", wrong).failed


# --- type B transparency ------------------------------------------------------------------------


def test_transparency_is_not_required_before_april_2025():
    change = {"transparency_legend": False, "contained_vat": None, "contained_indirect_taxes": None}
    before = check("b_to_consumer", {**change, "issue_date": "2025-03-31"})
    assert before.verdict is Verdict.PASSED
    assert outcome(before, "transparency") is Outcome.SKIPPED
    assert check("b_to_consumer", {**change, "issue_date": "2025-04-01"}).failed == ["transparency"]


@pytest.mark.parametrize(
    "change",
    [
        {"contained_indirect_taxes": None},
        {"contained_vat": None, "exempt": "12100.00"},
    ],
    ids=str,
)
def test_missing_zero_lines_are_reported_as_unverified(change):
    report = check("b_to_consumer", change)
    assert outcome(report, "transparency") is Outcome.UNVERIFIED
    assert report.verdict is Verdict.PASSED


# --- dates --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "issued", "today", "passes"),
    [
        ("a_two_rates", "2026-12-20", date(2026, 12, 15), True),
        ("a_two_rates", "2026-12-21", date(2026, 12, 15), False),
        ("a_two_rates", "2027-01-02", date(2026, 12, 30), False),  # another month
        ("c_services", "2026-12-25", date(2026, 12, 15), True),
        ("c_services", "2027-01-02", date(2026, 12, 30), True),
        ("c_services", "2026-12-26", date(2026, 12, 15), False),
    ],
)
def test_issue_date_may_be_a_few_days_ahead(name, issued, today, passes):
    change = {"issue_date": issued, "authorization_expiry": "2027-01-31"}
    report = check(name, change, today=today)
    assert (report.verdict is Verdict.PASSED) is passes


@pytest.mark.parametrize(
    ("expiry", "passes"),
    [("2020-01-01", False), ("2026-12-09", False), ("2026-12-10", True), ("2030-01-01", True)],
)
def test_cae_may_not_expire_before_the_issue_date(expiry, passes):
    report = check("a_two_rates", {"authorization_expiry": expiry})
    assert report.failed == ([] if passes else ["authorization_expiry"])


# --- recipients ---------------------------------------------------------------------------------

BIG = {
    "items.0.unit_price": "10000000.00",
    "items.0.amount": "10000000.00",
    "subtotal": "10000000.00",
    "total": "10000000.00",
    "contained_vat": "1735537.19",
}


@pytest.mark.parametrize(
    "change",
    [
        {"recipient.document_type": "dni", "recipient.document_number": "12345678"},
        {"issue_date": "2026-06-30"},  # before the threshold took effect
    ],
    ids=str,
)
def test_big_sale_to_a_consumer_can_pass(change):
    assert check("b_to_consumer", {**BIG, **change}).verdict is Verdict.PASSED


def test_consumer_threshold_is_in_pesos():
    dollars = {"currency": "DOL", "exchange_rate": "1450.50"}
    assert check("b_to_consumer", dollars).failed == ["recipient_id"]


def test_a_b_to_monotributo_is_not_judged_before_july_2021():
    change = {"recipient.vat_status": "monotributo", "issue_date": "2021-06-30"}
    assert check("b_to_exempt", change).verdict is Verdict.PASSED


# --- an empty reading ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", VALID)
def test_removing_any_field_never_crashes(name):
    """A field nobody could read must end in a report, not an exception."""
    for field in type(load(name)).model_fields:
        if field in ("issuer", "recipient"):
            change = {field: {}}
        elif field in ("items", "vat", "other_taxes"):
            change = {field: []}
        elif field in ("transparency_legend", "monotributo_credit_legend"):
            change = {field: False}
        else:
            change = {field: None}
        assert check(name, change).results


# --- misreads -----------------------------------------------------------------------------------


def _numbers(node, path=""):
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        here = f"{path}.{key}" if path else str(key)
        if isinstance(value, dict | list):
            yield from _numbers(value, here)
        elif isinstance(value, Decimal):
            yield here, value


@pytest.mark.parametrize("name", VALID)
def test_every_amount_misread_by_a_peso_is_caught(name):
    """The exceptions are listed in the README: nothing else on the page contradicts them."""
    uncheckable = {"exchange_rate"}
    if name == "b_to_consumer":  # its lines don't show their VAT rate
        uncheckable |= {"contained_vat", "contained_indirect_taxes"}
    missed = set()
    for path, value in _numbers(load(name).model_dump()):
        if path in uncheckable or path.endswith("discount"):
            continue
        if check(name, {path: str(value + 1)}).verdict is Verdict.PASSED:
            missed.add(path)
    assert missed == set()
