"""Reads the samples with the real Claude, and scores what comes back.

    python -m evals.run --name haiku --model claude-haiku-5-5 --max-usd 0.50          # the plan
    python -m evals.run --name haiku --model claude-haiku-5-5 --max-usd 0.50 --pay    # does it
    python -m evals.run --score evals/results/haiku                   # scores it again, free

Nothing is sent without --pay. Each call is written down before it's sent and each reply as soon as
it arrives, so the same command continues a run that was interrupted, and never repeats a call whose
fate is unknown. Before each call, what was spent plus the most that call could cost has to fit in
--max-usd.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic

from evals.report import render, summarize
from evals.score import PRICES, cost, keys_already_saved, score
from evals.synthetic.dataset import Case, build
from evals.synthetic.generate import manifest
from invoice_guardrails.desk import claude
from invoice_guardrails.extract import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    MAX_TOKENS,
    PROMPT,
    request,
)
from invoice_guardrails.reading import Reading

ROOT = Path(__file__).resolve().parent
INVOICES, RESULTS = ROOT / "invoices", ROOT / "results"
# More than any sample takes: the largest was counted at 8,826 tokens.
MOST_INPUT_TOKENS = 12_000
GIVE_UP_AFTER = 3  # failures in a row, as with a wrong key or no connection


class Journal:
    """Everything that was sent and what came back, one JSON line each. Lines are only added."""

    def __init__(self, path: Path) -> None:
        self.path, self._lock = path, threading.Lock()
        # A crash can leave half a line at the end, which would swallow the next one.
        self._start = ""
        if path.exists() and not path.read_bytes().endswith(b"\n"):
            self._start = "\n"

    def add(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock, self.path.open("a", encoding="utf-8", newline="\n") as file:
            # Inside the lock, or another thread could write on the half line before this one ends
            # it. Its record would be lost, and its call could be paid for again.
            file.write(self._start + line)
            self._start = ""
            file.flush()
            os.fsync(file.fileno())  # to the disk itself: the computer may crash, not only this

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        entries = []
        # By bytes and only at \n. A crash can cut a letter in half, and splitlines() also splits at
        # characters that may be inside an answer.
        for line in self.path.read_bytes().split(b"\n"):
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue  # empty, or cut off by a crash. Its "sent" line is still there
        return entries

    def state(self) -> dict[str, dict[str, Any]]:
        """The last thing known about each sample."""
        return {entry["id"]: entry for entry in self.entries()}


class Budget:
    """Keeps the worst case under the limit, whatever happens to each call."""

    def __init__(self, limit: float, model: str, journal: Journal) -> None:
        self.limit, self.model = limit, model
        self.worst = cost(model, MOST_INPUT_TOKENS, MAX_TOKENS)
        self._lock = threading.Lock()
        sent: dict[str, int] = {}
        self.spent = 0.0
        for entry in journal.entries():
            if entry["state"] == "sent":
                sent[entry["id"]] = sent.get(entry["id"], 0) + 1
            elif entry["state"] == "answered":
                sent[entry["id"]] -= 1
                usage = entry["reply"]["usage"]
                self.spent += cost(model, usage["input_tokens"], usage["output_tokens"])
            elif entry.get("status") is not None:
                sent[entry["id"]] -= 1  # the API refused it, and doesn't charge for that
        # Any other call without an answer may have been charged in full.
        self.spent += self.worst * sum(sent.values())

    def reserve(self) -> bool:
        with self._lock:
            if self.spent + self.worst > self.limit:
                return False
            self.spent += self.worst
            return True

    def release(self) -> None:
        with self._lock:
            self.spent -= self.worst

    def settle(self, usage: dict[str, int]) -> None:
        with self._lock:
            real = cost(self.model, usage["input_tokens"], usage["output_tokens"])
            self.spent += real - self.worst


def ask(client: Any, file: bytes, model: str, effort: str) -> dict[str, Any]:
    """The same request the API makes. The reply is kept without Claude's thinking, which says
    nothing about the invoice and takes most of the space."""
    message = client.messages.create(
        max_tokens=MAX_TOKENS, **request(file, model=model, effort=effort)
    )
    reply = message.to_dict(mode="json")
    reply["content"] = [block for block in reply["content"] if "thinking" not in block["type"]]
    if not all(type(reply["usage"][name]) is int for name in ("input_tokens", "output_tokens")):
        raise ValueError("a reply that doesn't say what it cost")
    return reply


def run(
    cases: list[Case],
    files: dict[str, bytes],
    client: Any,
    journal: Journal,
    budget: Budget,
    *,
    model: str,
    effort: str,
    workers: int = 4,
    retry: bool = False,
) -> str | None:
    """Send what is missing. Returns why it stopped early, or None if it got to the end."""
    state = journal.state()
    # A failed call can be made again on purpose. One that was answered, never.
    settled = {"answered"} if retry else {"answered", "sent", "failed"}
    todo = [case for case in cases if state.get(case.id, {}).get("state") not in settled]
    stop: list[str] = []
    in_a_row, lock = [0], threading.Lock()

    def one(case: Case) -> None:
        if stop:
            return
        if not budget.reserve():
            stop.append(f"the next call could go over ${budget.limit:.2f}")
            return
        journal.add({"id": case.id, "state": "sent"})
        start = time.monotonic()
        try:
            reply = ask(client, files[case.id], model, effort)
        except Exception as error:  # whatever it is, the other samples can go on
            # Only its type and number: a message could repeat something of the request.
            status = getattr(error, "status_code", None)
            journal.add(
                {"id": case.id, "state": "failed", "error": type(error).__name__, "status": status}
            )
            if status is not None:
                budget.release()
            with lock:
                in_a_row[0] += 1
                if in_a_row[0] >= GIVE_UP_AFTER:
                    stop.append(f"{GIVE_UP_AFTER} calls in a row failed: {type(error).__name__}")
            return
        seconds = round(time.monotonic() - start, 2)
        journal.add({"id": case.id, "state": "answered", "seconds": seconds, "reply": reply})
        budget.settle(reply["usage"])
        with lock:
            in_a_row[0] = 0
        print(f"{case.id}: {seconds} s, ${budget.spent:.3f} at most so far", flush=True)

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(one, todo))
    return stop[0] if stop else None


def score_run(folder: Path, cases: list[Case], files: dict[str, bytes]) -> dict[str, Any]:
    """Write `summary.json`, `scores.json` and `report.md` from the replies. Free."""
    meta = json.loads((folder / "meta.json").read_text("utf-8"))
    state, by_id = Journal(folder / "replies.jsonl").state(), {case.id: case for case in cases}
    rows = []
    for case in cases:
        entry = state.get(case.id, {})  # an entry without a reply is a sample that wasn't read
        row = score(
            case,
            files[case.id],
            entry.get("reply"),
            model=meta["model"],
            known_keys=keys_already_saved(case, by_id),
        )
        rows.append(row | {"seconds": entry.get("seconds")})
    summary = summarize(rows)
    for name, data in (("summary.json", summary), ("scores.json", rows)):
        text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        (folder / name).write_text(text, "utf-8", newline="\n")
    (folder / "report.md").write_text(render(meta, summary, rows), "utf-8", newline="\n")
    return summary


def load_samples(folder: Path, only: str = "") -> tuple[list[Case], dict[str, bytes]]:
    """The samples and their files. The files have to be the ones these answers belong to."""
    everything = build()
    try:
        written = (folder / "manifest.json").read_text("utf-8")
    except FileNotFoundError:
        sys.exit("The samples aren't there. Make them: python -m evals.synthetic.generate")
    if written != manifest(everything, 1):
        sys.exit("The samples are old. Make them again: python -m evals.synthetic.generate")
    cases = [case for case in everything if only in case.id]
    return cases, {case.id: (folder / case.file).read_bytes() for case in cases}


def _sha(*parts: str | bytes) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode() if isinstance(part, str) else part)
    return digest.hexdigest()[:12]


def _commit() -> str:
    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT)  # noqa: S603, S607
        return done.stdout.strip()

    dirty = git("status", "--porcelain", "--", "src", "evals/synthetic", "evals/run.py")
    return git("rev-parse", "--short", "HEAD") + ("+changes" if dirty else "")


def describe(args: argparse.Namespace, files: dict[str, bytes]) -> dict[str, Any]:
    """What a run depends on. A run can only be continued with exactly the same."""
    return {
        "model": args.model,
        "effort": args.effort,
        "samples": len(files),
        "files": _sha(*(files[name] for name in sorted(files))),
        "prompt": _sha(PROMPT, json.dumps(Reading.model_json_schema(), sort_keys=True)),
    }


def main(argv: list[str] | None = None, client: anthropic.Anthropic | None = None) -> None:
    parser = argparse.ArgumentParser(description="Measure how well Claude reads the samples.")
    parser.add_argument("--model", choices=PRICES, default=DEFAULT_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT)
    parser.add_argument("--max-usd", type=float, help="the most this run may ever cost")
    parser.add_argument("--only", default="", help="only the samples whose id contains this")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--name", help="its folder in evals/results, to continue it by name")
    parser.add_argument("--pay", action="store_true", help="really send the calls")
    parser.add_argument("--retry", action="store_true", help="also repeat calls without an answer")
    parser.add_argument("--score", type=Path, help="only score this run again. Free")
    parser.add_argument("--invoices", type=Path, default=INVOICES)
    parser.add_argument("--results", type=Path, default=RESULTS)
    args = parser.parse_args(argv)

    if args.score:
        meta = json.loads((args.score / "meta.json").read_text("utf-8"))
        cases, files = load_samples(args.invoices, meta["only"])
        print(json.dumps(score_run(args.score, cases, files), indent=1, ensure_ascii=False))
        return

    cases, files = load_samples(args.invoices, args.only)
    # Without a default that changes, such as the date: a run that goes on after midnight would be
    # another run, and would pay for everything again.
    if args.pay and not (args.name and args.max_usd):
        parser.error("--pay needs --name and --max-usd")
    name = args.name or "no name"
    folder = args.results / name
    journal = Journal(folder / "replies.jsonl")
    budget = Budget(args.max_usd or 0, args.model, journal)
    answered = sum(entry["state"] == "answered" for entry in journal.state().values())
    print(
        f"{name}: {len(cases)} samples, {answered} already answered. "
        f"One call can cost ${budget.worst:.4f} at most, and all of them "
        f"${budget.worst * len(cases):.2f}. Counted so far: ${budget.spent:.4f}."
    )
    if not args.pay:
        print("Nothing was sent. Add --pay to send it.")
        return

    what = describe(args, files)
    path = folder / "meta.json"
    if path.exists():
        before = json.loads(path.read_text("utf-8"))
        if different := [key for key, value in what.items() if before[key] != value]:
            sys.exit(f"{name} was made with another {', '.join(different)}. Use another --name.")
    else:
        folder.mkdir(parents=True)
        meta = {"name": name, "only": args.only, **what, "commit": _commit()}
        meta["started_at"] = f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC"
        path.write_text(json.dumps(meta, indent=1) + "\n", "utf-8", newline="\n")

    why = run(
        cases,
        files,
        client or claude(),
        journal,
        budget,
        model=args.model,
        effort=args.effort,
        workers=args.workers,
        retry=args.retry,
    )
    summary = score_run(folder, cases, files)
    print(f"Stopped early: {why}." if why else "Every sample was tried.")
    read = summary["samples"] - len(summary["without_answer"])
    print(f"{read} answers for ${summary['cost']:.4f}. See {folder / 'report.md'}")


if __name__ == "__main__":
    main()
