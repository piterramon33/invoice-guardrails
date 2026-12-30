"""The HTTP API. Every endpoint but /health needs a key.

    uvicorn invoice_guardrails.api:app

A file is sent as the body of the request, not as a form, so its name, which can carry a hint, never
arrives.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from invoice_guardrails.auth import find_caller, parse_api_keys
from invoice_guardrails.checks import check_invoice
from invoice_guardrails.config import Settings
from invoice_guardrails.desk import Decision, Desk, NotAllowed, claude
from invoice_guardrails.extract import MAX_BYTES, UnusableFile, check_file
from invoice_guardrails.models import CheckReport, CheckResult, Invoice, Verdict
from invoice_guardrails.store import Conflict, Document, Status, Store

_bearer = HTTPBearer(auto_error=False, description="A key from INVOICE_API_KEYS")
# The documentation only describes the API. Any other address needs a key, even one that doesn't
# exist.
PUBLIC = {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
MAX_JSON_BYTES = 1_000_000  # an invoice typed by hand, with thousands of lines
NO_KEY = "Missing or unknown API key. Send it as 'Authorization: Bearer <key>'."
CHALLENGE = {"WWW-Authenticate": "Bearer"}


class Gate:
    """Checks the key and limits the size before anything reads a request's body.

    FastAPI reads a JSON body whole, and only then asks who is calling. Without this, anybody could
    make the server hold as much as they cared to send.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] not in PUBLIC:
            kind, _, key = Headers(scope=scope).get("authorization", "").partition(" ")
            known = kind.lower() == "bearer" and find_caller(scope["app"].state.api_keys, key)
            if not known:
                refusal = JSONResponse({"detail": NO_KEY}, 401, CHALLENGE)
                return await refusal(scope, receive, send)
        limit = MAX_BYTES if scope["path"] == "/invoices" else MAX_JSON_BYTES
        received = 0

        async def limited() -> Message:
            nonlocal received
            message = await receive()
            # What arrives, and not what Content-Length says: it can lie, or be missing.
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, f"The request is over {limit / 1_000_000:g} MB.")
            return message

        await self.app(scope, limited, send)


class DocumentOut(BaseModel):
    """A file and what is known about it."""

    id: str
    status: Status
    version: int = Field(description="Send it back with a decision")
    problem: str | None = Field(description="Why there is no invoice, if there is none")
    verdict: Verdict | None = Field(description="What the checks say, if there is an invoice")
    failed: list[str] = Field(description="The checks that failed")
    cross_checked: bool = Field(description="Whether it agrees with its QR code")
    invoice: Invoice | None
    checks: list[CheckResult]
    uploaded_by: str
    received_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, document: Document) -> DocumentOut:
        report = CheckReport.model_validate(document.report) if document.report else None
        return cls(
            id=document.id,
            status=document.status,
            version=document.version,
            problem=document.problem,
            verdict=report.verdict if report else None,
            failed=report.failed if report else [],
            cross_checked=bool(report and report.cross_checked),
            invoice=document.invoice,
            checks=report.results if report else [],
            uploaded_by=document.uploaded_by,
            received_at=document.received_at,
            updated_at=document.updated_at,
        )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(description="The version you were looking at")
    decision: Decision
    reason: str = Field(default="", max_length=2000, description="Needed to approve or reject")
    invoice: Invoice | None = Field(default=None, description="The whole invoice, to correct it")


class CheckOut(BaseModel):
    verdict: Verdict
    failed: list[str]
    checks: list[CheckResult]


class EventOut(BaseModel):
    at: datetime
    actor: str
    action: str
    detail: dict[str, Any] | None


