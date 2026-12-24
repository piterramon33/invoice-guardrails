from decimal import Decimal

import pytest
from pydantic import ValidationError

from invoice_guardrails.models import Invoice
from tests.cases import load


def test_amounts_are_exact_even_from_json_numbers():
    invoice = Invoice.model_validate_json('{"total": 0.1, "net_taxed": 0.2}')
    assert invoice.total + invoice.net_taxed == Decimal("0.3")


def test_separators_are_removed_from_id_numbers():
    invoice = load("a_two_rates", {"recipient.document_number": "20-00000000-1"})
    assert invoice.issuer.cuit == "30000000007"
    assert invoice.recipient.document_number == "20000000001"


def test_an_empty_invoice_is_a_valid_reading():
    assert Invoice().total is None


@pytest.mark.parametrize(
    "json",
    [
        '{"total": "10.123"}',
        '{"total": "NaN"}',
        '{"total": "Infinity"}',
        '{"totall": "10.00"}',
        '{"issue_date": "10/12/2026"}',
        '{"issuer": {"vat_status": "inscripto"}}',
    ],
)
def test_what_does_not_fit_the_schema_is_rejected(json):
    with pytest.raises(ValidationError):
        Invoice.model_validate_json(json)
