"""The API from the outside: what is saved, what waits, and what a person may do about it.

Claude is a fake that knows the right answer to each file, and counts how often it's asked.
"""

import base64
import json
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anthropic
import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from evals.synthetic.dataset import build
from evals.synthetic.generate import write
from invoice_guardrails import desk as desk_module
from invoice_guardrails import extract as extract_module
from invoice_guardrails.api import MAX_JSON_BYTES, build_desk, create_app
from invoice_guardrails.config import Settings
from invoice_guardrails.desk import CALL_TIMEOUT, Desk
from invoice_guardrails.extract import MAX_BYTES
from invoice_guardrails.store import ABANDONED_AFTER, Store, documents
from tests.cases import TODAY
from tests.test_extract import FakeClient, answer_for

CASES = {case.id: case for case in build()}
ANA, JUAN = "a" * 24, "j" * 24
CLEAN, OTHER = "clean-a_mixed-modern", "clean-a_simple-classic"
WRONG_TOTAL, WRONG_CAE = "trap-total_swapped", "trap-qr_cae"


class FakeClaude:
    """Answers each file with what it was told, and remembers every request."""

    def __init__(self):
        self.answers, self.asked = {}, []
        self.messages = SimpleNamespace(create=self.create)
        self.wait = None

    def teach(self, file: bytes, answer="", **kwargs):
        self.answers[base64.b64encode(file).decode()] = FakeClient(answer, **kwargs)

    def create(self, **kwargs):
        self.asked.append(kwargs)
        if self.wait:
            self.wait()
        (block, _) = kwargs["messages"][0]["content"]
        return self.answers[block["source"]["data"]].create(**kwargs)


class Office:
    """The API with two people's keys, and the samples."""

    def __init__(self, store, folder):
        self.claude, self.store, self.folder = FakeClaude(), store, folder
        self.desk = Desk(
            store,
            self.claude,
            qr_addresses={"https://sample.invalid/fe/qr"},
            today=lambda: TODAY,
        )
        self.http = TestClient(create_app(self.desk, f"ana:{ANA},juan:{JUAN}"))

    def file(self, case_id: str) -> bytes:
        """A sample's file, whose right answer Claude now knows."""
        file = write(CASES[case_id], self.folder).read_bytes()
        self.claude.teach(file, answer_for(CASES[case_id]))
        return file

    def call(self, method: str, path: str, key: str = ANA, **kwargs):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return self.http.request(method, path, headers=headers, **kwargs)

    def upload(self, file: bytes, key: str = ANA):
        return self.call("POST", "/invoices", key, content=file)

    def decide(self, document: dict, decision: str, key: str = JUAN, **body):
        body = {"version": document["version"], "decision": decision} | body
        return self.call("POST", f"/review/{document['id']}", key, json=body)

    def show(self, document: dict) -> dict:
        return self.call("GET", f"/invoices/{document['id']}").json()

    def history(self, document: dict) -> list[dict]:
        return self.call("GET", f"/invoices/{document['id']}/history").json()


@pytest.fixture
def office(store, tmp_path):
    office = Office(store, tmp_path)
    with office.http:
        yield office


# --- keys ---------------------------------------------------------------------------------------


def test_everything_but_health_needs_a_key(office):
    assert office.call("GET", "/health", key="").json() == {"status": "ok"}
    paths = office.http.get("/openapi.json").json()["paths"]
    assert len(paths) == 8
    for path, methods in paths.items():
        for method in methods:
            if path != "/health":
                url = path.replace("{document_id}", "x")
                for key in ("", "wrong", ANA[:-1]):
                    answer = office.call(method.upper(), url, key)
                    assert answer.status_code == 401, (method, path)
                    assert answer.headers["WWW-Authenticate"] == "Bearer"
    assert office.call("GET", "/whatever", key="").status_code == 401
    assert office.call("GET", "/whatever").status_code == 404
    assert not office.claude.asked


