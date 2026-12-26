"""What Claude fills in, and how it becomes an `Invoice`.

It isn't the `Invoice` schema itself, for two reasons:
- The API allows 16 nullable fields in a schema on these models, and an invoice has over 30. Here
  every field is required: a pair of strings, both empty when the page doesn't show it. Names,
  descriptions and legends are one string, because their text is their value.
- Nothing is lost in between. A value that isn't a number, or a date, is still here to be reported.

Plain code turns the strings into amounts and dates. It never repairs one: what doesn't convert is
missing, keeps the text it came from, and fails the `source_text` check.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from invoice_guardrails.models import AuthorizationType, DocumentType, Invoice, VatStatus

NONE = "none"  # the value of a field with fixed options, when the page doesn't show it


def _options(options: type[VatStatus] | type[DocumentType] | type[AuthorizationType]) -> Any:
    # A plain string with the options in the schema. An answer outside them is reported by the
    # checks, with everything else that was read, instead of throwing the whole reading away.
    return Field(json_schema_extra={"enum": [*(o.value for o in options), NONE]})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Read(_Strict):
    text: str
    value: str


class ReadVatStatus(_Strict):
    text: str
    value: str = _options(VatStatus)


class ReadDocumentType(_Strict):
    text: str
    value: str = _options(DocumentType)


class ReadAuthorizationType(_Strict):
    text: str
    value: str = _options(AuthorizationType)


class ReadIssuer(_Strict):
    name: str
    cuit: Read
    vat_status: ReadVatStatus


class ReadRecipient(_Strict):
    name: str
    document_type: ReadDocumentType
    document_number: Read
    vat_status: ReadVatStatus


class ReadItem(_Strict):
    description: str
    quantity: Read
    unit_price: Read
    discount: Read
    vat_rate: Read
    amount: Read


class ReadVat(_Strict):
    rate: Read
    base: Read
    amount: Read


class ReadTax(_Strict):
    description: str
    amount: Read


class Reading(_Strict):
    """The answer Claude has to give. Same names and nesting as `Invoice`."""

    document_code: Read
    letter: str
    point_of_sale: Read
    number: Read
    issue_date: Read
    service_from: Read
    service_to: Read
    issuer: ReadIssuer
    recipient: ReadRecipient
    currency: Read
    exchange_rate: Read
    items: list[ReadItem]
    subtotal: Read
    net_taxed: Read
    net_untaxed: Read
    exempt: Read
    vat: list[ReadVat]
    other_taxes: list[ReadTax]
    total: Read
    transparency_legend: str
    contained_vat: Read
    contained_indirect_taxes: Read
    monotributo_credit_legend: str
    authorization_type: ReadAuthorizationType
    authorization_code: Read
    authorization_expiry: Read


LEGENDS = ("transparency_legend", "monotributo_credit_legend")


def to_invoice(reading: Reading) -> Invoice:
    """The invoice that was read, with the text of every field in `source_text`."""
    source: dict[str, str] = {}
    data = _plain(reading, "", source)
    while True:
        try:
            return Invoice.model_validate(data | {"source_text": source})
        except ValidationError as error:
            for problem in error.errors():
                *parents, last = problem["loc"]
                target: Any = data
                for key in parents:
                    target = target[key]
                # Out of the invoice, and into its source text, where the checks will find it.
                source.setdefault(".".join(map(str, problem["loc"])), str(target.pop(last)))


def _plain(node: Any, path: str, source: dict[str, str]) -> Any:
    """The same data without the pairs, and without the fields that have no value."""
    if isinstance(node, list):
        return [_plain(row, f"{path}.{i}", source) for i, row in enumerate(node)]
    if isinstance(node, str):
        text = value = node.strip()
    elif "value" in type(node).model_fields:
        text, value = node.text.strip(), node.value.strip()
        if not isinstance(node, Read):
            value = value.lower()  # the API doesn't promise the case of an option
        value = "" if value.lower() == NONE else value
    else:
        fields = {
            name: _plain(getattr(node, name), f"{path}.{name}" if path else name, source)
            for name in type(node).model_fields
        }
        return {name: value for name, value in fields.items() if value is not None}
    if text:
        source[path] = text
    if path in LEGENDS:
        return bool(text)
    return value or None
