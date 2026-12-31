"""Writes the synthetic invoices and their answers.

uv run python -m evals.synthetic.generate [--out evals/invoices] [--seed 1] [--only TEXT]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from evals.synthetic.content import TODAY
from evals.synthetic.dataset import Case, build
from evals.synthetic.layouts import draw
from evals.synthetic.photos import hard_photograph, photograph

OUT = Path(__file__).parents[1] / "invoices"


def answer(case: Case) -> dict[str, object]:
    return {
        "id": case.id,
        "file": case.file,
        "kind": case.kind,
        "why": case.why,
        "layout": case.layout,
        "medium": case.medium,
        "outcome": case.outcome,
        "verdict": case.verdict,
        "failed_checks": list(case.failed_checks),
        "needs_qr_check": case.needs_qr_check,
        "duplicate_of": case.duplicate_of,
        "qr": {"state": case.qr, "url": case.qr_url, "differs": list(case.qr_differs)},
        "invoice": case.invoice.model_dump(mode="json", exclude={"source_text"}),
        # Only on the samples that have them, so the older answers stay as they were.
        **({"condition": case.condition} if case.condition else {}),
        **({"note": case.note[0], "hidden": case.note[1]} if case.note else {}),
    }


def write(case: Case, folder: Path, seed: int = 1) -> Path:
    path = folder / case.file
    if case.medium == "pdf":
        draw(case.invoice, case.layout, path, case.qr_url, case.stained, case.note)
        return path
    with TemporaryDirectory() as scratch:
        pdf = Path(scratch) / "page.pdf"
        draw(case.invoice, case.layout, pdf, case.qr_url, case.stained, case.note)
        rng = Random(f"{seed}/{case.id}/photo")
        if case.condition:
            hard_photograph(pdf, path, rng, case.condition)
        else:
            photograph(pdf, path, rng)
    return path


def manifest(cases: list[Case], seed: int) -> str:
    data = {"seed": seed, "today": TODAY.isoformat(), "invoices": [answer(c) for c in cases]}
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the synthetic invoices and their answers.")
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--only", default="", help="only the ids that contain this text")
    args = parser.parse_args()

    cases = build(args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "manifest.json").write_text(manifest(cases, args.seed), "utf-8", newline="\n")
    chosen = [case for case in cases if args.only in case.id]
    for case in chosen:
        write(case, args.out, args.seed)
        print(case.file)
    kinds = Counter(case.kind for case in chosen)
    print(f"{len(chosen)} files in {args.out}: " + ", ".join(f"{n} {k}" for k, n in kinds.items()))


if __name__ == "__main__":
    main()
