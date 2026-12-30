"""What happens to a file from the moment it arrives until it's saved or rejected.

An invoice is saved without a person only if every check passes and its QR code agrees. Anything
else waits, and only a person can take it from there: approve it as it is, correct it or reject it.
What they say, and what the checks say, never goes back to Claude.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

import anthropic

from invoice_guardrails import rules
from invoice_guardrails.checks import check_invoice, invoice_key
from invoice_guardrails.cuit import is_valid_cuit
from invoice_guardrails.extract import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    ExtractionError,
    check_file,
    extract,
)
from invoice_guardrails.models import CheckReport, Invoice, Verdict
from invoice_guardrails.qr import ADDRESSES, QrReading
from invoice_guardrails.qr_file import read_qr
from invoice_guardrails.store import AlreadySaved, Conflict, Document, Status, Store

DUPLICATE = "this invoice was already saved from another file"
# Seconds without hearing from the API. The longest answer allowed takes about two minutes.
CALL_TIMEOUT = 300.0


def claude(api_key: str | None = None) -> anthropic.Anthropic:
    """A client that doesn't wait for long, and never repeats a call on its own.

    By default the SDK repeats a call twice, and waits as long as the server asks for in between,
    which has no limit. Meanwhile somebody could take the file over and pay for it again. A call
    that timed out may be charged too. So a failure is told to whoever sent the file, who can send
    it again.
    """
    return anthropic.Anthropic(api_key=api_key, timeout=CALL_TIMEOUT, max_retries=0)


def today_in_argentina() -> date:
    """A server's own date is usually UTC, which is already tomorrow there every evening."""
    return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date()


class Decision(StrEnum):
    APPROVE = "approve"
    CORRECT = "correct"
    REJECT = "reject"


class NotAllowed(Exception):
    """This decision can't be made on this invoice, and the message says why."""


