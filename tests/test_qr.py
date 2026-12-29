"""What an ARCA QR code says, and everything that isn't one. Only text: no file and no network."""

import ast
import base64
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from evals.synthetic import qr as generator
from invoice_guardrails import qr
from invoice_guardrails.models import AuthorizationType
from invoice_guardrails.qr import ADDRESSES, QrCode, QrReading, is_from_arca, read_codes

ARCA = "https://www.arca.gob.ar/fe/qr/?p="
# The JSON of the specification's example.
EXAMPLE = {
    "ver": 1,
    "fecha": "2020-10-13",
    "cuit": 30000000007,
    "ptoVta": 10,
    "tipoCmp": 1,
    "nroCmp": 94,
    "importe": 12100,
    "moneda": "DOL",
    "ctz": 65,
    "tipoDocRec": 80,
    "nroDocRec": 20000000001,
    "tipoCodAut": "E",
    "codAut": 70417054367476,
}
# The text of its QR code, copied from the PDF.
EXAMPLE_LINK = (
    "https://www.afip.gob.ar/fe/qr/?p=eyJ2ZXIiOjEsImZlY2hhIjoiMjAyMC0xMC0xMyIsImN1aXQiOjMwMDAwMDAw"
    "MDA3LCJwdG9WdGEiOjEwLCJ0aXBvQ21wIjoxLCJucm9DbXAiOjk0LCJpbXBvcnRlIjoxMjEwMCwibW9uZWRhIjoiRE9M"
    "IiwiY3R6Ijo2NSwidGlwb0RvY1JlYyI6ODAsIm5yb0RvY1JlYyI6MjAwMDAwMDAwMDEsInRpcG9Db2RBdXQiOiJFIiwi"
    "Y29kQXV0Ijo3MDQxNzA1NDM2NzQ3Nn0="
)
EXAMPLE_CODE = QrCode(
    issue_date=date(2020, 10, 13),
    issuer_cuit=30000000007,
    point_of_sale=10,
    document_code=1,
    number=94,
    total=Decimal("12100.00"),
    currency="DOL",
    exchange_rate=Decimal(65),
    recipient=(80, 20000000001),
    authorization_type=AuthorizationType.CAE,
    authorization_code=70417054367476,
)
LEFT_OUT = object()


def link(raw: str | bytes, start: str = ARCA) -> str:
    raw = raw.encode() if isinstance(raw, str) else raw
    return start + base64.b64encode(raw).decode()


def example(**changes) -> str:
    data = {k: v for k, v in (EXAMPLE | changes).items() if v is not LEFT_OUT}
    return link(json.dumps(data))


def example_with(name: str, literal: str) -> str:
    """The example with one value written as this exact JSON."""
    text = json.dumps(EXAMPLE | {name: "HERE"})
    return link(text.replace('"HERE"', literal))


def test_the_official_example():
    assert read_codes([EXAMPLE_LINK]) == QrReading(code=EXAMPLE_CODE)
    assert read_codes([example()]) == QrReading(code=EXAMPLE_CODE)


# --- the address --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "https://www.arca.gob.ar/fe/qr/",
        "https://www.arca.gob.ar/fe/qr",
        "https://www.afip.gob.ar/fe/qr/",
        "HTTPS://WWW.ARCA.GOB.AR/fe/qr/",
    ],
)
def test_arcas_addresses(address):
    assert read_codes([link(json.dumps(EXAMPLE), address + "?p=")]).code == EXAMPLE_CODE


@pytest.mark.parametrize(
    "address",
    [
        "https://www.arca.gob.ar.example.com/fe/qr/",
        "https://example.com/www.arca.gob.ar/fe/qr/",
        "https://www.arca.gob.ar@example.com/fe/qr/",
        "https://example.com@www.arca.gob.ar/fe/qr/",
        "https://www.arca.gob.ar:8443/fe/qr/",
        "https://www.arca.gob.ar./fe/qr/",
        "https://arca.gob.ar/fe/qr/",
        "https://wwwXarca.gob.ar/fe/qr/",
        "https://www.ar\u0441a.gob.ar/fe/qr/",  # a Cyrillic letter that looks like a c
        "http://www.arca.gob.ar/fe/qr/",
        "https://www.arca.gob.ar/fe/qr/x",
        "https://www.arca.gob.ar/fe/qr//",
        "https://www.arca.gob.ar/fe/QR/",
        "https://www.arca.gob.ar/fe/../fe/qr/",
        "https://www.arca.gob.ar\\@example.com/fe/qr/",
        " https://www.arca.gob.ar/fe/qr/",
        "https://sample.invalid/fe/qr/",
        "//www.arca.gob.ar/fe/qr/",
        "",
    ],
)
def test_no_other_address_counts(address):
    text = link(json.dumps(EXAMPLE), address + "?p=")
    assert not is_from_arca(text)
    reading = read_codes([text])
    assert reading.code is None and "no QR code opens ARCA's address" in reading.problem