def send_raw(app, path: str, headers: dict, chunks: int, size: int) -> tuple[int, int]:
    """The answer to a request sent chunk by chunk, and how many chunks the app asked for."""
    asked, sent = 0, []

    async def receive():
        nonlocal asked
        asked += 1
        return {"type": "http.request", "body": b" " * size, "more_body": asked < chunks}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    anyio.run(app, scope, receive, send)
    return sent[0]["status"], asked


@pytest.mark.parametrize("path", ["/invoices", "/check", "/review/x"])
@pytest.mark.parametrize("sign", ["", "Bearer", "Bearer wrong", f"Basic {ANA}", ANA])
def test_without_a_key_the_body_is_never_read(office, path, sign):
    headers = {"content-type": "application/json"} | ({"authorization": sign} if sign else {})
    assert send_raw(office.http.app, path, headers, chunks=1000, size=100_000) == (401, 0)


@pytest.mark.parametrize(
    ("path", "limit"),
    [("/invoices", MAX_BYTES), ("/check", MAX_JSON_BYTES), ("/review/x", MAX_JSON_BYTES)],
)
@pytest.mark.parametrize("length", [None, "10"])
def test_reading_stops_at_the_limit_whatever_the_length_says(office, path, limit, length):
    headers = {"content-type": "application/json", "authorization": f"Bearer {ANA}"}
    if length:
        headers["content-length"] = length
    status, asked = send_raw(office.http.app, path, headers, chunks=1000, size=100_000)
    assert status == 413 and asked == limit // 100_000 + 1


def test_without_a_key_nothing_is_read_or_stored(office):
    assert office.upload(office.file(CLEAN), key="").status_code == 401
    assert not office.claude.asked and not office.store.waiting()


# --- uploading ----------------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES.values(), ids=lambda c: c.id)
def test_every_sample_is_saved_or_waits_as_its_answer_says(case, office, sample_file):
    file = sample_file(case).read_bytes()
    office.claude.teach(file, answer_for(case))
    if case.duplicate_of:
        office.upload(office.file(case.duplicate_of))
    answer = office.upload(file)
    assert answer.status_code == 201
    document = answer.json()
    assert document["status"] == ("saved" if case.outcome == "saved" else "needs_review")
    assert document["verdict"] == ("failed" if case.needs_qr_check else case.verdict)
    waiting = [item["id"] for item in office.call("GET", "/review").json()]
    assert waiting == ([document["id"]] if case.outcome == "review" else [])


def test_a_saved_invoice_keeps_what_was_read_and_checked(office):
    file = office.file(CLEAN)
    document = office.upload(file).json()
    assert document["status"] == "saved" and document["cross_checked"] and not document["failed"]
    assert document["uploaded_by"] == "ana"
    assert document["invoice"]["total"] == "341068.77"  # text, never a float
    assert document["invoice"]["source_text"]["total"]
    assert office.show(document) == document
    answer = office.call("GET", f"/invoices/{document['id']}/file")
    assert answer.content == file and answer.headers["Content-Type"] == "application/pdf"
    assert answer.headers["Content-Disposition"].startswith("attachment")
    assert answer.headers["X-Content-Type-Options"] == "nosniff"


def test_the_same_file_is_not_paid_for_twice(office):
    file = office.file(CLEAN)
    first = office.upload(file)
    again = office.upload(file, key=JUAN)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json() and len(office.claude.asked) == 1


def test_the_same_file_sent_twice_at_once_is_read_once(office):
    file = office.file(CLEAN)
    reading, go = threading.Event(), threading.Event()

    def wait():
        reading.set()
        go.wait(30)

    office.claude.wait = wait
    answers = []
    first = threading.Thread(target=lambda: answers.append(office.upload(file)))
    first.start()
    assert reading.wait(30)
    second = office.upload(file, key=JUAN)
    assert second.status_code == 202 and second.json()["status"] == "processing"
    go.set()
    first.join(30)
    assert answers[0].json()["status"] == "saved" and len(office.claude.asked) == 1