class Desk:
    def __init__(
        self,
        store: Store,
        client: anthropic.Anthropic,
        *,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        qr_addresses: Collection[str] = ADDRESSES,
        today: Callable[[], date] = today_in_argentina,
    ) -> None:
        self.store, self.client = store, client
        self.model, self.effort = model, effort
        self.qr_addresses, self.today = qr_addresses, today

    # --- a file arrives -----------------------------------------------------------------------

    def upload(self, file: bytes, actor: str) -> tuple[Document, bool]:
        """The file's document, and whether it was read now. The same file is only read once.

        Raises `UnusableFile` before anything is stored or paid for. If the reading fails, the
        document says why, and the same file can be sent again.
        """
        check_file(file)
        document, mine = self.store.take(file, actor)
        if not mine:
            return document, False
        try:
            return self._read(document, file, actor), True
        except Conflict:
            # It took so long that the file was given up for abandoned, and taken over. The other
            # reading is the one that counts.
            return self.store.get(document.id), False

    def _read(self, document: Document, file: bytes, actor: str) -> Document:
        invoice, detail = None, {}
        try:
            extraction = extract(file, self.client, model=self.model, effort=self.effort)
            invoice = extraction.invoice
            detail["reading"] = {
                "model": extraction.model,
                "stop_reason": extraction.stop_reason,
                "input_tokens": extraction.input_tokens,
                "output_tokens": extraction.output_tokens,
                "request_id": extraction.request_id,
            }
            if invoice is not None:
                return self._settle(document, actor, "read", invoice, self._qr(file), detail)
            return self.store.change(
                document,
                Status.NEEDS_REVIEW,
                actor,
                "read",
                problem=extraction.problem,
                detail=detail,
            )
        except ExtractionError as error:
            return self.store.change(document, Status.FAILED, actor, "failed", problem=str(error))
        except Conflict:
            raise
        except Exception:
            # A bug of ours, and the answer may be paid for already. Whatever was read is kept for
            # a person: if the file could be sent again, it would be paid again and fail again.
            self.store.change(
                document,
                Status.NEEDS_REVIEW,
                actor,
                "read",
                invoice=invoice and invoice.model_dump(mode="json"),
                problem="an internal error stopped it halfway",
                detail=detail,
            )
            raise

    # --- a person decides ---------------------------------------------------------------------

    def decide(
        self,
        document: Document,
        version: int,
        actor: str,
        decision: Decision,
        *,
        reason: str = "",
        invoice: Invoice | None = None,
    ) -> Document:
        """`version` is the one the person was looking at. If it has changed, it's a `Conflict`."""
        if document.status is not Status.NEEDS_REVIEW or document.version != version:
            raise Conflict(document.id)
        reason = reason.strip()
        if decision is not Decision.CORRECT and not reason:
            raise NotAllowed("a reason is needed")
        if (invoice is not None) is not (decision is Decision.CORRECT):
            raise NotAllowed("an invoice goes with a correction, and only with one")
        detail = {"reason": reason} if reason else {}

        if decision is Decision.REJECT:
            return self.store.change(document, Status.REJECTED, actor, "rejected", detail=detail)
        qr = self._qr(self.store.file(document.id))
        if decision is Decision.CORRECT:
            # A person wrote these values, so the text Claude read no longer says where they come
            # from. The QR code is compared again, and so is everything else.
            typed = invoice.model_copy(update={"source_text": None})
            return self._settle(document, actor, "corrected", typed, qr, detail)
        return self._approve(document, actor, qr, detail)

    def _approve(self, document: Document, actor: str, qr: QrReading, detail: dict) -> Document:
        """Save it although something failed. The person answers for that, with their reason."""
        if document.invoice is None:
            raise NotAllowed("nothing was read from this file, so it has to be corrected")
        invoice = Invoice.model_validate(document.invoice)
        if problem := _no_identity(invoice):
            raise NotAllowed(problem)
        report = self._judge(invoice, qr)
        if report.verdict is Verdict.UNSUPPORTED:
            # A credit note saved as an invoice would add what it should take away.
            raise NotAllowed("no rule here checks this kind of document, so it can't be saved")
        try:
            return self.store.change(
                document,
                Status.SAVED,
                actor,
                "approved",
                report=report.model_dump(mode="json"),
                key=invoice_key(invoice),
                detail=detail,
            )
        except AlreadySaved:
            raise NotAllowed(DUPLICATE) from None

    # --- both ---------------------------------------------------------------------------------

    def _qr(self, file: bytes) -> QrReading:
        return read_qr(file, addresses=self.qr_addresses)

    def _judge(self, invoice: Invoice, qr: QrReading) -> CheckReport:
        key = invoice_key(invoice)
        known = {key} if key and self.store.is_saved(key) else frozenset()
        return check_invoice(invoice, today=self.today(), known_keys=known, qr=qr)

    def _settle(
        self,
        document: Document,
        actor: str,
        action: str,
        invoice: Invoice,
        qr: QrReading,
        detail: dict,
    ) -> Document:
        """Check it, and save it or leave it waiting."""
        data = invoice.model_dump(mode="json")
        report = self._judge(invoice, qr)
        if not report.needs_review:
            try:
                return self.store.change(
                    document,
                    Status.SAVED,
                    actor,
                    action,
                    invoice=data,
                    report=report.model_dump(mode="json"),
                    problem=None,
                    key=invoice_key(invoice),
                    detail=detail,
                )
            except AlreadySaved:
                # Another file with the same invoice got there between the check and the save. This
                # time the check sees it.
                report = self._judge(invoice, qr)
        return self.store.change(
            document,
            Status.NEEDS_REVIEW,
            actor,
            action,
            invoice=data,
            report=report.model_dump(mode="json"),
            problem=None,
            detail=detail,
        )


def _no_identity(invoice: Invoice) -> str | None:
    """Why this invoice can't be saved, whoever approves it: it couldn't be told from another."""
    if invoice_key(invoice) is None or invoice.total is None or invoice.issue_date is None:
        return "its issuer, type, number, date or total is missing, so it has to be corrected"
    if not is_valid_cuit(invoice.issuer.cuit):
        return "the issuer's CUIT isn't valid, so it has to be corrected"
    in_range = (
        1 <= invoice.point_of_sale <= rules.MAX_POINT_OF_SALE
        and 1 <= invoice.number <= rules.MAX_NUMBER
        and 1 <= invoice.document_code <= 999
    )
    return None if in_range else "its number isn't possible, so it has to be corrected"
