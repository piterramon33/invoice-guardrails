"""The QR code an electronic invoice carries (ARCA QR specification, version 1).

The path and the data follow the specification. The host doesn't: a real invoice's code opens ARCA's
site, and scanning a sample must not send made-up invoice data there.
"""

from __future__ import annotations

import base64
import json
from decimal import Decimal

from invoice_guardrails.models import AuthorizationType, DocumentType, Invoice

# RFC 2606 reserves .invalid, so this address can never resolve.
SAMPLE_HOST = "sample.invalid"

# WSFEv1 manual, DocTipo
DOCUMENT_CODES = {
    DocumentType.CUIT: 80,
    DocumentType.CUIL: 86,
    DocumentType.CDI: 87,
    DocumentType.DNI: 96,
}


def payload(invoice: Invoice) -> dict[str, object]:
    """What the QR code says about this invoice, in the order of ARCA's example."""
    data: dict[str, object] = {
        "ver": 1,
        "fecha": invoice.issue_date.isoformat(),
        "cuit": int(invoice.issuer.cuit),
        "ptoVta": invoice.point_of_sale,
        "tipoCmp": invoice.document_code,
        "nroCmp": invoice.number,
        "importe": invoice.total,
        "moneda": invoice.currency,
        "ctz": invoice.exchange_rate or Decimal(1),
    }
    code = DOCUMENT_CODES.get(invoice.recipient.document_type)
    if code and invoice.recipient.document_number:
        data["tipoDocRec"] = code
        data["nroDocRec"] = int(invoice.recipient.document_number)
    data["tipoCodAut"] = "A" if invoice.authorization_type is AuthorizationType.CAEA else "E"
    data["codAut"] = int(invoice.authorization_code)
    return data


def _json(value: object) -> str:
    # Straight from the Decimal's digits: a float could change the last cent.
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return json.dumps(value)


def url(data: dict[str, object], host: str = SAMPLE_HOST) -> str:
    text = "{" + ",".join(f'"{key}":{_json(value)}' for key, value in data.items()) + "}"
    return f"https://{host}/fe/qr/?p={base64.b64encode(text.encode()).decode()}"