def test_the_longest_call_ends_well_before_the_file_can_be_taken_over(tmp_path, monkeypatch):
    """Otherwise somebody could pay for a file that is still being read."""
    monkeypatch.chdir(tmp_path)
    settings = Settings(
        api_keys=f"ana:{ANA}", database_url="sqlite://", anthropic_api_key=None, _env_file=None
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    client = build_desk(settings).client
    # Repeating a call can take forever: between tries the SDK waits as long as it's told to.
    assert client.max_retries == 0 and client.timeout == CALL_TIMEOUT
    assert timedelta(seconds=2 * CALL_TIMEOUT) < ABANDONED_AFTER


def test_a_reading_that_was_taken_over_gives_way_to_the_new_one(office):
    file = office.file(CLEAN)
    reading, go, times = threading.Event(), threading.Event(), []

    def wait():
        times.append(1)
        if len(times) == 1:
            reading.set()
            go.wait(60)

    office.claude.wait = wait
    answers = []
    first = threading.Thread(target=lambda: answers.append(office.upload(file)))
    first.start()
    assert reading.wait(30)
    with office.store.engine.begin() as conn:
        old = datetime.now(UTC) - 2 * ABANDONED_AFTER
        conn.execute(update(documents).values(updated_at=old))
    second = office.upload(file, key=JUAN)
    assert second.status_code == 201 and second.json()["status"] == "saved"
    go.set()
    first.join(60)
    # The late one writes nothing, and its caller gets the answer that counts.
    assert answers[0].status_code == 200 and answers[0].json() == second.json()
    actions = [event["action"] for event in office.history(second.json())]
    assert actions == ["uploaded", "retried", "read"]


def test_one_invoice_in_two_files_is_saved_once(office):
    file = office.file(CLEAN)
    first = office.upload(file).json()
    copy = file + b"\n% another file, the same invoice"
    office.claude.teach(copy, answer_for(CASES[CLEAN]))
    second = office.upload(copy).json()
    assert first["status"] == "saved" and second["status"] == "needs_review"
    assert second["failed"] == ["duplicate"]


def test_an_invoice_saved_by_another_at_the_last_moment_is_a_duplicate(office, monkeypatch):
    """The check sees nothing, and the database refuses. Then the check runs again, and does."""
    file = office.file(CLEAN)
    office.upload(file)
    copy = file + b"\n% another file"
    office.claude.teach(copy, answer_for(CASES[CLEAN]))
    real, seen = office.store.is_saved, []

    def late(key):
        seen.append(key)
        return real(key) if len(seen) > 1 else False

    monkeypatch.setattr(office.store, "is_saved", late)
    document = office.upload(copy).json()
    assert document["status"] == "needs_review" and document["failed"] == ["duplicate"]


@pytest.mark.parametrize("file", [b"", b"hello", b"GIF89a", b"<html></html>"])
def test_other_kinds_of_file_are_refused(office, file):
    assert office.upload(file).status_code == 415
    assert not office.claude.asked and not office.store.waiting()


def test_a_file_that_is_too_big_is_refused_before_it_is_all_read(office):
    sent = []

    def chunks():
        yield b"%PDF-"
        for _ in range(100):
            sent.append(1)
            yield b" " * 1_000_000

    answer = office.call("POST", "/invoices", content=chunks())
    assert answer.status_code == 413 and not office.claude.asked
    assert office.upload(b"%PDF-" + b" " * MAX_BYTES).status_code == 413


HTTP = httpx2.Request("POST", "https://api.example.invalid/v1/messages")


def test_when_claude_fails_the_file_can_be_sent_again(office):
    file = office.file(CLEAN)
    office.claude.teach(file, error=anthropic.APIConnectionError(request=HTTP))
    answer = office.upload(file)
    assert answer.status_code == 502 and "couldn't be reached" in answer.json()["detail"]
    assert office.call("GET", "/review").json() == []
    office.claude.teach(file, answer_for(CASES[CLEAN]))
    document = office.upload(file, key=JUAN).json()
    assert document["status"] == "saved" and document["problem"] is None
    actions = [(event["actor"], event["action"]) for event in office.history(document)]
    assert actions == [
        ("ana", "uploaded"),
        ("ana", "failed"),
        ("juan", "retried"),
        ("juan", "read"),
    ]


@pytest.mark.parametrize("step", ["to_invoice", "read_qr", "check_invoice", "is_saved"])
def test_a_bug_of_ours_after_the_answer_does_not_make_anybody_pay_again(office, monkeypatch, step):
    """What was read waits for a person, and the same file sent again isn't read again."""

    def bug(*_args, **_kwargs):
        raise RuntimeError("a bug")

    file = office.file(CLEAN)
    target = {"to_invoice": extract_module, "is_saved": office.store}.get(step, desk_module)
    monkeypatch.setattr(target, step, bug)
    with pytest.raises(RuntimeError):
        office.upload(file)
    again = office.upload(file)
    assert again.status_code == 200 and len(office.claude.asked) == 1
    document = again.json()
    assert document["status"] == "needs_review" and "internal error" in document["problem"]
    if step != "to_invoice":
        assert document["invoice"]["total"] == "341068.77"
        assert office.history(document)[-1]["detail"]["reading"]["output_tokens"] == 900
    monkeypatch.undo()
    right = CASES[CLEAN].invoice.model_dump(mode="json")
    after = office.decide(document, "correct", invoice=right).json()
    assert after["status"] == "saved" and after["problem"] is None


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ({"stop_reason": "refusal"}, "Claude declined to read it"),
        ({"stop_reason": "max_tokens"}, "the answer was cut off"),
        ({"answer": "sorry"}, "the answer doesn't fit the form"),
    ],
)
def test_without_an_invoice_it_waits_and_says_why(office, reply, problem):
    file = office.file(CLEAN)
    office.claude.teach(file, **reply)
    document = office.upload(file).json()
    assert document["status"] == "needs_review" and document["invoice"] is None
    assert document["problem"] == problem
    answer = office.decide(document, "approve", reason="it looks fine")
    assert answer.status_code == 422 and "has to be corrected" in answer.json()["detail"]
    right = CASES[CLEAN].invoice.model_dump(mode="json")
    assert office.decide(document, "correct", invoice=right).json()["status"] == "saved"


