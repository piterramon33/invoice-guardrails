"""The invoice schema, and the shape of a check report.

The schema describes what is printed on the page, not what should be there. A field that is not
on the invoice, or can't be read, is None: a missing CAE has to reach the checks as missing, not
be guessed. That is why almost everything is optional here and required in `checks.py`.

Amounts are Decimal end to end. A float can't hold 0.10 exactly, and these checks compare cents.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _strip_separators(value: object) -> object:
    """'30-00000000-7' and '30.000.000' are printed that way; only the digits identify anyone."""
    return re.sub(r"[\s.\-]", "", value) if isinstance(value, str) else value


# 13 integer digits and 2 decimals is what ARCA's web service and QR code accept for amounts.
Money = Annotated[Decimal, Field(max_digits=15, decimal_places=2)]
# Quantities and unit prices are often printed with more than two decimals.
Precise = Annotated[Decimal, Field(max_digits=20, decimal_places=8)]
Rate = Annotated[Decimal, Field(ge=0, le=100, description="Percentage: 21 means 21%")]
IdNumber = Annotated[str, BeforeValidator(_strip_separators)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VatStatus(StrEnum):
    """Standing before VAT, as printed for the issuer and the recipient."""

    RESPONSABLE_INSCRIPTO = "responsable_inscripto"
    MONOTRIBUTO = "monotributo"  # includes the "social" and "promovido" variants
    EXENTO = "exento"
    NO_ALCANZADO = "no_alcanzado"  # printed as "No responsable" or "No alcanzado"
    CONSUMIDOR_FINAL = "consumidor_final"
    NO_CATEGORIZADO = "no_categorizado"


class DocumentType(StrEnum):
    CUIT = "cuit"
    CUIL = "cuil"
    CDI = "cdi"
    DNI = "dni"
    PASSPORT = "passport"
    OTHER = "other"


class AuthorizationType(StrEnum):
    CAE = "cae"
    CAEA = "caea"
    CAI = "cai"  # pre-printed paper invoices, which carry no QR code


class Issuer(_Model):
    name: str | None = None
    cuit: IdNumber | None = None
    vat_status: VatStatus | None = None


class Recipient(_Model):
    name: str | None = None
    document_type: DocumentType | None = None
    document_number: IdNumber | None = None
    vat_status: VatStatus | None = None


class LineItem(_Model):
    description: str | None = None
    quantity: Precise | None = None
    unit_price: Precise | None = None
    discount: Money = Field(default=Decimal(0), description="Amount taken off this line")
    vat_rate: Rate | None = None
    amount: Money | None = Field(
        default=None, description="Line total as printed: before VAT on A, final on B and C"
    )


class VatLine(_Model):
    rate: Rate | None = None
    base: Money | None = Field(default=None, description="Net amount taxed at this rate")
    amount: Money | None = None


class OtherTax(_Model):
    description: str | None = None
    amount: Money | None = None


class Invoice(_Model):
    # Identification
    document_code: int | None = Field(default=None, description="Printed as 'Código Nº' or 'COD.'")
    letter: str | None = None
    point_of_sale: int | None = None
    number: int | None = None
    issue_date: date | None = None
    service_from: date | None = None
    service_to: date | None = None

    issuer: Issuer = Field(default_factory=Issuer)
    recipient: Recipient = Field(default_factory=Recipient)

    # Money
    currency: str | None = Field(
        default=None, pattern=r"^[0-9A-Z]{3}$", description="ARCA code: PES, DOL, ..."
    )
    exchange_rate: Precise | None = None
    items: list[LineItem] = Field(default_factory=list)
    subtotal: Money | None = Field(
        default=None, description="Before VAT on A, VAT included on B, plain sum on C"
    )
    net_taxed: Money | None = Field(default=None, description="Importe neto gravado")
    net_untaxed: Money | None = Field(default=None, description="Importe neto no gravado")
    exempt: Money | None = Field(default=None, description="Importe exento")
    vat: list[VatLine] = Field(default_factory=list)
    other_taxes: list[OtherTax] = Field(default_factory=list)
    total: Money | None = None

    # Consumer tax transparency (Law 27.743). Both amounts are already inside the total.
    transparency_legend: bool = False
    contained_vat: Money | None = Field(default=None, description="IVA Contenido")
    contained_indirect_taxes: Money | None = Field(
        default=None, description="Otros Impuestos Nacionales Indirectos"
    )
    monotributo_credit_legend: bool = Field(
        default=False, description="The Law 27.618 legend an A to a Monotributo buyer must carry"
    )

    # Authorization
    authorization_type: AuthorizationType | None = None
    authorization_code: IdNumber | None = None
    authorization_expiry: date | None = None

    # The text each field was read from, by path: 'issuer.cuit', 'items.0.amount'. A person can
    # compare the two at a glance, and the `source_text` check compares them always. None when the
    # invoice wasn't read from a page, as with one typed by hand.
    source_text: dict[str, str] | None = None


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    # The rule doesn't apply to this invoice, or its input is missing and `required_fields` or
    # another check already failed for that.
    SKIPPED = "skipped"
    # ARCA's documentation doesn't settle the rule, so it is reported and never decides anything.
    UNVERIFIED = "unverified"


class CheckResult(_Model):
    check: str
    outcome: Outcome
    message: str
    fields: list[str] = Field(default_factory=list)


class Verdict(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


class CheckReport(_Model):
    verdict: Verdict
    results: list[CheckResult]

    @property
    def cross_checked(self) -> bool:
        """Whether the invoice was compared with its QR code, and agrees with it."""
        return any(r.check == "qr_code" and r.outcome is Outcome.PASSED for r in self.results)

    @property
    def needs_review(self) -> bool:
        """Whether a person has to look before it's saved.

        The verdict isn't enough. Without a file there is no QR code to compare, and the checks can
        all pass on an invoice whose date or CAE is wrong.
        """
        return not (self.verdict is Verdict.PASSED and self.cross_checked)

    @property
    def failed(self) -> list[str]:
        return [r.check for r in self.results if r.outcome is Outcome.FAILED]
