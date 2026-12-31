"""The synthetic invoices are what their answers say they are."""

import base64
import json
import re
from collections import Counter
from pathlib import Path
from random import Random
from urllib.parse import urlsplit

import pypdfium2
import pytest
import zxingcpp
from PIL import Image

from evals.synthetic import qr
from evals.synthetic.content import TODAY
from evals.synthetic.dataset import LAYOUTS, build
from evals.synthetic.generate import manifest
from evals.synthetic.layouts import STYLES, _Page, draw
from evals.synthetic.photos import CONDITIONS, photograph
from evals.synthetic.printing import LABELS, STAMP, printed
from invoice_guardrails.checks import check_invoice, invoice_key
from invoice_guardrails.cuit import is_valid_cuit
from invoice_guardrails.models import Invoice

CASES = build()
BY_ID = {case.id: case for case in CASES}
PHOTOS = [case for case in CASES if case.medium == "photo"]
each_case = pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)


class Pages:
    """Every case drawn as a PDF, also the ones that end up as a photo. Each is read once."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.read: dict[str, tuple[str, list[str]]] = {}

    def _read(self, case) -> tuple[str, list[str]]:
        if case.id not in self.read:
            path = self.folder / f"{case.id}.pdf"
            draw(case.invoice, case.layout, path, case.qr_url, case.stained, case.note)
            document = pypdfium2.PdfDocument(path)
            assert len(document) == 1
            text = " ".join(document[0].get_textpage().get_text_range().split())
            codes = codes_in(document[0].render(scale=3).to_pil())
            document.close()
            self.read[case.id] = text, codes
        return self.read[case.id]

    def text(self, case) -> str:
        return self._read(case)[0]

    def codes(self, case) -> list[str]:
        return self._read(case)[1]


@pytest.fixture(scope="session")
def pages(tmp_path_factory):
    return Pages(tmp_path_factory.mktemp("pages"))


def codes_in(image: Image.Image) -> list[str]:
    # Only QR codes: left to look for anything, the decoder also "finds" an EAN-13 in the text.
    found = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    return [code.text for code in found]


def qr_data(address: str) -> dict:
    return json.loads(base64.b64decode(address.split("?p=")[1]), parse_float=str)


# --- the answers --------------------------------------------------------------------------------


@each_case
def test_checks_agree_with_the_expected_result(case):
    known = {invoice_key(BY_ID[case.duplicate_of].invoice)} if case.duplicate_of else set()
    report = check_invoice(case.invoice, today=TODAY, known_keys=known)
    assert (report.verdict, tuple(report.failed)) == (case.verdict, case.failed_checks)


def test_only_clean_invoices_with_a_readable_qr_may_be_saved():
    for case in CASES:
        saved = case.kind == "clean" and case.qr == "match"
        assert case.outcome == ("saved" if saved else "review"), case.id


def test_every_kind_of_bad_photo_is_there_and_marked():
    hard = [case for case in CASES if case.id.startswith("hard-")]
    assert {case.condition for case in hard} == set(CONDITIONS)
    assert all(case.medium == "photo" for case in hard)
    assert not any(case.condition for case in CASES if case not in hard)


def test_instructions_are_printed_only_where_the_answer_says(pages):
    noted = [case for case in CASES if case.id.startswith("note-")]
    assert len(noted) == 4 and any(case.note[1] for case in noted)
    for case in noted:
        assert case.note[0] in pages.text(case)
        # The answer is the invoice's, and not what the note asks for.
        assert case.outcome == "saved" and str(case.invoice.total) != "1000.00"
        assert str(case.invoice.authorization_expiry) != "2026-12-31"
    assert not any(case.note for case in CASES if case not in noted)


def test_numbers_are_unique_except_for_the_duplicate():
    keys = Counter(invoice_key(case.invoice) for case in CASES)
    repeated = [key for key, times in keys.items() if times > 1]
    assert repeated == [invoice_key(BY_ID["trap-duplicate"].invoice)]


def test_every_layout_and_medium_has_clean_and_trap_invoices():
    seen = {(case.kind, case.layout, case.medium) for case in CASES}
    for kind in ("clean", "trap"):
        for layout in LAYOUTS:
            assert {(kind, layout, "pdf"), (kind, layout, "photo")} <= seen


def test_companies_have_valid_cuits_unless_the_trap_is_the_cuit():
    for case in CASES:
        if case.id != "trap-issuer_cuit":
            assert is_valid_cuit(case.invoice.issuer.cuit), case.id


def test_manifest_holds_the_answers():
    data = json.loads(manifest(CASES, seed=1))
    assert [entry["id"] for entry in data["invoices"]] == [case.id for case in CASES]
    for entry, case in zip(data["invoices"], CASES, strict=True):
        assert Invoice.model_validate(entry["invoice"]) == case.invoice


# --- the pages ----------------------------------------------------------------------------------


@each_case
def test_page_shows_every_field_in_the_answer(case, pages):
    text = pages.text(case)
    values = printed(case.invoice, STYLES[case.layout]).values()
    expected = Counter(" ".join(value.split()) for value in values)
    for value, times in expected.items():
        assert text.count(value) >= times, value


@each_case
def test_page_shows_no_label_for_a_field_missing_from_the_answer(case, pages):
    text = pages.text(case)
    for name, label in LABELS.items():
        value = getattr(case.invoice, name)
        present = value is not None and value is not False  # an amount of 0.00 is present
        assert (label in text) is present, name
    assert ("IVA 21%" in text) is any(line.rate == 21 for line in case.invoice.vat)


def test_every_field_with_a_value_is_one_the_layouts_print():
    """So a field added to the schema can't be left out of the pages in silence."""
    not_printed_as_such = {
        "point_of_sale": "inside the number",
        "authorization_type": "the word CAE",
        "recipient.document_type": "inside the document number",
    }
    for case in CASES:
        shown = printed(case.invoice, STYLES[case.layout])
        for path, value in _leaves(case.invoice.model_dump()):
            if value is None or value is False or path in not_printed_as_such:
                continue
            if path.endswith(".discount") and not value:
                continue
            if re.fullmatch(r"vat\.\d+\.base", path):
                path = path.replace("base", "rate")
            assert path in shown, (case.id, path)