# --- a person decides ---------------------------------------------------------------------------


def waiting(office, case_id=WRONG_TOTAL) -> dict:
    document = office.upload(office.file(case_id)).json()
    assert document["status"] == "needs_review"
    return document


def test_approving_saves_it_as_it_is_with_name_and_reason(office):
    document = waiting(office)
    after = office.decide(document, "approve", reason=" The supplier confirmed it. ").json()
    assert after["status"] == "saved" and after["failed"] == ["total"]
    assert after["invoice"] == document["invoice"]
    event = office.history(document)[-1]
    assert (event["actor"], event["action"]) == ("juan", "approved")
    assert event["detail"]["reason"] == "The supplier confirmed it."
    assert office.call("GET", "/review").json() == []


def test_any_character_may_be_in_a_reason(office):
    document = waiting(office)
    reason = "odd: \0 ñ 💥 '; --"
    assert office.decide(document, "reject", reason=reason).status_code == 200
    assert office.history(document)[-1]["detail"]["reason"] == reason


def test_rejecting_keeps_everything_and_saves_nothing(office):
    document = waiting(office)
    after = office.decide(document, "reject", reason="It isn't ours").json()
    assert after["status"] == "rejected" and after["invoice"] == document["invoice"]
    assert after["failed"] == ["total"]
    assert office.call("GET", f"/invoices/{document['id']}/file").status_code == 200


def test_a_right_correction_is_checked_and_saved(office):
    document = waiting(office)
    invoice = document["invoice"]
    parts = CASES[WRONG_TOTAL].invoice
    invoice["total"] = str(parts.net_taxed + sum(line.amount for line in parts.vat))
    after = office.decide(document, "correct", invoice=invoice).json()
    # The arithmetic holds now, and the QR code still has the total that is printed.
    assert after["status"] == "needs_review" and after["failed"] == ["qr_code"]
    assert after["invoice"]["total"] == invoice["total"] and after["version"] > document["version"]
    saved = office.decide(after, "approve", reason="The page and its QR code are both wrong")
    assert saved.json()["status"] == "saved"
    actions = [event["action"] for event in office.history(document)]
    assert actions == ["uploaded", "read", "corrected", "approved"]


