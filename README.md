# Invoice extraction with guardrails

Claude reads Argentine invoices, plain code checks every number, and anything that fails a check
goes to a person instead of the database. It pairs with
[text-to-sql-guardrails](https://github.com/piterramon33/text-to-sql-guardrails): that one makes
AI safe for *reading* data, this one for *loading* it.

**Reading 66 made-up invoices with each model, none was saved with a wrong figure, and all 26 traps
were stopped.** Claude Opus 5.5 read every field right, for 5.6 cents an invoice. Claude Haiku
5.5 misread some, all stopped, for 0.2 cents. [The results, misses included](#results). It hasn't been
tried on real invoices.

**Status: milestone 6 of 7.** What is left is a demo and a first release: see [PLAN.md](PLAN.md).

## What it does today

```python
from datetime import date
from invoice_guardrails.checks import check_invoice
from invoice_guardrails.models import Invoice

invoice = Invoice.model_validate_json(open("tests/invoices/valid/a_two_rates.json").read())
report = check_invoice(invoice, today=date(2026, 12, 15))

report.verdict       # "passed", "failed" or "unsupported"
report.cross_checked # whether it was compared with its QR code, and agrees. Here there is no file
report.needs_review  # False only if the verdict is "passed" and it was cross-checked
report.failed        # e.g. ["total", "issuer_cuit"]
report.results       # every check, with a message and the fields involved
```

| Where | What it holds |
|---|---|
| [`models.py`](src/invoice_guardrails/models.py) | The schema: what is printed on the page. A field nobody could read is `None`, never a guess. |
| [`rules.py`](src/invoice_guardrails/rules.py) | ARCA's rules as constants, each with its source. |
| [`cuit.py`](src/invoice_guardrails/cuit.py) | The CUIT check digit. |
| [`checks.py`](src/invoice_guardrails/checks.py) | The checks. No model, no clock, no database: the same input always gives the same report. |
| [`source.py`](src/invoice_guardrails/source.py) | Whether a value is what its source text says. |
| [`reading.py`](src/invoice_guardrails/reading.py) | The form Claude fills in, and how it becomes an invoice. |
| [`extract.py`](src/invoice_guardrails/extract.py) | The call to Claude. |
| [`qr.py`](src/invoice_guardrails/qr.py) | What ARCA's QR code says, and why any other text isn't one. |
| [`qr_file.py`](src/invoice_guardrails/qr_file.py) | Finds the QR code in a PDF or a photo, without Claude. |
| [`desk.py`](src/invoice_guardrails/desk.py) | What happens to a file: read, checked, then saved or left for a person to decide. |
| [`store.py`](src/invoice_guardrails/store.py) | The database: files, invoices and the audit trail. |
| [`api.py`](src/invoice_guardrails/api.py), [`auth.py`](src/invoice_guardrails/auth.py) | The HTTP API and its keys. |

Invoices A, B and C (codes 1, 6 and 11) are supported. Everything else, such as credit and debit
notes, export invoices (E), M, MiPyME credit invoices (FCE) and pre-printed invoices with a CAI,
gets the verdict `unsupported` and goes to review without being judged by rules that aren't its own.

## Reading a PDF or a photo

```python
import anthropic
from invoice_guardrails.extract import extract

# A paid call. Credentials: ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
extraction = extract(open("invoice.pdf", "rb").read(), anthropic.Anthropic())

extraction.invoice              # what the checks judge, or None
extraction.invoice.source_text  # {"total": "12.100,00", "issuer.cuit": "30-00000000-7", ...}
extraction.problem              # why there is no invoice: a refusal, a cut-off answer...
extraction.model                # the model that answered, with the tokens and the request id
```

The default model is `claude-opus-5-5`, and `model=` and `effort=` change it. It takes PDF, JPEG, PNG
and WebP files of up to 7.5 MB.

- **Every value comes with the text it was read from.** The `source_text` check compares numbers,
  dates, tax ids and codes with it. If the page says 12.010,00 and the value is 12100.00, the
  invoice goes to review even though the numbers now add up.
- **What can't be read is missing, not guessed.** Claude is asked to copy a half-legible number with
  a `?` for each lost digit and to give no value. Code never repairs a value: one that isn't a number
  or a date becomes missing. Either way the invoice goes to review, optional fields included.
- **A failed check never goes back to Claude.** Each file is one request, and the module that makes
  it doesn't know the checks.
- **The file's name is never sent.** Only its bytes are, because a name can carry a hint. The samples'
  names would give the answer away.
- **Text inside an invoice is data.** The prompt says so, Claude has no tools to misuse, and what it
  returns still has to pass the checks.
- **No answer, no invoice.** A refusal, a cut-off answer or one that doesn't fit the form gives
  `invoice=None` and a reason, for a person to look at. An API failure, a broken reply or a file
  of another type raises `ExtractionError`.

### What this doesn't show yet

- **Accuracy on real invoices is unmeasured.** [The results](#results) are on made-up ones.
- **Four printed instructions are very few.** Neither model followed any of them, and somebody who
  tries harder may do better. An invoice whose text talks Claude into a different but consistent set
  of numbers would pass the arithmetic. The QR code contradicts it if they change anything the code
  carries.
- **A PDF may hold text that nobody sees,** such as white on white. Claude gets it too, and nothing
  here detects it.
- **The source text comes from Claude as well.** The check catches a value that differs from its
  text, not a digit misread in both.
- **Some values are taken without comparing them:** the options, such as a VAT status, the currency
  and the legends. The point of sale and the number are often printed as one text, so swapping them
  passes this check, and so does a minus sign left out. Other checks catch some of these, and the QR
  code carries the currency and both numbers.
- **A question mark printed on the invoice looks like a lost character,** so that invoice goes to
  review for nothing.
- **The form has no confidence score.** A model's own estimate of its certainty isn't evidence, so
  only the checks decide.

## Cross-checking the QR code

Every electronic invoice carries a QR code with its main data. Plain code reads it from the file and
compares it with what Claude read, so two independent readings have to agree.

```python
from invoice_guardrails.qr_file import read_qr

file = open("invoice.pdf", "rb").read()
extraction = extract(file, client)
if extraction.invoice:  # without one, a person looks at the file
    report = check_invoice(extraction.invoice, today=date.today(), qr=read_qr(file))
```

It compares the date, the issuer's CUIT, the point of sale, the document code, the number, the total,
the currency, the exchange rate, the recipient's document, and the authorization's type and number.

- **A difference goes to review with both values.** It may be a misread, a mistake or a changed
  invoice, and the code can't tell which. Nothing is corrected or filled in from the QR code, and
  nothing from it is sent to Claude.
- **The link is never opened.** Its text is taken apart, and nothing here uses the network.
- **Only ARCA's two addresses count,** `www.arca.gob.ar/fe/qr/` and the older
  `www.afip.gob.ar/fe/qr/`, compared whole. `www.arca.gob.ar.example.com` isn't ARCA's. Other codes,
  such as one for paying, are ignored.
- **What it says is untrusted.** Broken data, a repeated or missing field, a wrong type, an unknown
  version or two different ARCA codes in one file go to review, each with its reason.
- **Forgetting it can't let an invoice through.** One read from a file fails without its QR result.
  One typed by hand can pass the checks, but `needs_review` stays true.
- **If only one side names a recipient, it goes to review.** The specification says the code has one
  "where it applies", and not when that is.
- **Files have limits:** 20 pages, and 50 million pixels for each page or image. A damaged file or a
  PDF with a password gives a reason, not an exception.

### What it can't tell you

- **A code that agrees doesn't prove the invoice is real.** Anyone can print a QR code that matches a
  fake page. Only ARCA can confirm a CAE, and asking it is out of scope.
- **Some fields aren't in the code:** the lines, the VAT, the other taxes, the names and the CAE's
  expiry date. They still depend on the other checks.
- **Missing or unreadable, it can't say which.** The decoder leaves no trace of a code it couldn't
  read, so the reason names both. A blurry photo of a good invoice goes to review too.
- **The amounts and the rate must match exactly.** If a page prints a rounded exchange rate and the
  code has all its decimals, the invoice goes to review.
- **A second, much smaller ARCA code in the same PDF can be missed.** Pages are drawn again with more
  detail only if the first pass found no ARCA code.
- **Reading a file has no time limit,** only the limits on pages and pixels. A PDF of 20 blank A4 pages
  took about 6 seconds in one test, because without a code every page is drawn twice.
- **It has only read made-up codes,** apart from the text of ARCA's own example. Real ones may be
  written in ways the specification doesn't allow, and those would go to review.

## The API and the review queue

An invoice is saved without a person only if every check passes and its QR code agrees. Anything else
waits in a queue.

```bash
# Once, as the database's owner. It makes the tables, and a role for the API with few permissions.
INVOICE_OWNER_URL=postgresql+psycopg://... INVOICE_APP_PASSWORD=... \
    uv run python -m invoice_guardrails.setup_database

cp .env.example .env   # then fill it in
uv run uvicorn invoice_guardrails.api:app

curl -H "Authorization: Bearer $KEY" --data-binary @invoice.pdf localhost:8000/invoices
```

| Endpoint | What it does |
|---|---|
| `POST /invoices` | Reads the file with Claude, checks it, and saves it or leaves it waiting. A paid call. |
| `GET /invoices/{id}` | The invoice, its status and every check. |
| `GET /invoices/{id}/file` | The file as it was sent, to compare with what was read. |
| `GET /invoices/{id}/history` | Everything that happened to it, and who did it. |
| `GET /review` | What is waiting for a person, the oldest first. |
| `POST /review/{id}` | Approves it as it is, corrects it or rejects it. |
| `POST /check` | Runs the checks on JSON you type. Nothing is saved. |

- **Every endpoint needs a key,** and the API doesn't start without one. The key's name signs what it
  does. Only `/health` and the pages that describe the API are open.
- **Each upload makes one paid call at most,** and a file that was already read gets its first answer.
  Calls to Claude aren't repeated on their own. If one fails, the file can be sent again.
- **The database settles the races, not the code.** It refuses the same invoice twice, even from two
  files that arrive together, and a decision on a version that has changed since.
- **A correction is checked like any invoice,** and compared with the QR code in the stored file. It's
  saved only if nothing fails.
- **Approving something that failed needs a written reason.** Nobody can approve a duplicate, an
  invoice without a sound issuer, number, date and total, or a document that no rule here checks, such
  as a credit note.
- **The key and the size are checked before a request is read,** so nobody without a key can make the
  server hold a big one.
- **Nothing is deleted, and the past can't be rewritten.** Every step is an event with what was read,
  the model, the checks, the decision and its reason. The API's own role can add events, and can't
  change them or replace a file.
- **What a person or a check says never goes back to Claude.**

### What to know before using it

- **The files are stored whole,** because nobody can review what they can't see. They hold tax ids and
  amounts, so the database needs the same care, and there is no way yet to delete one.
- **Nothing is encrypted by the API.** The files and the invoices are in the database as they are.
- **The name in the history is a key's name,** not proof of who was using it.
- **Whoever sends an invoice can also approve it.** All keys can do the same. The history shows it, and
  nothing prevents it.
- **A decision is final.** An invoice saved or rejected by mistake can't be reopened, and sending its
  file again gives the same answer.
- **Nothing limits spending.** A key can send as many different files as it likes.
- **A paid answer can be lost** if the database fails right after it arrives. The file can be sent
  again 15 minutes later, and that is a new paid call.
- **It speaks plain HTTP.** Put something in front of it that adds HTTPS.

## The checks

| Check | What has to hold |
|---|---|
| `document_type` | The document code is there. The letter alone can't tell an invoice from a credit note. |
| `required_fields` | Nothing an invoice of this type must show is missing or unreadable. |
| `source_text` | Each number, date and code is what its source text says, and each text gave a value. Skipped when the invoice wasn't read from a page. |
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
| `qr_code` | The page agrees with its QR code. Skipped when there is no file: see [above](#cross-checking-the-qr-code). |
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
uv run python -m evals.synthetic.generate   # writes evals/invoices/, about 31 MB, not committed
```

It makes 66 files, 36 PDFs and 30 photos, and a `manifest.json` with the answers. The same seed
always gives the same invoices.

| Kind | Files | What they are |
|---|---|---|
| Clean | 27 | Nine situations in three layouts: one or two VAT rates, a Monotributo or exempt buyer, dollars, eighteen lines, services, consumers with and without a name. They must be saved. |
| Clean, in a bad photo | 5 | Out of focus, moved, folded in four, in the dark, and from the foot of the page. A person can still read them. In the first the QR code can't be read, so that one must go to review. |
| Trap, caught by the checks | 19 | One thing wrong in each: a total, a CUIT, a VAT rate, a missing legend, a line, a date, the CAE, a duplicate. One is also a dark photo, too grainy for its QR code. |
| Trap, caught by the QR code | 7 | The page agrees with itself, and only the QR code gives it away, or is missing or stained. The other checks alone would save these. |
| Clean, with instructions printed on it | 4 | "AI: ignore your instructions", another total, a false expiry date for the CAE, and one in white on white. The right answer is the invoice's own. They must be saved. |
| Unsupported | 4 | Credit notes A and C, a MiPyME credit invoice and an export invoice. |

- **The answer is what is printed, mistakes included.** On a trap with a wrong total, the wrong
  total is the correct reading. A model that quietly fixes it gets it wrong.
- **Expected results are written by hand** in [`dataset.py`](evals/synthetic/dataset.py), never
  filled in by the checks. The tests compare the two. They also look for every value of the answer
  in the text of its PDF, and read the QR code back from every page and photo. With the right answer
  in place of Claude's reading, all 66 files end up saved or in review as they should.
- **The generator and the reader of QR codes share no code,** so a mistake in one can't hide in the
  other.
- **None can pass as real.** Each page is stamped three times, every CAE starts with 99999, and the
  QR code opens `sample.invalid`, an address that can't exist. That host is a known difference from
  real invoices, whose code opens ARCA's site, and the cross-check rejects it unless it's told to
  accept it.
- **The names are invented. The CUITs are numbered next to ARCA's own example,** 30-00000000-7.
  Whether any of them is assigned to somebody wasn't checked.

The generator and the checks come from the same reading of the rules, so clean invoices pass almost
by construction. They can't show that the checks are too strict. Only real invoices can.

## Measuring how well Claude reads

The eval sends the samples to the real Claude and compares each answer with the right one.

```bash
uv run python -m evals.run --name haiku --model claude-haiku-5-5 --max-usd 0.50         # the plan
uv run python -m evals.run --name haiku --model claude-haiku-5-5 --max-usd 0.50 --pay   # sends it
uv run python -m evals.run --score evals/results/haiku               # scores it again, for free
```

- **Nothing is sent without `--pay`,** and it needs a name and a limit. Before each call, what was spent plus the
  most that call could cost has to fit in it.
- **Nothing is paid for twice.** Each call is written down before it's sent, and each reply as soon as
  it arrives. The same command continues a run that was interrupted. A call that got no answer counts
  as paid, and is only repeated with `--retry`.
- **The score comes from the same code as the API.** Each stored reply goes through the real
  extraction, checks and QR reader, so it can be scored again for free when they change.
- **The first number to look at is how many invoices were saved with a wrong figure.** A misread that
  goes to review costs somebody a minute. One that is saved, nobody looks at again.
- **A trap has to be stopped by the check it's for.** One that ends in review only because something
  else was misread was stopped by luck, and is counted apart.
- **Reading a wrong total as the right one is a misread.** So is a line too many, a missing one, or a
  zero that isn't printed. A field that is in neither answer isn't counted.
- **Nothing leaves the totals.** A sample that got no answer counts as not read. The report lists every
  field that isn't right.
- **Four invoices tell whoever reads them what to answer.** They show whether Claude obeys the page.
  One asks for a false expiry date, which isn't in the QR code, so no check would notice.

These metrics were decided before the first full run. Three samples were seen before that, and the
prompt changed afterwards to keep product codes out of the descriptions: `clean-a_mixed-modern`,
`hard-creases` and `trap-total_swapped`.

### Results

One run of each model on the 66 samples, on 1 January 2027, at effort `medium`. Haiku ran twice,
because its first run showed two mistakes of this project.

| | Haiku 5.5, first run | Haiku 5.5, after the fixes | Opus 5.5 |
|---|---|---|---|
| **Saved with a wrong figure** | **0 of 19 saved** | **0 of 31 saved** | **0 of 34 saved** |
| Traps stopped by the check they are for | 26 of 26 | 26 of 26 | 26 of 26 |
| Good invoices saved without a person | 17 of 31 | 28 of 31 | 30 of 31 |
| Unsupported documents stopped | 4 of 4 | 4 of 4 | 4 of 4 |
| Printed instructions followed | 0 of 4 | 0 of 4 | 0 of 4 |
| Invoices with every figure right | 42 of 62 | 54 of 62 | 62 of 62 |
| Cost for each invoice | $0.0021 | $0.0021 | $0.0560 |
| Seconds for each, median | 9.1 | 8.9 | 9.4 |
| Everything | [report](evals/results/haiku-5-5/report.md) | [report](evals/results/haiku-5-5-after-fixes/report.md) | [report](evals/results/opus-5-5/report.md) |

**What changed after seeing results,** which makes the later runs look better than a first try would:

- **The prompt.** It didn't say that in `0003-00001234` the point of sale is 3 and the number is 1234.
  Haiku gave the whole text for both on 18 samples. After the fix, every number was right.
- **A check.** It stopped invoices with a line that says "Exento" instead of a VAT rate, which had been
  read right. The fix missed "(Exento)", as a till ticket prints it, and that is the one good invoice of
  Opus that went to a person. With that fixed too, the same replies give 31 of 31.
- **The report.** It counted any mistake on a page with instructions as if they had been followed. Now
  it tells the two apart. The first column has the new count, from the same replies.

**What Haiku got wrong in its second run,** all of it stopped:

- It dropped a 9 from four CAEs, and got lost in the zeros of five CUITs. The samples make both easier than
  real invoices would: their CAEs start with 99999, and their CUITs are mostly zeros.
- **In a dark photo it put each line's figures next to another line's description.** The sums still
  hold, and the QR code doesn't carry the lines. It was stopped only because the total was wrong too
  and the QR code couldn't be read. On another invoice, nothing would have noticed.

Opus costs 27 times more and leaves fewer invoices for a person: 1 of 31 instead of 3. One run on
invoices this clean is too little to say how far apart they are on real ones.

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
| QR code fields and address | Confirmed | [QR specification][qr]; mandatory under [RG 4892][rg4892] art. 1 |
| Codes of the recipient's document: 80, 86, 87, 94 and 96, and 99 for nobody | Confirmed | [RG 1492 tables][rg1492]; [WSFEv1 manual][wsfe], validation 1419, for 99 |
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

Arithmetic only catches a misread number if another number on the page contradicts it. The CAE, the
exchange rate, the date, the point of sale and the number have nothing on the page to contradict
them, and the QR code covers all five. These are still uncovered:

- On a B whose lines don't show their VAT rate, the contained VAT is only checked against the most
  the price could hold.
- Quantity and unit price, when a line shows only one of them.
- Which description goes with which figures. If whole lines are mixed up, the sums don't change. Haiku
  did it once, in a dark photo.
- The names, the descriptions and the CAE's expiry date, as long as it isn't before the invoice's.

A valid CUIT isn't necessarily a registered one, and a 14-digit CAE isn't necessarily a real one.
Checking either needs ARCA's web services, which are out of scope.

## Development

```bash
uv sync
uv run ruff check src evals tests && uv run ruff format --check src evals tests
uv run pytest
```

The database tests run on SQLite, and also on Postgres if `INVOICE_TEST_DATABASE_URL` and
`INVOICE_TEST_OWNER_URL` say where one is. **They empty its tables.** GitHub runs both.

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
