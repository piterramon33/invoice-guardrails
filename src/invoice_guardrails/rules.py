"""ARCA's rules as constants, each with where it comes from.

The README has the URL behind every short name used here:
RG 1415    what an invoice must show, who issues A, B and C, and how they are numbered
RG 4291    electronic invoices and the CAE
RG 5614    consumer tax transparency (Law 27.743)
RG 1492    tables of codes, such as the kinds of identity document
WSFEv1     developer manual of the web service that authorizes invoices, by field or number
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from invoice_guardrails.models import DocumentType, VatStatus

# --- what identifies a recipient (RG 1492 table of documents, also DocTipo in WSFEv1) -------------

# The other codes are old provincial ids, which the schema calls OTHER.
DOCUMENT_TYPES = {
    80: DocumentType.CUIT,
    86: DocumentType.CUIL,
    87: DocumentType.CDI,
    94: DocumentType.PASSPORT,
    96: DocumentType.DNI,
}

# --- document types (ARCA table "Tipos de Comprobantes") ---------------------------------------

SUPPORTED_CODES = {1: "A", 6: "B", 11: "C"}

# Only to name the document in the message: any code outside SUPPORTED_CODES is unsupported.
UNSUPPORTED_NAMES = {
    2: "debit note A",
    3: "credit note A",
    4: "receipt A",
    7: "debit note B",
    8: "credit note B",
    9: "receipt B",
    12: "debit note C",
    13: "credit note C",
    15: "receipt C",
    19: "export invoice (E)",
    20: "export debit note (E)",
    21: "export credit note (E)",
    51: "invoice A subject to withholding",
    52: "debit note A subject to withholding",
    53: "credit note A subject to withholding",
}

# RG 1415 Annex II A V.4
MAX_POINT_OF_SALE = 99998
MAX_NUMBER = 99999999

# --- who may issue and receive each type (RG 1415 arts. 15 and 16) -----------------------------

ISSUERS = {
    "A": {VatStatus.RESPONSABLE_INSCRIPTO},
    "B": {VatStatus.RESPONSABLE_INSCRIPTO},
    "C": {VatStatus.MONOTRIBUTO, VatStatus.EXENTO, VatStatus.NO_ALCANZADO},
}
# Art. 16 defines C by its issuer alone, so its recipient isn't restricted.
RECIPIENTS = {
    "A": {VatStatus.RESPONSABLE_INSCRIPTO, VatStatus.MONOTRIBUTO},
    "B": {
        VatStatus.EXENTO,
        VatStatus.NO_ALCANZADO,
        VatStatus.CONSUMIDOR_FINAL,
        VatStatus.NO_CATEGORIZADO,
    },
}
# RG 5003/2021 changed the rule for Monotributo buyers. The earlier one wasn't read, so invoices
# before this date aren't judged on it.
MONOTRIBUTO_GETS_A_FROM = date(2021, 7, 1)

# RG 1415 Annex II A II.d.2, as replaced by RG 5866/2026. Earlier thresholds aren't covered.
CONSUMER_ID_THRESHOLD = Decimal("10000000")
CONSUMER_ID_FROM = date(2026, 7, 1)

# --- VAT ---------------------------------------------------------------------------------------

# ARCA table "Operación / Condición IVA". 21, 27 and 10.5 are also in art. 28 of the VAT law.
VAT_RATES = {Decimal(r) for r in ("0", "2.5", "5", "10.5", "21", "27")}
MAX_VAT_RATE = max(VAT_RATES)

# RG 5614 art. 6. The first date binds only "empresas grandes", which an invoice doesn't reveal.
TRANSPARENCY_FROM = date(2025, 4, 1)

# --- amounts -----------------------------------------------------------------------------------

# WSFEv1 accepts a relative error up to 0.01% OR an absolute one up to 0.01. Only the absolute
# half is used: 0.01% of a 10,000,000 invoice is 1,000 pesos, enough to hide a misread digit.
CENT = Decimal("0.01")

LOCAL_CURRENCY = "PES"

# --- dates and authorization -------------------------------------------------------------------

# RG 4291 art. 9 and WSFEv1 CbteFch: an invoice may be dated after the day it was authorized.
MAX_DAYS_AHEAD = 5
MAX_DAYS_AHEAD_SERVICES = 10

# QR specification, field codAut
AUTHORIZATION_CODE_DIGITS = 14