def test_a_misread_corrected_by_hand_is_saved(office):
    file, right = office.file(OTHER), CASES[OTHER].invoice
    misread = answer_for(CASES[OTHER])
    misread["number"]["value"] = str(right.number + 1)
    office.claude.teach(file, misread)
    document = office.upload(file).json()
    assert document["failed"] == ["source_text", "qr_code"]
    after = office.decide(document, "correct", invoice=right.model_dump(mode="json")).json()
    assert after["status"] == "saved" and after["cross_checked"]
    before, now = (event["detail"]["invoice"] for event in office.history(document)[1:])
    assert (before["number"], now["number"]) == (right.number + 1, right.number)


def test_a_correction_cannot_hide_that_the_qr_code_disagrees(office):
    document = waiting(office, WRONG_CAE)
    after = office.decide(document, "correct", invoice=document["invoice"]).json()
    assert after["status"] == "needs_review" and after["failed"] == ["qr_code"]


def test_a_duplicate_cannot_be_approved(office):
    file = office.file(CLEAN)
    office.upload(file)
    copy = file + b"\n% another file"
    office.claude.teach(copy, answer_for(CASES[CLEAN]))
    answer = office.decide(office.upload(copy).json(), "approve", reason="it's fine")
    assert answer.status_code == 422 and "already saved" in answer.json()["detail"]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"total": None}, "missing"),
        ({"number": None}, "missing"),
        ({"issue_date": None}, "missing"),
        ({"issuer": {"name": "X", "cuit": "30000000008"}}, "CUIT"),
        ({"issuer": {"name": "X", "cuit": "\0"}}, "CUIT"),
        ({"number": 10**30}, "possible"),
        ({"number": -1}, "possible"),
    ],
)
def test_nobody_can_approve_an_invoice_without_a_sound_identity(office, change, says):
    document = waiting(office)
    after = office.decide(document, "correct", invoice=document["invoice"] | change).json()
    assert after["status"] == "needs_review"
    answer = office.decide(after, "approve", reason="please")
    assert answer.status_code == 422 and says in answer.json()["detail"]
    assert office.show(document)["status"] == "needs_review"


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "approve"},
        {"decision": "approve", "reason": "   "},
        {"decision": "reject"},
        {"decision": "correct"},
        {"decision": "approve", "reason": "x", "invoice": {}},
        {"decision": "delete", "reason": "x"},
        {"decision": "approve", "reason": "x" * 2001},
        {"decision": "approve", "reason": "x", "status": "saved"},
        {"decision": "correct", "invoice": {"total": "NaN"}},
        {"decision": "correct", "invoice": {"totl": "1"}},
    ],
)
def test_incomplete_or_strange_decisions_change_nothing(office, body):
    document = waiting(office)
    assert office.decide(document, **body).status_code == 422
    assert office.show(document) == document


def test_a_decision_on_an_old_version_is_refused(office):
    document = waiting(office)
    office.decide(document, "correct", invoice=document["invoice"])
    for decision in ("approve", "reject"):
        assert office.decide(document, decision, reason="x").status_code == 409


def test_what_is_already_decided_stays_decided(office):
    document = waiting(office)
    after = office.decide(document, "reject", reason="no").json()
    assert office.decide(after, "approve", reason="yes").status_code == 409
    saved = office.upload(office.file(CLEAN)).json()
    assert office.decide(saved, "reject", reason="x").status_code == 409


def test_an_unsupported_document_waits_and_can_only_be_rejected(office):
    """A credit note saved as an invoice would add what it should take away."""
    document = waiting(office, "unsupported-credit_note_a")
    assert document["verdict"] == "unsupported"
    answer = office.decide(document, "approve", reason="I checked it by hand")
    assert answer.status_code == 422 and "can't be saved" in answer.json()["detail"]
    after = office.decide(document, "reject", reason="Loaded by hand elsewhere").json()
    assert after["status"] == "rejected" and after["verdict"] == "unsupported"


