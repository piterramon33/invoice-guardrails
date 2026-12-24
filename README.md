# Invoice extraction with guardrails

Claude reads Argentine invoices, plain code checks every number, and anything that fails a check
goes to a person instead of the database. It pairs with
[text-to-sql-guardrails](https://github.com/piterramon33/text-to-sql-guardrails): that one makes
AI safe for *reading* data, this one for *loading* it.

**Status: milestone 2 of 7.** The invoice schema, the checks and a generator of synthetic invoices
are done, with no model calls yet. Reading the PDFs and photos, the QR cross-check, the API and the
review queue come next: see [PLAN.md](PLAN.md).

## What it does today

```python
from datetime import date
from invoice_guardrails.checks import check_invoice
from invoice_guardrails.models import Invoice

invoice = Invoice.model_validate_json(open("tests/invoices/valid/a_two_rates.json").read())
report = check_invoice(invoice, today=date(2026, 12, 15))

report.verdict       # "passed", "failed" or "unsupported"
report.needs_review  # True for anything but "passed"
report.failed        # e.g. ["total", "issuer_cuit"]
report.results       # every check, with a message and the fields involved
```

| Where | What it holds |
|---|---|
| [`models.py`](src/invoice_guardrails/models.py) | The schema: what is printed on the page. A field nobody could read is `None`, never a guess. |
| [`rules.py`](src/invoice_guardrails/rules.py) | ARCA's rules as constants, each with its source. |
| [`cuit.py`](src/invoice_guardrails/cuit.py) | The CUIT check digit. |
| [`checks.py`](src/invoice_guardrails/checks.py) | The checks. No model, no clock, no database: the same input always gives the same report. |

Invoices A, B and C (codes 1, 6 and 11) are supported. Everything else, such as credit and debit
notes, export invoices (E), M, MiPyME credit invoices (FCE) and pre-printed invoices with a CAI,
gets the verdict `unsupported` and goes to review without being judged by rules that aren't its own.

## The checks

| Check | What has to hold |
|---|---|
| `document_type` | The document code is there. The letter alone can't tell an invoice from a credit note. |
| `required_fields` | Nothing an invoice of this type must show is missing or unreadable. |
| `type_letter` | The printed letter is the one that goes with the code. |
| `numbering` | Point of sale from 1 to 99998, number of up to 8 digits. |
| `type_parties` | This issuer can give this recipient this type. |
| `type_vat` | An A shows its VAT, and the Law 27.618 legend if the buyer is Monotributo. A C shows no VAT. |
| `transparency` | A B shows the VAT contained in its price, with the consumer legend where it applies. |
| `not_negative` | No total, tax or base is below zero. A discount line may be. |
| `line_amounts` | Quantity times unit price, less the discount, is the line's amount. |
| `line_sum` | The lines add up to the net amount (A) or to the subtotal (B and C). |
| `total` | Net, VAT and other taxes add up to the total. |
| `vat_rates` | Each rate exists, and appears once. |
| `vat_amounts` | Each VAT amount is its rate applied to its base. |
| `contained_vat` | The VAT inside a B's price fits its lines. |
| `issuer_cuit`, `recipient_cuit` | The number matches its check digit. |
| `recipient_id` | The recipient has a CUIT, or a document on big sales to consumers. |
| `dates` | The issue date is one ARCA could have authorized by today. |
| `authorization_code` | The CAE has 14 digits. |
| `authorization_expiry` | The CAE doesn't expire before the invoice's date. This project's own rule, not ARCA's: see [Still open](#still-open). |
| `duplicate` | Same issuer, point of sale, document type and number not loaded before. |

### Rounding

**One cent for each rounded figure behind an amount.** A total made of printed amounts may be off by
0.01. A sum of ten lines may be off by 0.10. VAT follows the number of lines too, because it may
have been rounded on each one. A line's own amount also gets what rounding its unit price can move:
1,000 washers at a printed 0.33 can honestly cost 333.33.

ARCA's web service is more lenient. It accepts an error of up to 0.01 **or** up to 0.01% of the
amount. The second half isn't used here, because 0.01% of a 10,000,000 invoice is 1,000 pesos,
enough to hide a misread digit. An authorized invoice that relies on it goes to review.

ARCA publishes no tolerance for line items, since its service never sees them. That part is this
project's own choice.

## Synthetic invoices

Real invoices hold other people's tax IDs and amounts, so accuracy will be measured on invented
ones, each with its known correct answer.

![Three samples: a PDF with boxes, a photo of a modern layout and a till ticket](docs/samples.jpg)

```bash
uv run python -m evals.synthetic.generate   # writes evals/invoices/, about 26 MB, not committed
```

It makes 56 files, 32 PDFs and 24 photos, and a `manifest.json` with the answers. The same seed
always gives the same invoices.

| Kind | Files | What they are |
|---|---|---|
| Clean | 27 | Nine situations in three layouts: one or two VAT rates, a Monotributo or exempt buyer, dollars, eighteen lines, services, consumers with and without a name. They must be saved. |
| Trap, caught by the checks | 18 | One thing wrong in each: a total, a CUIT, a VAT rate, a missing legend, a line, a date, the CAE, a duplicate. |
| Trap, waiting for the QR cross-check | 7 | The page agrees with itself, and only the QR code gives it away, or is missing or stained. The checks alone would save these today. |
| Unsupported | 4 | Credit notes A and C, a MiPyME credit invoice and an export invoice. |

- **The answer is what is printed, mistakes included.** On a trap with a wrong total, the wrong
  total is the correct reading. A model that quietly fixes it gets it wrong.
- **Expected results are written by hand** in [`dataset.py`](evals/synthetic/dataset.py), never
  filled in by the checks. The tests compare the two. They also look for every value of the answer
  in the text of its PDF, and read the QR code back from every page and photo.
- **None can pass as real.** Each page is stamped three times, every CAE starts with 99999, and the
  QR code opens `sample.invalid`, an address that can't exist. That host is a known difference from
  real invoices, whose code opens ARCA's site.
- **The names are invented. The CUITs are numbered next to ARCA's own example,** 30-00000000-7.
  Whether any of them is assigned to somebody wasn't checked.

The generator and the checks come from the same reading of the rules, so clean invoices pass almost
by construction. They can't show that the checks are too strict. Only real invoices can.

## Where each rule comes from

Checked against ARCA's own documents on 22 and 23 December 2026.

| Rule | Status | Source |
|---|---|---|
| VAT rates are 0, 2.5, 5, 10.5, 21 and 27% | Confirmed | [ARCA table of VAT conditions][vat-table]; 21, 27 and half of 21 also in [art. 28 of the VAT law][vat-law] |
| Document codes 1, 6 and 11 are invoices A, B and C | Confirmed | [ARCA table of document types][type-table] |
| An A goes to a responsable inscripto or Monotributo, with the rate, the VAT and other taxes shown | Confirmed | [RG 1415][rg1415] art. 15 a, Annex II A IV.a.1 |
| An A to Monotributo carries the Law 27.618 legend, since 1 July 2021 | Confirmed | [RG 1415][rg1415] art. 15 a |
| A B goes to exempt, non-taxable, uncategorized and final-consumer buyers | Confirmed | [RG 1415][rg1415] art. 15 b |
| **A B must show the VAT contained in its price** | Confirmed | [RG 5614][rg5614] art. 2, [RG 1415][rg1415] Annex II A IV.a.2 and B g.1, [VAT law][vat-law] art. 39 |
| ...for every issuer since 1 April 2025, and for large companies since 1 January 2025 | Confirmed | [RG 5614][rg5614] art. 6 |
| A C is issued by Monotributo or exempt issuers | Confirmed | [RG 1415][rg1415] art. 16 |
| A C shows no VAT, and has no exempt or untaxed amounts | Confirmed | [RG 1415][rg1415] Annex II A IV.b for Monotributo; [WSFEv1 manual][wsfe], `ImpIVA`, `ImpOpEx` and `ImpTotConc`, for every C |
| Fields every invoice must show, including the CAE and its expiry date | Confirmed | [RG 1415][rg1415] Annex II A I to III, [RG 4291][rg4291] art. 14 |
| Any buyer but a final consumer is identified by name and CUIT | Confirmed | [RG 1415][rg1415] Annex II A II.a, c, e and f |
| Net, untaxed, exempt, other taxes and VAT add up to the total | Confirmed | [WSFEv1 manual][wsfe], validation 10048 |
| Tolerance of 0.01 or 0.01% on header amounts | Confirmed, applied more strictly | [WSFEv1 manual][wsfe], `ImpTotal`, `ImpIVA` and `AlicIVA` |
| Numbering is separate for each point of sale and each document type | Confirmed | [RG 1415][rg1415] Annex II A V.4 |
| An invoice may be dated up to 5 days after its authorization, within the month; 10 days for services | Confirmed | [RG 4291][rg4291] art. 9, [WSFEv1 manual][wsfe], `CbteFch` |
| Consumers are identified from 10,000,000 pesos, since 1 July 2026 | Confirmed | [RG 1415][rg1415] Annex II A II.d.2, as replaced by RG 5866/2026 |
| A CAE or CAEA has 14 digits | Confirmed | [QR specification][qr], `codAut` |
| QR code fields (used in milestone 4) | Confirmed | [QR specification][qr]; mandatory under [RG 4892][rg4892] art. 1 |
| CUIT check digit | **Tested, no official text** | See below |
| What the CAE expiry date requires | **Unverified** | See below |

The QR code holds a URL, `https://www.arca.gob.ar/fe/qr/?p=` and then a Base64 JSON. ARCA's own
example still uses the older `www.afip.gob.ar` address. The fields are `ver`, `fecha`, `cuit`,
`ptoVta`, `tipoCmp`, `nroCmp`, `importe`, `moneda`, `ctz`, `tipoCodAut` (`E` for CAE, `A` for CAEA)
and `codAut`, plus `tipoDocRec` and `nroDocRec` when the recipient is identified.

### Still open

- **Two start dates.** The rule on Monotributo buyers changed on 1 July 2021, and the texts read don't
  say what came before, so an earlier B to one isn't judged. The consumer threshold is in force from
  1 July 2026, but the article of RG 5866/2026 on how it applies wasn't read.
- **CUIT check digit.** No ARCA document with the algorithm was found. The code uses the one
  published everywhere else, modulo 11. Tested on the 447 CUIT-shaped numbers in the ARCA documents
  read for this project, it matches 440. The other seven are four placeholders in the developer
  manual, such as 33333333333, and three rows of an [RG 1492 table][rg1492].
- **CAE expiry date.** ARCA's manual only calls it the expiry of the authorization. In its examples
  it is always ten days after the invoice date, but a pattern isn't a rule. The date must be there
  and can't be earlier than the invoice's. That second half is this project's own rule: an earlier
  date is far more likely a misread than a real invoice.
- **Zeros under the transparency rule.** The text doesn't say whether "IVA Contenido" or "Otros
  Impuestos Nacionales Indirectos" must be printed when they are zero. If one is missing and could
  be zero, the check says `unverified` and doesn't stop the invoice.
- **Whether a B's lines include VAT.** The checks assume a B prints final prices. The rules imply it
  by calling the VAT "contained", but none of the texts read says so outright.

## What the checks can't catch

Arithmetic only catches a misread number if another number on the page contradicts it. These have
nothing to contradict them:

- The CAE and the exchange rate. The QR code carries both, so milestone 4 covers them.
- The date, point of sale and number, as long as they stay possible. Also in the QR code.
- On a B whose lines don't show their VAT rate, the contained VAT is only checked against the most
  the price could hold.
- Quantity and unit price, when a line shows only one of them.

A valid CUIT isn't necessarily a registered one, and a 14-digit CAE isn't necessarily a real one.
Checking either needs ARCA's web services, which are out of scope.

## Development

```bash
uv sync
uv run ruff check src evals tests && uv run ruff format --check src evals tests
uv run pytest
```

The test invoices are hand-written and fictional. Their CUITs are the examples in ARCA's own QR
specification. [`failing.json`](tests/invoices/failing.json) lists the broken ones: each is a valid
invoice with something changed, and must fail exactly the check it breaks and no other.

This is a portfolio project, not tax advice.

## License

MIT

[rg1415]: https://www.argentina.gob.ar/normativa/nacional/norma-81316/actualizacion
[rg4291]: https://biblioteca.afip.gob.ar/dcp/REAG01004291_2018_08_02
[rg4892]: https://www.boletinoficial.gob.ar/detalleAviso/primera/239173/20201224
[rg5614]: https://www.argentina.gob.ar/normativa/nacional/norma-407183/texto
[rg1492]: https://biblioteca.arca.gob.ar/pdfp/rg_afip_1492_2003_a002.htm
[vat-law]: https://www.argentina.gob.ar/normativa/nacional/decreto-280-1997-42701/actualizacion
[vat-table]: https://www.afip.gob.ar/fe/documentos/OperacionCondicionIVA.xls
[type-table]: https://www.afip.gob.ar/fe/documentos/TABLACOMPROBANTES.xls
[wsfe]: https://www.arca.gob.ar/ws/documentacion/manuales/manual-desarrollador-ARCA-COMPG.pdf
[qr]: https://www.afip.gob.ar/fe/qr/documentos/QRespecificaciones.pdf
