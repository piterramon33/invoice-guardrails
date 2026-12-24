"""Loads the hand-written invoices, and applies the changes that break them."""

import json
from datetime import date
from pathlib import Path

from invoice_guardrails.models import Invoice

FOLDER = Path(__file__).parent / "invoices"
TODAY = date(2026, 12, 15)

VALID = sorted(path.stem for path in (FOLDER / "valid").glob("*.json"))
FAILING = json.loads((FOLDER / "failing.json").read_text("utf-8"))


def load(name: str, change: dict | None = None) -> Invoice:
    """A valid invoice, with fields replaced by dotted path: 'items.0.amount'."""
    data = json.loads((FOLDER / "valid" / f"{name}.json").read_text("utf-8"))
    for path, value in (change or {}).items():
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        target = data
        for key in parents:
            target = target[key]
        target[last] = value
    # Through JSON, because that is how invoices will arrive.
    return Invoice.model_validate_json(json.dumps(data))
