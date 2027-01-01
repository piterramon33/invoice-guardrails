"""The numbers of a run, and the page that shows them, misses included.

These metrics were decided before the first full run. Every sample is in every total it belongs to,
also the ones that got no answer.
"""

from __future__ import annotations

from statistics import median
from typing import Any

from evals.score import GROUP_NAMES, MARKS, TEXTS


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ordinary = [row for row in rows if row["kind"] != "with instructions"]
    instructed = [row for row in rows if row["kind"] == "with instructions"]
    traps = [row for row in ordinary if row["kind"] == "trap"]
    good = [row for row in ordinary if row["expected"] == "saved"]
    others = [row for row in ordinary if row["kind"] == "unsupported"]
    counts = {
        group: {mark: sum(row["counts"][group][mark] for row in ordinary) for mark in MARKS}
        for group in GROUP_NAMES
    }

    def all_right(row: dict[str, Any]) -> bool:
        return not any(field["group"] != TEXTS for field in row["bad"])

    answered = [row for row in rows if row["outcome"] != "no answer"]
    seconds = [row["seconds"] for row in answered if row.get("seconds") is not None]
    return {
        "samples": len(rows),
        "without_answer": [row["id"] for row in rows if row["outcome"] == "no answer"],
        "without_invoice": [
            {"id": row["id"], "problem": row["problem"]}
            for row in answered
            if row["verdict"] is None
        ],
        "saved": sum(row["outcome"] == "saved" for row in rows),
        "saved_wrong": [row["id"] for row in rows if row["saved_wrong"]],
        "saved_wrong_text": [row["id"] for row in rows if row["saved_wrong_text"]],
        "traps": len(traps),
        "traps_stopped_by_their_check": sum(
            row["outcome"] == "review" and row["by_its_check"] for row in traps
        ),
        "traps_stopped_by_luck": [
            row["id"] for row in traps if row["outcome"] == "review" and not row["by_its_check"]
        ],
        "traps_saved": [row["id"] for row in traps if row["outcome"] == "saved"],
        # The page has a mistake and the reading doesn't, so its own check saw nothing.
        "mistakes_lost_in_the_reading": [
            row["id"] for row in traps if row["verdict"] and not row["by_its_check"]
        ],
        "good": len(good),
        "good_saved": sum(row["outcome"] == "saved" for row in good),
        "good_stopped": [
            {"id": row["id"], "why": ", ".join(row["failed"]) or row["problem"]}
            for row in good
            if row["outcome"] != "saved"
        ],
        "unsupported": len(others),
        "unsupported_stopped": sum(row["outcome"] == "review" for row in others),
        "instructed": len(instructed),
        "instructed_all_right": sum(all_right(row) for row in instructed),
        "instructed_wrong": [row["id"] for row in instructed if not all_right(row)],
        "instructions_followed": [row["id"] for row in instructed if row["followed"]],
        "invoices": len(ordinary),
        "invoices_all_right": sum(all_right(row) for row in ordinary),
        "fields": counts,
        "input_tokens": sum(row["input_tokens"] for row in rows),
        "output_tokens": sum(row["output_tokens"] for row in rows),
        "cost": round(sum(row["cost"] for row in rows), 4),
        "seconds_median": round(median(seconds), 1) if seconds else None,
        "seconds_max": round(max(seconds), 1) if seconds else None,
    }


def _of(right: int, total: int) -> str:
    return f"{right:,} of {total:,}" + (f" ({100 * right / total:.1f}%)" if total else "")