def require_key(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    """The name of the caller's key. The gate already checked it, and this says whose it is."""
    keys = request.app.state.api_keys
    caller = find_caller(keys, credentials.credentials) if credentials else None
    if caller is None:
        raise HTTPException(401, NO_KEY, headers=CHALLENGE)
    return caller


def get_desk(request: Request) -> Desk:
    return request.app.state.desk


Caller = Annotated[str, Depends(require_key)]
TheDesk = Annotated[Desk, Depends(get_desk)]


def get_document(document_id: str, desk: TheDesk) -> Document:
    document = desk.store.get(document_id)
    if document is None:
        raise HTTPException(404, "There is no such document.")
    return document


TheDocument = Annotated[Document, Depends(get_document)]

# Every endpoint goes here, so a new one needs a key unless somebody decides otherwise.
router = APIRouter(dependencies=[Depends(require_key)])


_FILE = {"schema": {"type": "string", "format": "binary"}}


@router.post(
    "/invoices",
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                kind: _FILE for kind in ("application/pdf", "image/jpeg", "image/png", "image/webp")
            },
        }
    },
    responses={
        200: {"description": "This file was already read. Here is its first answer"},
        202: {"description": "This file is being read right now"},
        413: {"description": "Too big"},
        415: {"description": "Not a PDF, a JPEG, a PNG or a WebP"},
        502: {"description": "Claude's API failed. The same file can be sent again"},
    },
)
async def upload(
    request: Request, response: Response, caller: Caller, desk: TheDesk
) -> DocumentOut:
    """Read an invoice with Claude, check it, and save it or leave it for a person. A paid call."""
    file = await request.body()
    try:
        document, read_now = await run_in_threadpool(desk.upload, file, caller)
    except UnusableFile as error:
        raise HTTPException(415, f"The file can't be read: {error}.") from error
    if document.status is Status.FAILED:
        raise HTTPException(502, f"The invoice wasn't read: {document.problem}. Try again later.")
    if not read_now:
        response.status_code = 202 if document.status is Status.PROCESSING else 200
    return DocumentOut.of(document)


@router.get("/invoices/{document_id}")
def show(document: TheDocument) -> DocumentOut:
    return DocumentOut.of(document)


@router.get("/invoices/{document_id}/file", response_class=Response)
def show_file(document: TheDocument, desk: TheDesk) -> Response:
    """The file as it was sent."""
    file = desk.store.file(document.id)
    kind = check_file(file)
    return Response(
        file,
        media_type=kind,
        headers={
            # Somebody else wrote this file. A browser should save it, and not guess its type.
            "Content-Disposition": f'attachment; filename="{document.id}.{kind.split("/")[1]}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/invoices/{document_id}/history")
def history(document: TheDocument, desk: TheDesk) -> list[EventOut]:
    """Everything that happened to it, who did it, and what it said at each step."""
    return desk.store.history(document.id)


@router.get("/review")
def review(desk: TheDesk, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[DocumentOut]:
    """What is waiting for a person, the oldest first."""
    return [DocumentOut.of(document) for document in desk.store.waiting(limit)]


@router.post(
    "/review/{document_id}",
    responses={
        409: {"description": "Somebody else decided first, or it isn't waiting"},
        422: {"description": "This decision can't be made on this invoice"},
    },
)
def decide(body: DecisionIn, document: TheDocument, caller: Caller, desk: TheDesk) -> DocumentOut:
    """Approve it as it is, correct it or reject it. A correction is checked like any invoice."""
    try:
        after = desk.decide(
            document,
            body.version,
            caller,
            body.decision,
            reason=body.reason,
            invoice=body.invoice,
        )
    except Conflict as error:
        raise HTTPException(409, "It changed since you saw it, or it isn't waiting.") from error
    except NotAllowed as error:
        raise HTTPException(422, f"That can't be done: {error}.") from error
    return DocumentOut.of(after)


@router.post("/check")
def check(invoice: Invoice, desk: TheDesk) -> CheckOut:
    """Run the checks on an invoice you type. Nothing is read, saved or compared with a QR code."""
    report = check_invoice(invoice, today=desk.today())
    return CheckOut(verdict=report.verdict, failed=report.failed, checks=report.results)


def build_desk(settings: Settings) -> Desk:
    key = settings.anthropic_api_key
    client = claude((key.get_secret_value() or None) if key else None)
    store = Store.from_url(settings.database_url.get_secret_value())
    return Desk(store, client, model=settings.model, effort=settings.effort)


def create_app(desk: Desk | None = None, api_keys: str | None = None) -> FastAPI:
    """The app. The tests give both; otherwise they come from the settings when it starts."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if desk is None or api_keys is None:
            settings = Settings()
            app.state.desk = build_desk(settings)
            app.state.api_keys = parse_api_keys(settings.api_keys.get_secret_value())
        else:
            app.state.desk, app.state.api_keys = desk, parse_api_keys(api_keys)
        yield
        app.state.desk.store.engine.dispose()

    app = FastAPI(
        title="Invoice extraction with guardrails",
        version="0.1.0",
        description="Claude reads Argentine invoices, plain code checks every number, and anything "
        "that fails goes to a person.",
        lifespan=lifespan,
    )

    app.add_middleware(Gate)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(router)
    return app


app = create_app()