def test_the_samples_address_has_to_be_allowed_on_purpose():
    text = link(json.dumps(EXAMPLE), "https://sample.invalid/fe/qr/?p=")
    assert read_codes([text]).code is None
    assert read_codes([text], {"https://sample.invalid/fe/qr"}).code == EXAMPLE_CODE
    assert not any("sample" in address for address in ADDRESSES)


# --- several codes ------------------------------------------------------------------------------

PAYMENT = (
    "00020101021143530016com.mercadolibre0129https://mpago.la/pos/12345675204970053030325802AR"
)


def test_the_same_code_may_be_repeated():
    """On an original and its duplicate, or once with each of ARCA's names."""
    assert read_codes([EXAMPLE_LINK, EXAMPLE_LINK, example()]).code == EXAMPLE_CODE


def test_two_different_codes_go_to_review():
    reading = read_codes([example(), example(nroCmp=95)])
    assert reading == QrReading(problem="the file has 2 different ARCA QR codes")


def test_a_broken_code_is_not_hidden_by_a_good_one():
    assert read_codes([example(), example(cuit="x")]).code is None


def test_other_codes_are_ignored():
    assert read_codes([PAYMENT, example()]).code == EXAMPLE_CODE


def test_another_code_alone_is_not_arcas():
    reading = read_codes([PAYMENT])
    assert reading.code is None and "no QR code opens ARCA's address" in reading.problem


def test_no_code_at_all():
    """Nothing here can tell a missing code from an unreadable one, so the reason says both."""
    assert "missing, or it can't be read" in read_codes([]).problem


def test_what_another_code_says_is_quoted_and_cut():
    problem = read_codes(["x\n\x1b[31m" + "A" * 5000]).problem
    assert len(problem) < 200 and "\n" not in problem and "\x1b" not in problem


# --- Base64 in the wild -------------------------------------------------------------------------


