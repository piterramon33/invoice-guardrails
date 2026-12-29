"""What ARCA's QR code says, once a decoder has read its text.

An electronic invoice carries a QR code with a link to ARCA's site, and the invoice's main data are
inside the link (QR specification, version 1). This module takes them from the link's text. Nothing
here opens it.

Anyone can print a QR code, so its text is untrusted. It has to be exactly what the specification
describes. Anything else gives a reason instead of data, and the invoice goes to review.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import unquote

from invoice_guardrails.models import AuthorizationType

# Without the last slash, which RG 4892 leaves out when it names the page.
ADDRESSES = frozenset(
    {
        "https://www.arca.gob.ar/fe/qr",  # the specification
        "https://www.afip.gob.ar/fe/qr",  # the specification's example, and RG 4892 art. 1
    }
)
VERSION = 1
UNIDENTIFIED = 99  # RG 1492 table of documents. Its number is 0 (WSFEv1 1419).
AUTHORIZATION_TYPES = {"E": AuthorizationType.CAE, "A": AuthorizationType.CAEA}


@dataclass(frozen=True)
class QrCode:
    """The data in the code. Numbers stay numbers: JSON has no leading zeros to keep."""

    issue_date: date
    issuer_cuit: int
    point_of_sale: int
    document_code: int
    number: int
    total: Decimal
    currency: str
    exchange_rate: Decimal
    recipient: tuple[int, int] | None  # document type and number, if there is one
    authorization_type: AuthorizationType
    authorization_code: int


@dataclass(frozen=True)
class QrReading:
    """What came out of looking for ARCA's code in a file: the code, or why there is none."""

    code: QrCode | None = None
    problem: str | None = None

    def __post_init__(self) -> None:
        if (self.code is None) is (self.problem is None):
            raise ValueError("a reading is either a code or a problem")


class _Broken(Exception):
    """The code is ARCA's by its address, and its data aren't what the specification says."""


def _show(value: object) -> str:
    """Untrusted text in a message: quoted, and never long."""
    text = repr(value)
    return text if len(text) <= 60 else f"{text[:57]}..."


def _split(text: str) -> tuple[str, str]:
    """The address, with scheme and host in lower case, and the query."""
    address, _, query = text.partition("?")
    scheme, _, rest = address.partition("://")
    host, _, path = rest.partition("/")
    return f"{scheme.lower()}://{host.lower()}/{path}".removesuffix("/"), query


def is_from_arca(text: str, addresses: Collection[str] = ADDRESSES) -> bool:
    """Whether the link opens exactly one of these addresses. No prefix or part of one counts."""
    return _split(text)[0] in addresses


def read_codes(texts: Iterable[str], addresses: Collection[str] = ADDRESSES) -> QrReading:
    """The one ARCA code among the texts of a file's QR codes.

    The same code may be repeated, as on an original and its duplicate. Others, such as a payment
    code, are ignored: they say nothing about the invoice.
    """
    texts = list(dict.fromkeys(texts))
    ours = [text for text in texts if is_from_arca(text, addresses)]
    if not ours:
        if texts:
            found = ", ".join(_show(_split(text)[0]) for text in texts[:3])
            return QrReading(problem=f"no QR code opens ARCA's address, only {found}")
        return QrReading(problem="no QR code was found: it's missing, or it can't be read")
    codes = set()
    for text in ours:
        try:
            codes.add(_parse(_split(text)[1]))
        except _Broken as error:
            return QrReading(problem=f"ARCA's QR code is broken: {error}")
    if len(codes) > 1:
        return QrReading(problem=f"the file has {len(codes)} different ARCA QR codes")
    return QrReading(code=codes.pop())


# --- the data -----------------------------------------------------------------------------------


def _parse(query: str) -> QrCode:
    data = _json(query)
    if _number(data, "ver") != VERSION:
        raise _Broken(f"its version is {data['ver']}, and only {VERSION} is known")
    kind = _get(data, "tipoCodAut")
    if not isinstance(kind, str) or kind not in AUTHORIZATION_TYPES:
        raise _Broken(f"tipoCodAut is {_show(kind)}")
    currency = _get(data, "moneda")
    if not isinstance(currency, str) or not re.fullmatch(r"[0-9A-Z]{3}", currency):
        raise _Broken(f"moneda is {_show(currency)}")
    return QrCode(
        issue_date=_date(data, "fecha"),
        issuer_cuit=_number(data, "cuit", 11),
        point_of_sale=_number(data, "ptoVta", 5),
        document_code=_number(data, "tipoCmp", 3),
        number=_number(data, "nroCmp", 8),
        total=_amount(data, "importe", 2),
        currency=currency,
        exchange_rate=_amount(data, "ctz", 6),
        recipient=_recipient(data),
        authorization_type=AUTHORIZATION_TYPES[kind],
        authorization_code=_number(data, "codAut", 14),
    )


def _json(query: str) -> dict:
    values = [v for k, _, v in (part.partition("=") for part in query.split("&")) if k == "p"]
    if len(values) != 1:
        raise _Broken(f"its link has {len(values)} values for p, not one")
    # Codes in the wild leave out the padding, use the URL-safe alphabet, or hold a + that
    # something on the way turned into a space. None of it is ambiguous.
    text = unquote(values[0]).replace(" ", "+").replace("-", "+").replace("_", "/").rstrip("=")
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        data = json.loads(
            raw.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_refuse,
            object_pairs_hook=_once_each,
        )
    except (ValueError, ArithmeticError, RecursionError) as error:
        raise _Broken("its data aren't JSON in Base64") from error
    if not isinstance(data, dict):
        raise _Broken("its data aren't a JSON object")
    return data


def _refuse(name: str) -> None:
    raise _Broken(f"{name} isn't a number")  # NaN and Infinity, which JSON doesn't have


def _once_each(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) < len(pairs):
        raise _Broken("a field appears twice")
    return data


def _get(data: dict, name: str) -> object:
    if name not in data:
        raise _Broken(f"{name} is missing")
    return data[name]


def _number(data: dict, name: str, digits: int = 1) -> int:
    value = _get(data, name)
    # type() and not isinstance(): True is an int.
    if type(value) is not int or not 0 <= value < 10**digits:
        raise _Broken(f"{name} is {_show(value)}")
    return value


def _amount(data: dict, name: str, decimals: int) -> Decimal:
    value = _get(data, name)
    # The size first: 1e999999999 is a valid Decimal, and writing it out takes a gigabyte.
    if type(value) not in (int, Decimal) or not 0 <= value < 10**13:
        raise _Broken(f"{name} is {_show(value)}")
    amount = Decimal(value)
    if amount != round(amount, decimals):
        raise _Broken(f"{name} has more than {decimals} decimals")
    return round(amount, decimals)


def _date(data: dict, name: str) -> date:
    value = _get(data, name)
    try:
        # fromisoformat() alone also takes 20261215 and 2026-W51-2.
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise _Broken(f"{name} is {_show(value)}")


def _recipient(data: dict) -> tuple[int, int] | None:
    """Both fields are optional. Together they name a document, or say there is none."""
    if "tipoDocRec" not in data and "nroDocRec" not in data:
        return None
    kind = _number(data, "tipoDocRec", 2)
    if kind == UNIDENTIFIED and "nroDocRec" not in data:
        return None
    number = _number(data, "nroDocRec", 20)
    if (kind == UNIDENTIFIED) is not (number == 0):
        raise _Broken(f"tipoDocRec {kind} doesn't go with nroDocRec {number}")
    return None if kind == UNIDENTIFIED else (kind, number)
