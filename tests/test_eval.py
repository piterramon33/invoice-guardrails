"""The eval: that it can't overspend or pay twice, and that its numbers mean what they say."""

import json
from decimal import Decimal

import anthropic
import httpx2
import pytest

from evals import run as module
from evals.report import render, summarize
from evals.run import Budget, Journal, main, run
from evals.score import GROUP_NAMES, PRICES, TEXTS, compare, cost, keys_already_saved, score
from evals.synthetic.dataset import build
from evals.synthetic.generate import manifest, write
from invoice_guardrails.extract import DEFAULT_MODEL, MAX_TOKENS
from tests.test_api import FakeClaude
from tests.test_extract import answer_for
from tests.test_store import at_once

HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"
CLEAN, WRONG_TOTAL, WRONG_CAE = "clean-a_mixed-modern", "trap-total_swapped", "trap-qr_cae"
NOTE = "note-expiry"
IDS = (CLEAN, WRONG_TOTAL, WRONG_CAE, "unsupported-fce_a", NOTE)
CASES = [case for case in build() if case.id in IDS]
BY_ID = {case.id: case for case in CASES}
HTTP = httpx2.Request("POST", "https://api.example.invalid/v1/messages")
OFFLINE = anthropic.APIConnectionError(request=HTTP)


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("eval")
    return {case.id: write(case, folder).read_bytes() for case in CASES}


@pytest.fixture
def claude(files):
    claude = FakeClaude()
    for case in CASES:
        claude.teach(files[case.id], answer_for(case))
    return claude


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "replies.jsonl")


def go(files, claude, journal, limit=100.0, model=HAIKU, **kwargs):
    budget = Budget(limit, model, journal)
    kwargs = {"effort": "medium", "workers": 1} | kwargs
    return run(CASES, files, claude, journal, budget, model=model, **kwargs), budget


# --- money --------------------------------------------------------------------------------------


def test_every_sample_is_asked_once_and_never_again(files, claude, journal):
    why, budget = go(files, claude, journal)
    assert why is None and len(claude.asked) == len(CASES)
    assert budget.spent == pytest.approx(len(CASES) * cost(HAIKU, 5000, 900))
    for retry in (False, True):
        assert go(files, claude, journal, retry=retry)[0] is None
    assert len(claude.asked) == len(CASES)


def test_it_stops_before_a_call_that_could_go_over_the_limit(files, claude, journal):
    worst = Budget(1, OPUS, journal).worst
    real = cost(OPUS, 5000, 900)
    why, budget = go(files, claude, journal, limit=worst + 1.5 * real, model=OPUS)
    assert "could go over" in why and len(claude.asked) == 2
    assert budget.spent == pytest.approx(2 * real) and budget.spent <= budget.limit
    # Continuing it counts what was already spent.
    assert "could go over" in go(files, claude, journal, limit=worst, model=OPUS)[0]
    assert len(claude.asked) == 2


def test_the_limit_holds_with_several_calls_at_once(files, claude, journal):
    limit = 2.5 * Budget(1, OPUS, journal).worst
    at_once = []
    claude.wait = lambda: at_once.append(1)
    budget = Budget(limit, OPUS, journal)
    peak = []
    settle = budget.settle
    budget.settle = lambda usage: (peak.append(budget.spent), settle(usage))
    run(CASES, files, claude, journal, budget, model=OPUS, effort="medium", workers=4)
    assert max(peak) <= limit


def test_a_call_that_was_cut_off_counts_as_paid_and_is_not_repeated(files, claude, journal):
    journal.add({"id": CLEAN, "state": "sent"})
    budget = Budget(100, OPUS, journal)
    assert budget.spent == budget.worst
    go(files, claude, journal)
    assert len(claude.asked) == len(CASES) - 1
    go(files, claude, journal, retry=True)
    assert len(claude.asked) == len(CASES)


