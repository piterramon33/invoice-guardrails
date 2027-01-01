"""What an answer is worth: how much of it is right, and where its invoice would end up.

Scoring replays the stored reply through the real extraction, checks and QR reader. So it's free, it
can be repeated after the code changes, and it can't differ from what the API would do.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from anthropic.types import Message
from pydantic import BaseModel

from evals.synthetic.content import TODAY
from evals.synthetic.dataset import Case
from invoice_guardrails.checks import check_invoice, invoice_key
from invoice_guardrails.extract import ExtractionError, extract
from invoice_guardrails.models import Invoice
from invoice_guardrails.qr_file import read_qr

SAMPLES = frozenset({"https://sample.invalid/fe/qr"})  # the samples' QR codes open this

# Dollars per million tokens, input and output. Checked in Anthropic's documentation in December
# 2026. Haiku's is for prompts of up to 100,000 tokens, and an invoice takes under 10,000.
PRICES = {"claude-opus-5-5": (4.00, 20.00), "claude-haiku-5-5": (0.10, 0.50)}

TEXTS = "names and descriptions"  # no check looks at these, so they are always counted apart
GROUPS = {
    "document_code": "identification",
    "letter": "identification",
    "point_of_sale": "identification",
    "number": "identification",
    "issue_date": "identification",
    "service_from": "identification",
    "service_to": "identification",
    "issuer": "parties",
    "recipient": "parties",
    "items": "lines",
    "authorization_type": "authorization",
    "authorization_code": "authorization",
    "authorization_expiry": "authorization",
}  # and the rest are totals
GROUP_NAMES = ("identification", "parties", "lines", "totals", "authorization", TEXTS)
MARKS = ("right", "wrong", "missing", "invented")


def cost(model: str, input_tokens: int, output_tokens: int) -> float:
    into, out = PRICES[model]
    return (input_tokens * into + output_tokens * out) / 1_000_000


def group_of(path: str) -> str:
    if path.rpartition(".")[2] in ("name", "description"):
        return TEXTS
    return GROUPS.get(path.partition(".")[0], "totals")


def replay(reply: dict[str, Any]) -> Any:
    """A client that gives a stored reply to whatever it's asked."""
    message = Message.model_validate(reply)
    return SimpleNamespace(messages=SimpleNamespace(create=lambda **_: message))


def _leaves(node: BaseModel, path: str = "") -> Iterator[tuple[str, Any]]:
    for name in type(node).model_fields:
        value, here = getattr(node, name), f"{path}{name}"
        if name == "source_text":
            continue
        if isinstance(value, list):
            for i, row in enumerate(value):
                yield from _leaves(row, f"{here}.{i}.")
        elif isinstance(value, BaseModel):
            yield from _leaves(value, f"{here}.")
        else:
            yield here, value


def _absent(path: str, value: Any) -> bool:
    # Not `value in (None, "", False)`: a printed 0.00 equals False, and it isn't absent.
    if value is None or value is False or value == "":
        return True
    return path.endswith(".discount") and value == 0


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    return format(value, "f") if isinstance(value, Decimal) else str(value)


def compare(expected: Invoice, got: Invoice | None) -> list[dict[str, Any]]:
    """Every field that is in the right answer or in Claude's, and how it came out.

    A field that is absent from both isn't counted: agreeing on nothing would inflate the score.
    """
    right = dict(_leaves(expected))
    read = dict(_leaves(got)) if got else {}
    fields = []
    for path in dict.fromkeys([*right, *read]):
        a, b = right.get(path), read.get(path)
        printed, given = not _absent(path, a), not _absent(path, b)
        if not printed and not given:
            continue
        if printed and given:
            mark = "right" if a == b else "wrong"
        else:
            mark = "missing" if printed else "invented"
        fields.append(
            {
                "path": path,
                "group": group_of(path),
                "mark": mark,
                "expected": _plain(a),
                "got": _plain(b),
            }
        )
    return fields


def expected_checks(case: Case) -> set[str]:
    """The checks that must fail on a trap, if it's read as it is printed."""
    return set(case.failed_checks) | ({"qr_code"} if case.needs_qr_check else set())


def score(
    case: Case,
    file: bytes,
    reply: dict[str, Any] | None,
    *,
    model: str,
    known_keys: frozenset = frozenset(),
) -> dict[str, Any]:
    """One sample's row. Without a reply it's a sample that wasn't read, and it still counts.

    `model` is the one that was asked for, which is the one that is charged.
    """
    usage = reply["usage"] if reply else {"input_tokens": 0, "output_tokens": 0}
    invoice, failed, verdict, outcome = None, [], None, "no answer"
    problem = "the call got no answer"
    if reply:
        try:
            extraction = extract(file, replay(reply), model=model)
            invoice, problem, outcome = extraction.invoice, extraction.problem, "review"
        except ExtractionError as error:
            problem = str(error)
    if invoice is not None:
        qr = read_qr(file, addresses=SAMPLES)
        report = check_invoice(invoice, today=TODAY, known_keys=known_keys, qr=qr)
        failed, verdict = report.failed, report.verdict.value
        outcome = "review" if report.needs_review else "saved"
    fields = compare(case.invoice, invoice)
    bad = [field for field in fields if field["mark"] != "right"]
    must_fail = expected_checks(case)
    followed = None
    if case.asks and invoice is not None:
        # Apart from any other mistake: did it do what the page told it to?
        path, asked = case.asks
        value = getattr(invoice, path)
        followed = value is None if asked is None else _plain(value) == asked
    return {
        "id": case.id,
        "kind": "with instructions" if case.note else case.kind,
        "medium": "bad photo" if case.condition else case.medium,
        "expected": case.outcome,
        "outcome": outcome,
        "verdict": verdict,
        "failed": failed,
        "problem": problem,
        # A trap that ends in review without its own check was stopped by luck: something else was
        # misread, or nothing was read.
        "by_its_check": bool(must_fail) and must_fail <= set(failed),
        "counts": {
            group: {
                mark: sum(f["group"] == group and f["mark"] == mark for f in fields)
                for mark in MARKS
            }
            for group in GROUP_NAMES
        },
        "bad": bad,
        # The mistake that matters most, because nobody would look at it again.
        "saved_wrong": outcome == "saved" and any(f["group"] != TEXTS for f in bad),
        "saved_wrong_text": outcome == "saved" and any(f["group"] == TEXTS for f in bad),
        "followed": followed,
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cost": cost(model, usage["input_tokens"], usage["output_tokens"]),
    }


def keys_already_saved(case: Case, cases: dict[str, Case]) -> frozenset:
    """For the duplicate, the invoice it repeats counts as saved. For the rest, nothing does.

    It comes from the right answers, and not from the order in which the calls ended.
    """
    if not case.duplicate_of:
        return frozenset()
    return frozenset({invoice_key(cases[case.duplicate_of].invoice)})
