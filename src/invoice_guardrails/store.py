"""Where files, invoices and the audit trail are kept.

Postgres in production. The same code runs on SQLite, which the quick tests use.

Three things are up to the database, because a check in Python can lose a race:
- The same file is only taken once: its hash is unique.
- The same invoice is only saved once: `saved_key` is unique, and only a saved invoice has one.
- Two people can't both decide on an invoice: every change names the version it was based on.

Nothing is ever deleted. Events are only added, and the app's Postgres role can't change them.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    Engine,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    RowMapping,
    String,
    Table,
    Text,
    create_engine,
    insert,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError

from invoice_guardrails.checks import InvoiceKey


class Status(StrEnum):
    PROCESSING = "processing"  # being read right now
    FAILED = "failed"  # it couldn't be read, and the same file may be sent again
    NEEDS_REVIEW = "needs_review"
    SAVED = "saved"
    REJECTED = "rejected"


# What may follow each status. A decision is final: nothing leaves saved or rejected.
NEXT = {
    Status.PROCESSING: {
        Status.PROCESSING,  # taken over
        Status.FAILED,
        Status.NEEDS_REVIEW,
        Status.SAVED,
    },
    Status.FAILED: {Status.PROCESSING},
    Status.NEEDS_REVIEW: {Status.NEEDS_REVIEW, Status.SAVED, Status.REJECTED},
    Status.SAVED: set(),
    Status.REJECTED: set(),
}

# After this long, whoever was reading a file must have died. It has to be well over what the
# longest call to Claude can take (`desk.CALL_TIMEOUT`), or the same file could be paid for twice.
ABANDONED_AFTER = timedelta(minutes=15)

# Postgres can't hold this character in a text, so nothing there has it, and asking is an error.
NUL = "\0"

# "Leave it as it is", which isn't the same as None, "there is none".
_KEEP: Any = object()

metadata = MetaData()
documents = Table(
    "documents",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("sha256", String(64), nullable=False, unique=True),
    Column("file", LargeBinary, nullable=False),
    Column("status", String(16), nullable=False, index=True),
    Column("version", Integer, nullable=False),
    # As JSON made by Pydantic, which writes amounts as text. No amount is ever a float.
    Column("invoice", JSON(none_as_null=True)),
    Column("report", JSON(none_as_null=True)),
    Column("problem", Text),
    Column("saved_key", Text, unique=True),
    Column("uploaded_by", String(64), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "status IN ('processing', 'failed', 'needs_review', 'saved', 'rejected')",
        name="known_status",
    ),
    CheckConstraint("(status = 'saved') = (saved_key IS NOT NULL)", name="saved_has_a_key"),
)
events = Table(
    "events",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("document_id", String(32), ForeignKey("documents.id"), nullable=False, index=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("actor", String(64), nullable=False),  # the name of an API key
    Column("action", String(32), nullable=False),
    Column("detail", JSON(none_as_null=True)),
)


class Conflict(Exception):
    """Somebody else changed the document first. Nothing was written."""


class AlreadySaved(Exception):
    """Another document already holds this invoice. Nothing was written."""


@dataclass(frozen=True)
class Document:
    id: str
    sha256: str
    status: Status
    version: int
    invoice: dict | None
    report: dict | None
    problem: str | None
    uploaded_by: str
    received_at: datetime
    updated_at: datetime


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite drops the zone


def _document(row: RowMapping) -> Document:
    values = {name: row[name] for name in Document.__dataclass_fields__}
    values["status"] = Status(row["status"])
    for name in ("received_at", "updated_at"):
        values[name] = _utc(row[name])
    return Document(**values)


def _key_text(key: InvoiceKey) -> str:
    return "/".join(str(part) for part in key)


# Everything but the file, which can take megabytes.
_COLUMNS = [documents.c[name] for name in Document.__dataclass_fields__]


class Store:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @classmethod
    def from_url(cls, url: str) -> Store:
        return cls(create_engine(url, pool_pre_ping=True, hide_parameters=True))

    def create_tables(self) -> None:
        metadata.create_all(self.engine)

    # --- reading ------------------------------------------------------------------------------

    def get(self, document_id: str) -> Document | None:
        if NUL in document_id:
            return None
        return self._one(documents.c.id == document_id)

    def file(self, document_id: str) -> bytes | None:
        with self.engine.connect() as conn:
            query = select(documents.c.file).where(documents.c.id == document_id)
            return conn.execute(query).scalar_one_or_none()

    def waiting(self, limit: int = 50) -> list[Document]:
        """What needs review, the oldest first."""
        query = (
            select(*_COLUMNS)
            .where(documents.c.status == Status.NEEDS_REVIEW)
            .order_by(documents.c.received_at, documents.c.id)
            .limit(limit)
        )
        with self.engine.connect() as conn:
            return [_document(row) for row in conn.execute(query).mappings()]

    def history(self, document_id: str) -> list[dict]:
        query = select(events).where(events.c.document_id == document_id).order_by(events.c.id)
        with self.engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [
            {"at": _utc(r["at"]), **{k: r[k] for k in ("actor", "action", "detail")}} for r in rows
        ]

    def is_saved(self, key: InvoiceKey) -> bool:
        if NUL in _key_text(key):
            return False
        with self.engine.connect() as conn:
            query = select(documents.c.id).where(documents.c.saved_key == _key_text(key))
            return conn.execute(query).first() is not None

    def _one(self, condition: object) -> Document | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(*_COLUMNS).where(condition)).mappings().one_or_none()
        return _document(row) if row else None

    # --- writing ------------------------------------------------------------------------------

    def take(self, file: bytes, actor: str) -> tuple[Document, bool]:
        """The file's document, and whether the caller is now the one who must read it.

        A file sent again gets its first answer, and isn't read or paid for twice. The exceptions
        are a file that couldn't be read, and a reading abandoned halfway.
        """
        now = datetime.now(UTC)
        sha256 = hashlib.sha256(file).hexdigest()
        document_id = uuid.uuid4().hex
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    insert(documents).values(
                        id=document_id,
                        sha256=sha256,
                        file=file,
                        status=Status.PROCESSING,
                        version=1,
                        uploaded_by=actor,
                        received_at=now,
                        updated_at=now,
                    )
                )
                self._add_event(conn, document_id, now, actor, "uploaded", {"sha256": sha256})
            return self.get(document_id), True
        except IntegrityError:
            existing = self._one(documents.c.sha256 == sha256)
            if existing is None:
                raise
        abandoned = (
            existing.status is Status.PROCESSING and now - existing.updated_at > ABANDONED_AFTER
        )
        if existing.status is not Status.FAILED and not abandoned:
            return existing, False
        try:
            return self.change(existing, Status.PROCESSING, actor, "retried", problem=None), True
        except Conflict:
            return self.get(existing.id), False

    def change(
        self,
        document: Document,
        status: Status,
        actor: str,
        action: str,
        *,
        invoice: Mapping | None = _KEEP,
        report: Mapping | None = _KEEP,
        problem: str | None = _KEEP,
        key: InvoiceKey | None = None,
        detail: Mapping | None = None,
    ) -> Document:
        """The document's next version and the event that explains it, or neither.

        What isn't given stays as it was.
        """
        if status not in NEXT[document.status]:
            raise ValueError(f"a document can't go from {document.status} to {status}")
        invoice = document.invoice if invoice is _KEEP else invoice
        report = document.report if report is _KEEP else report
        problem = document.problem if problem is _KEEP else problem
        now = datetime.now(UTC)
        values = {
            "status": status,
            "version": document.version + 1,
            "invoice": invoice,
            "report": report,
            "problem": problem,
            "saved_key": _key_text(key) if key else None,
            "updated_at": now,
        }
        same = (documents.c.id == document.id) & (documents.c.version == document.version)
        try:
            with self.engine.begin() as conn:
                if conn.execute(update(documents).where(same).values(**values)).rowcount != 1:
                    raise Conflict(document.id)
                self._add_event(
                    conn,
                    document.id,
                    now,
                    actor,
                    action,
                    {
                        "status": status,
                        "invoice": invoice,
                        "report": report,
                        "problem": problem,
                        **(detail or {}),
                    },
                )
        except IntegrityError as error:
            if key is not None and self.is_saved(key):
                raise AlreadySaved(document.id) from error
            raise
        return self.get(document.id)

    @staticmethod
    def _add_event(conn, document_id, at, actor, action, detail) -> None:
        conn.execute(
            insert(events).values(
                document_id=document_id, at=at, actor=actor, action=action, detail=detail
            )
        )