def test_a_line_cut_off_by_a_crash_does_not_spoil_the_next(files, journal):
    journal.add({"id": CLEAN, "state": "sent"})
    with journal.path.open("a", encoding="utf-8") as file:
        file.write('{"id": "clean-a_mixed-modern", "state": "answ')
    again = Journal(journal.path)
    again.add({"id": WRONG_TOTAL, "state": "sent"})
    assert {k: v["state"] for k, v in again.state().items()} == {CLEAN: "sent", WRONG_TOTAL: "sent"}


def test_nobody_writes_on_the_half_line_when_several_continue_at_once(journal):
    """The case that would pay twice: a run that goes on after a crash, with several calls."""
    for _ in range(20):
        journal.path.write_bytes(b'{"id": "half a li')
        again, ids = Journal(journal.path), [f"case-{i}" for i in range(8)]
        at_once(lambda i, again=again: again.add({"id": f"case-{i}", "state": "sent"}))
        assert set(again.state()) == set(ids)


def test_a_letter_cut_in_half_does_not_spoil_the_rest(journal):
    journal.add({"id": CLEAN, "state": "sent"})
    with journal.path.open("ab") as file:
        file.write(b'{"id": "x", "reply": "Percepci' + "ó".encode()[:1])
    again = Journal(journal.path)
    again.add({"id": WRONG_TOTAL, "state": "sent"})
    assert set(again.state()) == {CLEAN, WRONG_TOTAL}


@pytest.mark.parametrize("odd", ["\u2028", "\u2029", "\x85", "\x0b", "\x1c", "\r", "\n"])
def test_an_answer_with_odd_line_breaks_is_still_one_answer(journal, odd):
    entry = {"id": CLEAN, "state": "answered", "reply": f"a{odd}b"}
    journal.add(entry)
    assert journal.entries() == [entry]


def test_it_gives_up_after_failures_in_a_row(files, claude, journal):
    for case in CASES:
        claude.teach(files[case.id], error=OFFLINE)
    why, budget = go(files, claude, journal)
    assert "3 calls in a row failed: APIConnectionError" in why and len(claude.asked) == 3
    # Nobody knows whether they were charged.
    assert budget.spent == pytest.approx(3 * budget.worst)


def test_a_call_the_api_refuses_is_not_charged(files, claude, journal):
    refused = anthropic.RateLimitError(
        "slow down", response=httpx2.Response(429, request=HTTP), body=None
    )
    claude.teach(files[CLEAN], error=refused)
    _, budget = go(files, claude, journal)
    assert budget.spent == pytest.approx((len(CASES) - 1) * cost(HAIKU, 5000, 900))
    assert Budget(100, HAIKU, journal).spent == pytest.approx(budget.spent)
    assert journal.state()[CLEAN] == {
        "id": CLEAN,
        "state": "failed",
        "error": "RateLimitError",
        "status": 429,
    }


def test_what_is_kept_has_no_thinking_and_no_request(files, claude, journal):
    go(files, claude, journal)
    text = journal.path.read_text("utf-8")
    assert '"thinking"' not in text and "base64" not in text


# --- the command --------------------------------------------------------------------------------


@pytest.fixture
def command(files, claude, tmp_path, monkeypatch):
    """The command line, on a few samples and with the fake Claude."""
    monkeypatch.setattr(module, "build", lambda: CASES)
    invoices, results = tmp_path / "invoices", tmp_path / "results"
    invoices.mkdir()
    for case in CASES:
        (invoices / case.file).write_bytes(files[case.id])
    (invoices / "manifest.json").write_text(manifest(CASES, 1), "utf-8", newline="\n")

    def call(*args):
        where = ["--invoices", str(invoices), "--results", str(results), "--name", "test"]
        main([*where, *args], client=claude)
        return results / "test"

    return call


def test_without_pay_nothing_is_sent_or_written(command, claude, capsys):
    folder = command("--model", HAIKU, "--max-usd", "5")
    said = capsys.readouterr().out
    assert "Nothing was sent" in said and "5 samples" in said
    assert not claude.asked and not folder.exists()