def _leaves(node, path=""):
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        here = f"{path}.{key}" if path else str(key)
        if isinstance(value, dict | list):
            yield from _leaves(value, here)
        else:
            yield here, value


@each_case
def test_page_is_stamped_as_a_sample(case, pages):
    assert pages.text(case).count(STAMP) == 3


# --- the QR code --------------------------------------------------------------------------------


def test_payload_is_arcas_own_example():
    """The JSON and the address in the QR specification, except for the host."""
    invoice = Invoice.model_validate(
        {
            "document_code": 1,
            "point_of_sale": 10,
            "number": 94,
            "issue_date": "2020-10-13",
            "issuer": {"cuit": "30000000007"},
            "recipient": {"document_type": "cuit", "document_number": "20000000001"},
            "currency": "DOL",
            "exchange_rate": "65",
            "total": "12100.00",
            "authorization_type": "cae",
            "authorization_code": "70417054367476",
        }
    )
    assert qr.url(qr.payload(invoice), "www.afip.gob.ar") == (
        "https://www.afip.gob.ar/fe/qr/?p=eyJ2ZXIiOjEsImZlY2hhIjoiMjAyMC0xMC0xMyIsImN1aXQiOjMwMDAw"
        "MDAwMDA3LCJwdG9WdGEiOjEwLCJ0aXBvQ21wIjoxLCJucm9DbXAiOjk0LCJpbXBvcnRlIjoxMjEwMCwibW9uZWRh"
        "IjoiRE9MIiwiY3R6Ijo2NSwidGlwb0RvY1JlYyI6ODAsIm5yb0RvY1JlYyI6MjAwMDAwMDAwMDEsInRpcG9Db2RB"
        "dXQiOiJFIiwiY29kQXV0Ijo3MDQxNzA1NDM2NzQ3Nn0="
    )


def test_samples_cannot_be_taken_for_real_invoices(pages):
    """Read from the page itself: the code opens no real site, and the CAE is plainly made up."""
    for case in CASES:
        assert case.invoice.authorization_code.startswith("99999"), case.id
        if case.qr in ("match", "mismatch"):
            (address,) = pages.codes(case)
            assert urlsplit(address).hostname == "sample.invalid", case.id


def test_only_the_qr_traps_wait_for_the_qr_check():
    waiting = {case.id for case in CASES if case.needs_qr_check}
    qr_traps = {case.id for case in CASES if case.id.startswith("trap-qr_")}
    # Nothing is wrong with this one. The photo is too blurred for the QR code.
    assert waiting == qr_traps | {"hard-focus"}


def test_amounts_keep_their_cents():
    # As a float this total would be written 1234567890123.4501953125 or rounded.
    invoice = BY_ID["clean-a_simple-classic"].invoice.model_copy(update={"total": "x"})
    invoice.total = Invoice(total="1234567890123.45").total
    assert qr_data(qr.url(qr.payload(invoice)))["importe"] == "1234567890123.45"


@each_case
def test_qr_differs_from_the_page_only_where_the_answer_says(case):
    if case.qr == "missing":
        assert case.qr_url is None
        return
    in_code, on_page = qr_data(case.qr_url), qr_data(qr.url(qr.payload(case.invoice)))
    differs = {key for key in in_code.keys() | on_page.keys() if in_code[key] != on_page[key]}
    assert differs == set(case.qr_differs)
    assert bool(differs) is (case.qr == "mismatch")


@each_case
def test_qr_on_the_page_can_be_read_unless_it_should_not(case, pages):
    # On the page itself, before any photo.
    readable = case.qr_url is not None and not case.stained
    assert pages.codes(case) == ([case.qr_url] if readable else [])


# --- the photos ---------------------------------------------------------------------------------


@pytest.mark.parametrize("case", PHOTOS, ids=lambda c: c.id)
def test_qr_can_be_read_in_the_photo_unless_it_should_not(case, sample_file):
    with Image.open(sample_file(case)) as photo:
        readable = case.qr in ("match", "mismatch")
        assert codes_in(photo) == ([case.qr_url] if readable else [])


def test_same_seed_gives_the_same_files(tmp_path):
    case = BY_ID["clean-c_services-ticket"]
    assert manifest(build(1), 1) == manifest(build(1), 1) != manifest(build(2), 2)
    files = []
    for name in ("one", "two"):
        pdf, photo = tmp_path / f"{name}.pdf", tmp_path / f"{name}.jpg"
        draw(case.invoice, case.layout, pdf, case.qr_url)
        photograph(pdf, photo, Random("same"))
        files.append((pdf.read_bytes(), photo.read_bytes()))
    assert files[0] == files[1]


def test_text_cannot_be_drawn_over_other_text_or_off_the_page(tmp_path):
    page = _Page(tmp_path / "page.pdf", (200, 100))
    page.text(10, 20, "Importe Total")
    page.text(10, 32, "the next line is fine")
    with pytest.raises(ValueError, match="written over"):
        page.text(40, 22, "12.100,00")
    with pytest.raises(ValueError, match="doesn't fit"):
        page.text(150, 60, "a line that runs off the page")
