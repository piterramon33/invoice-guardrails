import pytest

from invoice_guardrails.cuit import is_valid_cuit

# From ARCA's own documents: the QR specification and the country table of RG 1492.
ARCA_CUITS = [
    "30000000007",
    "20000000001",
    "50000003015",
    "55000003017",
    "50000004380",
    "55000004382",
    "50000001497",
    "50000002256",
]


@pytest.mark.parametrize("cuit", ARCA_CUITS)
def test_accepts_cuits_printed_by_arca(cuit):
    assert is_valid_cuit(cuit)


@pytest.mark.parametrize("cuit", ARCA_CUITS)
def test_rejects_every_other_check_digit(cuit):
    others = [cuit[:10] + str(d) for d in range(10) if str(d) != cuit[10]]
    assert not any(is_valid_cuit(other) for other in others)


@pytest.mark.parametrize("cuit", ARCA_CUITS)
def test_rejects_any_single_misread_digit(cuit):
    for i, original in enumerate(cuit):
        for digit in "0123456789":
            if digit != original:
                assert not is_valid_cuit(cuit[:i] + digit + cuit[i + 1 :])


def test_no_check_digit_exists_when_the_remainder_is_one():
    # 2*5 + 1*2 = 12, and 12 % 11 = 1: the check digit would have to be 10.
    assert not any(is_valid_cuit("2000000001" + str(d)) for d in range(10))


@pytest.mark.parametrize("cuit", ["", "3000000000", "300000000077", "3000000000a", "３0000000007"])
def test_rejects_anything_but_eleven_digits(cuit):
    assert not is_valid_cuit(cuit)