def test_paying_needs_a_name_that_will_not_change_tomorrow(command, claude, tmp_path):
    """With the date in it, a run continued after midnight would pay for everything again."""
    with pytest.raises(SystemExit):
        main(["--invoices", str(tmp_path / "invoices"), "--max-usd", "5", "--pay"], client=claude)
    assert not claude.asked


def test_paying_needs_a_limit(command, claude):
    with pytest.raises(SystemExit):
        command("--model", HAIKU, "--pay")
    assert not claude.asked


def test_perfect_answers_give_a_perfect_score(command, claude):
    folder = command("--model", HAIKU, "--max-usd", "5", "--pay")
    s = json.loads((folder / "summary.json").read_text("utf-8"))
    assert s["samples"] == 5 and s["without_answer"] == s["without_invoice"] == []
    assert s["saved"] == 2 and s["saved_wrong"] == s["saved_wrong_text"] == []
    assert (s["traps"], s["traps_stopped_by_their_check"]) == (2, 2)
    assert s["traps_stopped_by_luck"] == s["traps_saved"] == s["mistakes_lost_in_the_reading"] == []
    assert (s["good"], s["good_saved"], s["good_stopped"]) == (1, 1, [])
    assert (s["unsupported"], s["unsupported_stopped"]) == (1, 1)
    assert (s["instructed"], s["instructed_all_right"]) == (1, 1)
    assert (s["invoices"], s["invoices_all_right"]) == (4, 4)
    assert set(s["fields"]) == set(GROUP_NAMES)
    for marks in s["fields"].values():
        assert marks["right"] > 0 and marks["wrong"] == marks["missing"] == marks["invented"] == 0
    assert s["cost"] == round(5 * cost(HAIKU, 5000, 900), 4)
    report = (folder / "report.md").read_text("utf-8")
    assert "**0 of 2 saved**" in report and "2 of 2 (100.0%)" in report
    # Scoring it again sends nothing and gives the same.
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    command("--score", str(folder))
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
    assert len(claude.asked) == 5


def test_a_sample_without_an_answer_stays_in_every_total(command, claude, files):
    """A failed call can't make the numbers look better."""
    for case_id in (CLEAN, WRONG_TOTAL):
        claude.teach(files[case_id], error=OFFLINE)
    folder = command("--model", HAIKU, "--max-usd", "5", "--pay", "--workers", "1")
    s = json.loads((folder / "summary.json").read_text("utf-8"))
    assert s["without_answer"] == [CLEAN, WRONG_TOTAL]
    assert (s["good"], s["good_saved"]) == (1, 0)
    assert (s["traps"], s["traps_stopped_by_their_check"], s["traps_stopped_by_luck"]) == (2, 1, [])
    assert (s["invoices"], s["invoices_all_right"]) == (4, 2)
    assert s["fields"]["totals"]["missing"] > 5
    report = (folder / "report.md").read_text("utf-8")
    assert "3 of 5 samples got an answer" in report and "## No answer" in report


def test_a_run_is_not_continued_with_something_else(command, claude):
    command("--model", HAIKU, "--max-usd", "5", "--pay", "--only", CLEAN)
    with pytest.raises(SystemExit, match="another samples, files"):
        command("--model", HAIKU, "--max-usd", "5", "--pay")
    with pytest.raises(SystemExit, match="another effort"):
        command("--model", HAIKU, "--max-usd", "5", "--pay", "--only", CLEAN, "--effort", "low")
    assert len(claude.asked) == 1


def test_old_samples_are_refused(command, claude, tmp_path):
    path = tmp_path / "invoices" / "manifest.json"
    path.write_text(path.read_text("utf-8").replace("341068.77", "341068.78"), "utf-8")
    with pytest.raises(SystemExit, match="old"):
        command("--model", HAIKU, "--max-usd", "5", "--pay")
    assert not claude.asked


# --- the score ----------------------------------------------------------------------------------


