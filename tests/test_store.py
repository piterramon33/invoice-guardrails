"""The store: what it promises even when two requests arrive at the same moment."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError

from invoice_guardrails import store as module
from invoice_guardrails.checks import InvoiceKey
from invoice_guardrails.setup_database import CHANGING, permissions
from invoice_guardrails.store import NEXT, AlreadySaved, Conflict, Status, documents

KEY = InvoiceKey("30000000007", 3, 1, 1234)


def saved(store, file: bytes, key=KEY, actor="ana"):
    document, _ = store.take(file, actor)
    return store.change(document, Status.SAVED, actor, "saved", invoice={"total": "1.10"}, key=key)


def at_once(work, times: int = 8) -> list:
    """The results of running this in several threads that start together."""
    barrier, results, lock = threading.Barrier(times), [], threading.Lock()

    def run(i: int) -> None:
        barrier.wait()
        try:
            result = work(i)
        except Exception as error:  # noqa: BLE001  the tests look at it
            result = error
        with lock:
            results.append(result)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(times)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(results) == times
    return results


def test_a_new_file_is_taken_and_kept(store):
    document, mine = store.take(b"file", "ana")
    assert mine and document.status is Status.PROCESSING and document.uploaded_by == "ana"
    assert document.received_at.tzinfo is not None
    assert store.file(document.id) == b"file"
    assert store.get("nothing") is None and store.file("nothing") is None


def test_the_same_file_is_only_taken_once(store):
    first, _ = store.take(b"file", "ana")
    again, mine = store.take(b"file", "juan")
    assert not mine and again == first
    assert store.take(b"another", "juan")[1]


def test_of_many_equal_uploads_only_one_is_read(store):
    results = at_once(lambda i: store.take(b"file", f"key-{i}"))
    assert sum(mine for _, mine in results) == 1
    assert len({document.id for document, _ in results}) == 1


def test_a_file_that_failed_can_be_sent_again(store):
    document, _ = store.take(b"file", "ana")
    store.change(document, Status.FAILED, "ana", "failed", problem="the API is down")
    again, mine = store.take(b"file", "juan")
    assert mine and again.id == document.id and again.status is Status.PROCESSING
    assert again.problem is None


def test_an_abandoned_reading_can_be_taken_over_by_one(store):
    document, _ = store.take(b"file", "ana")
    old = datetime.now(UTC) - module.ABANDONED_AFTER - timedelta(seconds=1)
    with store.engine.begin() as conn:
        conn.execute(update(documents).values(updated_at=old))
    results = at_once(lambda i: store.take(b"file", f"key-{i}"))
    assert sum(mine for _, mine in results) == 1
    # Whoever had it finds out, and can't write over the new reading.
    with pytest.raises(Conflict):
        store.change(document, Status.SAVED, "ana", "saved", key=KEY)


def test_an_invoice_is_only_saved_once(store):
    first = saved(store, b"one")
    second, _ = store.take(b"two", "ana")
    with pytest.raises(AlreadySaved):
        store.change(second, Status.SAVED, "ana", "saved", key=KEY)
    assert store.is_saved(KEY) and store.get(first.id).status is Status.SAVED
    # Nothing of the failed attempt was written.
    assert store.get(second.id) == second
    assert [event["action"] for event in store.history(second.id)] == ["uploaded"]
    assert not store.is_saved(KEY._replace(number=1235))


def test_text_that_postgres_cannot_hold_is_just_not_there(store):
    assert store.get("\0") is None
    assert not store.is_saved(KEY._replace(issuer_cuit="\0"))


def test_of_many_files_with_one_invoice_only_one_is_saved(store):
    results = at_once(lambda i: saved(store, b"file %d" % i))
    assert sum(isinstance(r, AlreadySaved) for r in results) == len(results) - 1


def test_two_people_cannot_both_decide(store):
    document, _ = store.take(b"file", "ana")
    waiting = store.change(document, Status.NEEDS_REVIEW, "ana", "read")
    results = at_once(lambda i: store.change(waiting, Status.REJECTED, f"key-{i}", "rejected"))
    assert sum(isinstance(r, Conflict) for r in results) == len(results) - 1
    assert store.get(document.id).version == waiting.version + 1
    assert len(store.history(document.id)) == 3


def test_every_change_leaves_an_event_with_what_it_wrote(store):
    document = saved(store, b"file", actor="ana")
    uploaded, change = store.history(document.id)
    assert uploaded["action"] == "uploaded" and uploaded["detail"]["sha256"] == document.sha256
    assert change["actor"] == "ana" and change["at"].tzinfo is not None
    assert change["detail"]["status"] == "saved"
    assert change["detail"]["invoice"] == {"total": "1.10"}


def test_what_a_change_does_not_mention_stays_as_it_was(store):
    document, _ = store.take(b"file", "ana")
    given = {"invoice": {"total": "1.10"}, "report": {"verdict": "failed"}, "problem": "odd"}
    before = store.change(document, Status.NEEDS_REVIEW, "ana", "read", **given)
    after = store.change(before, Status.REJECTED, "juan", "rejected", detail={"reason": "no"})
    assert (after.invoice, after.report, after.problem) == tuple(given.values())
    assert store.history(document.id)[-1]["detail"] == given | {
        "status": "rejected",
        "reason": "no",
    }


def test_none_erases_and_is_not_the_same_as_nothing(store):
    document, _ = store.take(b"file", "ana")
    before = store.change(document, Status.NEEDS_REVIEW, "ana", "read", problem="odd")
    assert store.change(before, Status.NEEDS_REVIEW, "ana", "x", problem=None).problem is None


PATHS = {
    Status.PROCESSING: [],
    Status.FAILED: [Status.FAILED],
    Status.NEEDS_REVIEW: [Status.NEEDS_REVIEW],
    Status.SAVED: [Status.SAVED],
    Status.REJECTED: [Status.NEEDS_REVIEW, Status.REJECTED],
}


@pytest.mark.parametrize("before", Status)
@pytest.mark.parametrize("after", Status)
def test_only_changes_that_make_sense_are_allowed(store, before, after):
    document, _ = store.take(b"file", "ana")

    def go(document, status):
        key = KEY if status is Status.SAVED else None
        return store.change(document, status, "ana", "test", key=key)

    for status in PATHS[before]:
        document = go(document, status)
    if after in NEXT[before]:
        assert go(document, after).status is after
    else:
        with pytest.raises(ValueError, match="can't go"):
            go(document, after)
        assert store.get(document.id) == document


def test_a_decision_is_final():
    assert NEXT[Status.SAVED] == NEXT[Status.REJECTED] == set()


def test_the_review_queue_has_the_oldest_first_and_nothing_else(store):
    ids = []
    for i in range(4):
        document, _ = store.take(b"%d" % i, "ana")
        ids.append(store.change(document, Status.NEEDS_REVIEW, "ana", "read").id)
    saved(store, b"saved")
    store.take(b"processing", "ana")
    assert [document.id for document in store.waiting()] == ids
    assert [document.id for document in store.waiting(limit=2)] == ids[:2]


@pytest.mark.parametrize(
    "values", [{"status": "saved"}, {"saved_key": "x"}, {"status": "whatever"}]
)
def test_the_database_refuses_states_that_make_no_sense(store, values):
    store.take(b"file", "ana")
    with pytest.raises(DBAPIError), store.engine.begin() as conn:
        conn.execute(update(documents).values(**values))


def test_errors_do_not_show_what_was_being_written(store):
    """An invoice's data shouldn't end up in a log because a statement failed."""
    with pytest.raises(DBAPIError) as caught, store.engine.begin() as conn:
        conn.execute(text("INSERT INTO nowhere VALUES (:x)"), {"x": "30-00000000-7"})
    assert "30-00000000-7" not in str(caught.value)


def test_the_apps_role_cannot_rewrite_the_past(store):
    if store.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no roles")
    store.take(b"file", "ana")
    for statement in (
        "UPDATE events SET actor = 'nobody'",
        "DELETE FROM events",
        "DELETE FROM documents",
        "UPDATE documents SET file = 'x'",
        "UPDATE documents SET uploaded_by = 'nobody'",
        "TRUNCATE events",
        "DROP TABLE events",
        "CREATE TABLE sneaky (id int)",
    ):
        with pytest.raises(DBAPIError, match="permission denied|must be owner"):
            with store.engine.begin() as conn:
                conn.execute(text(statement))


def test_the_apps_role_gets_nothing_that_rewrites_the_past():
    """The statements themselves. Whether Postgres obeys them is the test above."""
    said = [statement.as_string(None) for statement in permissions()]
    grants = [text for text in said if text.startswith("GRANT")]
    assert said[1].startswith("REVOKE ALL") and len(grants) == 3
    assert not any(word in " ".join(grants) for word in ("DELETE", "TRUNCATE", "ALL"))
    (changes,) = [text for text in grants if "UPDATE" in text]
    assert "events" not in changes
    kept = {"id", "sha256", "file", "uploaded_by", "received_at"}
    assert set(CHANGING) == {column.name for column in documents.columns} - kept
    assert all(f'"{name}"' in changes for name in CHANGING)