def test_a_correction_brings_no_evidence_of_its_own(office):
    """Whatever text comes with it is dropped, and the QR code is read from the file again."""
    document = waiting(office, WRONG_CAE)
    invoice = document["invoice"]
    invoice["source_text"]["authorization_code"] = "whatever I say"
    after = office.decide(document, "correct", invoice=invoice).json()
    assert after["invoice"]["source_text"] is None and after["failed"] == ["qr_code"]
    # What Claude read is still in the history.
    read = office.history(document)[1]["detail"]["invoice"]["source_text"]
    assert read["authorization_code"] != "whatever I say"
    for extra in ("report", "qr", "checks"):
        body = {"decision": "correct", "invoice": invoice, extra: {}}
        assert office.decide(after, **body).status_code == 422


def test_nothing_a_person_or_a_check_says_goes_to_claude(office):
    document = waiting(office)
    office.decide(document, "correct", invoice=document["invoice"], reason="SECRET REASON")
    office.decide(office.show(document), "approve", reason="SECRET REASON")
    assert len(office.claude.asked) == 1
    assert "SECRET REASON" not in json.dumps(office.claude.asked)


# --- the audit trail and the rest ---------------------------------------------------------------


def test_the_history_says_which_model_read_it_and_what_it_took(office):
    document = office.upload(office.file(CLEAN)).json()
    uploaded, read = office.history(document)
    assert len(uploaded["detail"]["sha256"]) == 64
    assert read["detail"]["reading"] == {
        "model": "the-model-that-answered",
        "stop_reason": "end_turn",
        "input_tokens": 5000,
        "output_tokens": 900,
        "request_id": None,
    }
    assert read["detail"]["report"]["verdict"] == "passed"


def test_what_does_not_exist_is_not_found(office):
    for method, path in (
        ("GET", "/invoices/x"),
        ("GET", "/invoices/%00"),
        ("GET", "/invoices/x/file"),
        ("GET", "/invoices/x/history"),
        ("POST", "/review/x"),
    ):
        body = {"version": 1, "decision": "reject", "reason": "x"}
        kwargs = {"json": body} if method == "POST" else {}
        assert office.call(method, path, **kwargs).status_code == 404


def test_checking_json_saves_nothing_and_says_it_was_not_cross_checked(office):
    invoice = CASES[WRONG_TOTAL].invoice.model_dump(mode="json")
    answer = office.call("POST", "/check", json=invoice).json()
    assert answer["verdict"] == "failed" and answer["failed"] == ["total"]
    (code,) = [check for check in answer["checks"] if check["check"] == "qr_code"]
    assert code["outcome"] == "skipped"
    assert not office.store.waiting() and not office.claude.asked


def test_the_file_name_never_arrives(office):
    answer = office.call(
        "POST", "/invoices", files={"file": ("trap-total_swapped.pdf", office.file(CLEAN))}
    )
    assert answer.status_code == 415  # a form isn't one of the kinds of file it takes


def test_it_starts_from_its_settings_as_uvicorn_would_start_it(tmp_path, monkeypatch):
    """Nothing is given by the test but the environment, not even today's date."""
    monkeypatch.chdir(tmp_path)
    url = f"sqlite:///{tmp_path / 'started.db'}"
    Store.from_url(url).create_tables()
    monkeypatch.setenv("INVOICE_API_KEYS", f"ana:{ANA}")
    monkeypatch.setenv("INVOICE_DATABASE_URL", url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    sign = {"Authorization": f"Bearer {ANA}"}
    with TestClient(create_app()) as http:
        assert http.get("/health").status_code == 200
        assert http.get("/review").status_code == 401
        assert http.get("/review", headers=sign).json() == []
        invoice = CASES[CLEAN].invoice.model_dump(mode="json")
        answer = http.post("/check", headers=sign, json=invoice)
        assert answer.status_code == 200 and answer.json()["failed"] in ([], ["dates"])


def test_it_does_not_start_without_its_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("INVOICE_API_KEYS", "INVOICE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="api_keys"), TestClient(create_app()):
        pass