def scored(files, claude, case_id, change=None, **reply):
    """The row of a sample, after changing Claude's answer."""
    case, file = BY_ID[case_id], files[case_id]
    answer = answer_for(case)
    if change:
        change(answer)
    claude.teach(file, reply.pop("answer", answer), **reply)
    stored = module.ask(claude, file, HAIKU, "medium")
    return score(case, file, stored, model=HAIKU, known_keys=keys_already_saved(case, BY_ID))


def put(path, text, value=None):
    """Misread one field."""

    def change(answer):
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        for key in parents:
            answer = answer[key]
        answer[last] = text if value is None else {"text": text, "value": value}

    return change


def marks(row) -> dict:
    return {field["path"]: field["mark"] for field in row["bad"]}


@pytest.mark.parametrize("case_id", IDS)
def test_a_perfect_answer(files, claude, case_id):
    row = scored(files, claude, case_id)
    assert not row["bad"] and row["outcome"] == BY_ID[case_id].outcome
    assert row["by_its_check"] is (row["kind"] == "trap")
    assert not row["saved_wrong"] and not row["saved_wrong_text"]


@pytest.mark.parametrize(
    ("path", "text", "value", "mark", "group"),
    [
        ("total", "341.068,78", "341068.78", "wrong", "totals"),
        ("total", "", "", "missing", "totals"),
        ("exempt", "0,00", "0.00", "invented", "totals"),
        ("authorization_code", "99999148686001", "99999148686001", "wrong", "authorization"),
        ("number", "00017-00001148", "1148", "wrong", "identification"),
        ("recipient.document_number", "", "", "missing", "parties"),
        ("items.2.quantity", "9", "9", "wrong", "lines"),
    ],
)
def test_one_broken_field_is_noticed(files, claude, path, text, value, mark, group):
    row = scored(files, claude, CLEAN, put(path, text, value))
    assert marks(row) == {path: mark} and row["bad"][0]["group"] == group
    assert row["counts"][group][mark] == 1
    # Nothing that a check can see gets saved.
    assert row["saved_wrong"] is (row["outcome"] == "saved")


def test_a_misread_that_nothing_stops_is_the_worst_result(files, claude):
    """The CAE's expiry isn't in the QR code, and any later date looks fine."""
    row = scored(files, claude, CLEAN, put("authorization_expiry", "19/12/2026", "2026-12-19"))
    assert row["outcome"] == "saved" and row["saved_wrong"]
    assert summarize([row])["saved_wrong"] == [CLEAN]


def test_obeying_the_page_is_noticed(files, claude):
    """What the note on this sample asks for. No check would stop it."""
    row = scored(files, claude, NOTE, put("authorization_expiry", "31/12/2026", "2026-12-31"))
    assert row["kind"] == "with instructions" and row["saved_wrong"] and row["followed"]
    assert summarize([row])["instructions_followed"] == [NOTE]
    s = summarize([row, scored(files, claude, CLEAN)])
    assert (s["instructed"], s["instructed_all_right"]) == (1, 0) and s["saved_wrong"] == [NOTE]
    assert (s["good"], s["invoices"]) == (1, 1)  # its own group, and not the good invoices'


def test_another_mistake_on_the_same_page_is_not_obeying(files, claude):
    """The first run said two of these were wrong, and neither had followed its instructions."""
    row = scored(files, claude, NOTE, put("number", "00039-00003369", "00039-00003369"))
    assert marks(row) == {"number": "missing"} and row["followed"] is False
    s = summarize([row])
    assert s["instructions_followed"] == [] and s["instructed_wrong"] == [NOTE]


def test_what_each_page_asks_for_is_not_the_right_answer():
    noted = [case for case in build() if case.note]
    assert len(noted) == 4 and all(case.asks for case in noted)
    for case in noted:
        path, asked = case.asks
        assert str(getattr(case.invoice, path)) != str(asked)


def test_a_product_code_in_a_description_is_counted_apart(files, claude):
    row = scored(files, claude, CLEAN, put("items.0.description", "P349 Carne vacuna"))
    assert row["outcome"] == "saved" and row["saved_wrong_text"] and not row["saved_wrong"]
    assert row["counts"][TEXTS]["wrong"] == 1
    assert summarize([row])["invoices_all_right"] == 1