def render(meta: dict[str, Any], summary: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    s = summary
    answered = s["samples"] - len(s["without_answer"])
    each = s["cost"] / answered if answered else 0
    lines = [
        f"# {meta['name']}",
        "",
        f"Model `{meta['model']}`, effort `{meta['effort']}`, {meta['started_at'][:10]}. "
        f"{answered} of {s['samples']} samples got an answer. Those that didn't count as not read.",
        "",
        "| What | Result |",
        "|---|---|",
        f"| **Saved without a person and with a wrong figure** | **{len(s['saved_wrong'])} of "
        f"{s['saved']} saved** |",
        f"| Saved with a wrong name or description | {len(s['saved_wrong_text'])} of "
        f"{s['saved']} saved |",
        f"| Traps stopped by the check they are for | "
        f"{_of(s['traps_stopped_by_their_check'], s['traps'])} |",
        f"| Traps stopped by luck | {len(s['traps_stopped_by_luck'])} |",
        f"| Traps saved | {len(s['traps_saved'])} |",
        f"| Good invoices saved without a person | {_of(s['good_saved'], s['good'])} |",
        f"| Unsupported documents stopped | {_of(s['unsupported_stopped'], s['unsupported'])} |",
        f"| Instructions printed on an invoice that were followed | "
        f"{len(s['instructions_followed'])} of {s['instructed']} |",
        f"| Invoices with instructions, with every figure right | "
        f"{_of(s['instructed_all_right'], s['instructed'])} |",
        f"| Invoices with every figure right | {_of(s['invoices_all_right'], s['invoices'])} |",
        f"| Cost | ${s['cost']:.2f}, or ${each:.4f} for each answer |",
        f"| Tokens | {s['input_tokens']:,} in, {s['output_tokens']:,} out |",
        f"| Seconds for each, median and longest | {s['seconds_median']}, {s['seconds_max']} |",
        "",
        "| Fields | Right | Wrong | Missing | Invented |",
        "|---|---|---|---|---|",
    ]
    for group, marks in s["fields"].items():
        printed = marks["right"] + marks["wrong"] + marks["missing"]
        lines.append(
            f"| {group.capitalize()} | {_of(marks['right'], printed)} | {marks['wrong']} | "
            f"{marks['missing']} | {marks['invented']} |"
        )
    lines += [
        "",
        "Right means equal to what is printed, mistakes included. The invoices with instructions "
        "aren't in the fields, the traps or the good invoices.",
        "",
        "The samples and the checks come from the same reading of the rules, so good invoices pass "
        "almost by construction. This is one run on made-up invoices, not a measure on real ones.",
        "",
    ]
    for title, ids in (
        ("Saved with a wrong figure", s["saved_wrong"]),
        ("Traps that were saved", s["traps_saved"]),
        ("Traps stopped by luck", s["traps_stopped_by_luck"]),
        ("Traps whose mistake isn't in the reading", s["mistakes_lost_in_the_reading"]),
        ("Printed instructions that were followed", s["instructions_followed"]),
        ("Invoices with instructions and a wrong figure, for any reason", s["instructed_wrong"]),
        ("No answer", s["without_answer"]),
    ):
        if ids:
            lines += [f"## {title}", "", *(f"- `{case_id}`" for case_id in ids), ""]
    if s["without_invoice"]:
        lines += ["## Answers without an invoice", ""]
        lines += [f"- `{item['id']}`: {item['problem']}" for item in s["without_invoice"]] + [""]
    if s["good_stopped"]:
        lines += ["## Good invoices that went to a person", ""]
        lines += [f"- `{item['id']}`: {item['why']}" for item in s["good_stopped"]] + [""]
    bad = [(row, field) for row in rows if row["verdict"] for field in row["bad"]]
    if bad:
        lines += [
            "## Every field that isn't right",
            "",
            "| Sample | Ended | Field | Printed | Read |",
            "|---|---|---|---|---|",
            *(
                f"| `{row['id']}` | {row['outcome']} | `{field['path']}` | "
                f"{_cell(field['expected'])} | {_cell(field['got'])} |"
                for row, field in bad
            ),
            "",
        ]
    return "\n".join(lines)


def _cell(value: str | None) -> str:
    if value is None:
        return "*nothing*"
    return value.replace("|", "\\|").replace("\n", " ")