def encoded(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# Its Base64 has a +, a / and padding.
TRICKY = json.dumps(EXAMPLE | {"nota": "~~~???>>>~~???>>"}, ensure_ascii=False)
TRICKY = next(t for t in (TRICKY + " " * n for n in range(3)) if encoded(t).endswith("="))


@pytest.mark.parametrize(
    "change",
    [
        lambda text: text,
        lambda text: text.rstrip("="),
        lambda text: text.replace("+", "-").replace("/", "_"),
        lambda text: text.replace("+", " "),
        lambda text: text.replace("+", "%2B").replace("/", "%2F").replace("=", "%3D"),
        lambda text: text + "&utm_source=x",
    ],
    ids=["as is", "no padding", "URL-safe", "plus as space", "escaped", "another parameter"],
)
def test_harmless_ways_to_write_the_link(change):
    assert set("+/=") <= set(encoded(TRICKY))
    assert read_codes([ARCA + change(encoded(TRICKY))]).code == EXAMPLE_CODE


@pytest.mark.parametrize(
    "text",
    [
        "https://www.arca.gob.ar/fe/qr/",
        "https://www.arca.gob.ar/fe/qr/?",
        "https://www.arca.gob.ar/fe/qr/?P=e30=",
        ARCA,
        ARCA + "!!!!",
        ARCA + "a",
        ARCA + "\u00e9",
        ARCA + EXAMPLE_LINK.partition("?p=")[2][:-9],
        EXAMPLE_LINK + "&p=e30=",
        link(b"\xff\xfe\x00"),
        link("not json"),
        link("[]"),
        link("1"),
        link("null"),
        link("{}"),
        link("[" * 3000),
        link('{"ver":1,"ver":1}'),
        link(json.dumps(EXAMPLE)[:-1] + ', "importe": 1}'),
        link(json.dumps(EXAMPLE) + "{}"),
        link("\ufeff" + json.dumps(EXAMPLE)),
    ],
)
def test_broken_data_end_in_review(text):
    reading = read_codes([text])
    assert reading.code is None and reading.problem.startswith("ARCA's QR code is broken")


# --- the fields ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [name for name in EXAMPLE if not name.endswith("DocRec")])
def test_every_field_is_required(name):
    reading = read_codes([example(**{name: LEFT_OUT})])
    assert reading.problem == f"ARCA's QR code is broken: {name} is missing"


STRANGE = ["null", "true", "false", '""', '"x"', "[]", "{}", "-1", "NaN", "Infinity", "-Infinity"]
STRANGE += ["1e999999999", "1e99999999999999999999", "9" * 30, "9" * 5000, "0.123456789"]


@pytest.mark.parametrize("literal", STRANGE, ids=lambda text: text[:24])
@pytest.mark.parametrize("name", EXAMPLE)
def test_strange_values_end_in_review(name, literal):
    reading = read_codes([example_with(name, literal)])
    assert reading.code is None and len(reading.problem) < 200


@pytest.mark.parametrize(
    ("name", "literal"),
    [
        ("ver", "2"),
        ("ver", "0"),
        ("ver", "1.0"),
        ("ver", '"1"'),
        ("cuit", '"30000000007"'),
        ("cuit", "300000000070"),
        ("ptoVta", "100000"),
        ("ptoVta", "10.0"),
        ("importe", '"12100.00"'),
        ("importe", "12100.001"),
        ("importe", "12100.0000000000000000000000000000000001"),
        ("importe", "10000000000000"),
        ("ctz", "65.1234567"),
        ("moneda", '"dol"'),
        ("moneda", '"DOLAR"'),
        ("moneda", '"DOL\\n"'),
        ("fecha", '"20201013"'),
        ("fecha", '"2020-W42-2"'),
        ("fecha", '"2020-10-13T00:00:00"'),
        ("fecha", '"13/10/2020"'),
        ("fecha", '"2020-02-30"'),
        ("fecha", '"\\uff12020-10-13"'),  # a full-width 2
        ("tipoCodAut", '"e"'),
        ("tipoCodAut", '"I"'),
        ("codAut", "704170543674760"),
        ("tipoDocRec", "800"),
        ("nroDocRec", "0"),
    ],
)
def test_values_the_specification_does_not_allow(name, literal):
    reading = read_codes([example_with(name, literal)])
    assert reading.code is None and reading.problem.startswith("ARCA's QR code is broken")


def test_amounts_are_exact():
    code = read_codes([example_with("importe", "1234567890123.45")]).code
    assert code.total == Decimal("1234567890123.45")
    assert read_codes([example_with("importe", "12100.0000")]).code == EXAMPLE_CODE
    code = read_codes([example_with("ctz", "1465.123456")]).code
    assert code.exchange_rate == Decimal("1465.123456")


@pytest.mark.parametrize(
    ("kind", "number", "recipient"),
    [
        (LEFT_OUT, LEFT_OUT, None),
        (99, 0, None),
        (99, LEFT_OUT, None),
        (96, 30000000, (96, 30000000)),
    ],
)
def test_the_recipient_is_optional(kind, number, recipient):
    reading = read_codes([example(tipoDocRec=kind, nroDocRec=number)])
    assert reading.code.recipient == recipient


@pytest.mark.parametrize(
    ("kind", "number"), [(80, LEFT_OUT), (LEFT_OUT, 20000000001), (99, 30000000), (96, 0)]
)
def test_half_a_recipient_goes_to_review(kind, number):
    assert read_codes([example(tipoDocRec=kind, nroDocRec=number)]).code is None


def test_a_caea_is_told_from_a_cae():
    code = read_codes([example(tipoCodAut="A")]).code
    assert code.authorization_type is AuthorizationType.CAEA


def test_a_reading_is_a_code_or_a_problem():
    for wrong in ({}, {"code": EXAMPLE_CODE, "problem": "x"}):
        with pytest.raises(ValueError, match="either"):
            QrReading(**wrong)


# --- what this must not depend on ---------------------------------------------------------------


def imports(module) -> set[str]:
    tree = ast.parse(Path(module.__file__).read_text("utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    return names | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}


def test_the_reader_and_the_samples_generator_share_no_code():
    """Shared code would make the same mistake on both sides, and the tests would pass."""
    assert not [name for name in imports(qr) if name.startswith("evals")]
    ours = {name for name in imports(generator) if name.startswith("invoice_guardrails")}
    assert ours == {"invoice_guardrails.models"}


def test_nothing_here_can_open_the_link():
    assert imports(qr) == {
        "__future__",
        "base64",
        "collections.abc",
        "dataclasses",
        "datetime",
        "decimal",
        "invoice_guardrails.models",
        "json",
        "re",
        "urllib.parse",
    }