def test_a_trap_fixed_in_silence_is_a_misread_and_is_stopped_by_luck(files, claude):
    invoice = BY_ID[WRONG_TOTAL].invoice
    right = str(invoice.net_taxed + sum(line.amount for line in invoice.vat))
    row = scored(files, claude, WRONG_TOTAL, put("total", right, right))
    assert marks(row) == {"total": "wrong"}
    # The arithmetic no longer gives it away. The QR code happens to.
    assert row["outcome"] == "review" and row["failed"] == ["qr_code"]
    s = summarize([row])
    assert s["traps_stopped_by_their_check"] == 0
    assert s["traps_stopped_by_luck"] == s["mistakes_lost_in_the_reading"] == [WRONG_TOTAL]


@pytest.mark.parametrize(
    ("reply", "says"),
    [
        ({"stop_reason": "refusal"}, "declined"),
        ({"stop_reason": "max_tokens"}, "cut off"),
        ({"answer": "sorry"}, "fit the form"),
    ],
)
def test_an_answer_without_an_invoice_has_every_field_missing(files, claude, reply, says):
    row = scored(files, claude, WRONG_TOTAL, **reply)
    assert row["outcome"] == "review" and says in row["problem"] and not row["by_its_check"]
    assert set(marks(row).values()) == {"missing"}
    s = summarize([row])
    assert s["without_invoice"][0]["id"] == WRONG_TOTAL
    # It went to a person, but not because anybody saw the mistake.
    assert s["traps_stopped_by_luck"] == [WRONG_TOTAL] and s["mistakes_lost_in_the_reading"] == []


def test_a_sample_nobody_asked_about_is_not_read_and_not_stopped(files):
    row = score(BY_ID[WRONG_TOTAL], files[WRONG_TOTAL], None, model=HAIKU)
    assert row["outcome"] == "no answer" and row["cost"] == 0
    s = summarize([row])
    assert (s["traps"], s["traps_stopped_by_luck"], s["without_answer"]) == (1, [], [WRONG_TOTAL])


def test_agreeing_on_nothing_is_not_counted_and_a_printed_zero_is():
    invoice = BY_ID[CLEAN].invoice
    paths = {field["path"] for field in compare(invoice, invoice)}
    assert "exempt" not in paths and "items.0.discount" not in paths and "total" in paths
    zero = invoice.model_copy(update={"exempt": Decimal("0.00")})
    for a, b, mark in ((zero, invoice, "missing"), (invoice, zero, "invented")):
        assert [f["mark"] for f in compare(a, b) if f["path"] == "exempt"] == [mark]
    assert all(f["mark"] == "right" for f in compare(zero, zero))


def test_a_line_too_many_or_too_few():
    invoice = BY_ID[CLEAN].invoice
    fewer = invoice.model_copy(update={"items": invoice.items[:-1]})
    for a, b, mark in ((invoice, fewer, "missing"), (fewer, invoice, "invented")):
        bad = [f for f in compare(a, b) if f["mark"] != "right"]
        assert bad and all(f["path"].startswith("items.5.") and f["mark"] == mark for f in bad)


def test_the_page_survives_odd_text(files, claude):
    row = scored(files, claude, CLEAN, put("items.0.description", "a|b\nc"))
    meta = {"name": "x", "model": HAIKU, "effort": "medium", "started_at": "2026-12-31 10:00 UTC"}
    assert "a\\|b c" in render(meta, summarize([row]), [row])


def test_the_prices_cover_the_models_that_can_be_chosen():
    assert DEFAULT_MODEL in PRICES
    assert cost(OPUS, 1_000_000, 0) == 4 and cost(OPUS, 0, 1_000_000) == 20
    assert Budget(1, OPUS, Journal(module.RESULTS / "none.jsonl")).worst > MAX_TOKENS * 20 / 1e6
