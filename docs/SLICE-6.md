# Slice 6: scanned and photographed documents, and correcting key fields (plan, not yet a contract)

Status: PLAN for review (written 2026-12-16). No code was written, nothing was installed or
downloaded. **UNVERIFIED** marks a fact or legal question that has not been checked against a primary
source. **ASSUMPTION** marks a default I chose and the user may change.

Goal: a user can upload a scanned PDF, JPG or PNG of a policy. It is read locally, stored privately,
made searchable and quotable, and labelled as a machine reading of a scan. The user confirms or
corrects the key fields. No value read from a scan is used to compute cover or a deadline until the
user has confirmed it.

```text
upload (PDF | PNG | JPEG) -> validate -> blob -> ingest_job
worker, in a limited child process:
   per page: usable text layer? -> take it (text_source = text_layer)
             else render (PDF) or decode (image) -> normalise -> quality check -> OCR (text_source = ocr)
   -> segment -> extract fields (model, verified verbatim against the page reading, as today)
   -> per-field confidence -> embed -> store -> ready | needs_review
user: GET /v1/documents/{id}                       what was read, how, and what needs confirmation
      PUT /v1/documents/{id}/fields/{name}         confirm or correct (new version, never overwrite)
later flows use "usable" values only: confirmed, or read from a real text layer
```

## What the code does today (read before building)

- `libs/ingestion/extract.py`: pypdf text layer only. Images raise `NoTextLayer`; the worker sets
  `needs_review` / `ocr_not_supported`.
- `NoTextLayer` is raised only when **every** page is empty. In a mixed PDF, scanned pages are
  silently dropped today. This slice decides per page.
- `libs/documents/validation.py` already accepts PDF, PNG and JPEG by magic bytes, with 10 MB,
  40 pages and 50 million pixels. Image checks read headers only; nothing decodes pixels yet.
- `apps/worker/isolation.py`: parsing runs in a spawned child with a 60 s limit and a 1.5 GiB address
  space limit. The child inherits the worker's environment (database URL included), and killing it
  would not kill a grandchild OCR process.
- `ingest_job` has no reclaim of a stale `running` job. Long OCR jobs make this matter.
- `document_field` is one row per name, overwritten by the worker (`ON CONFLICT DO UPDATE`).
- `private_chat.py` uses `policy_start_date` for waiting-period arithmetic; the claim flow parses
  deadlines from clause quotes. Both must learn where text came from.
- `python:3.12-slim` has no OCR engine and no TrueType fonts. `pillow==13.0.0` is already in
  `.wheelhouse` (through `fpdf2`).

## Decisions (each with a recommended default; user to confirm)

### D1. OCR engine: Tesseract 5 as a system package, run as a subprocess (recommended)

| Option | Fit for printed Indian policies | Licence | Download | Runs on | Verdict |
| --- | --- | --- | --- | --- | --- |
| **Tesseract 5.5 (Debian package, `tessdata_fast`)** | Good on clean printed English; weak on poor photos and complex tables. Gives per-word confidence and boxes. Hindi data is small | Engine Apache-2.0 (**UNVERIFIED** this session); `tessdata_fast` Apache-2.0 (checked) | about 8 MB of named packages plus shared libraries (below) | CPU | **Default** |
| PaddleOCR (PP-OCR) | Likely better on photos and tables, has Devanagari models (**UNVERIFIED** on our material) | Apache-2.0 (PyPI, checked) | `paddlepaddle` wheel 195 MB, plus `paddleocr`, its dependencies and models (not sized) | CPU or GPU | Too heavy; native stack is large |
| RapidOCR (PP-OCR models on ONNX Runtime) | Similar models, much lighter runtime; Devanagari recogniser about 8 MB (third-party mirrors) | Apache-2.0 per third-party mirrors (**UNVERIFIED**) | not sized | CPU | **First fallback** if Tesseract fails the eval |
| docTR | Good detection; no official Hindi recogniser found (**UNVERIFIED**) | Apache-2.0 (checked) | `torch` wheel 539 MB plus CUDA packages | CPU or GPU | Rejected on size |
| Local vision model (`qwen3.5:4b` in Ollama) | Reads layouts well but **generates** text: can invent or "tidy" a digit, gives no word confidence, and follows instructions printed in the image | Apache-2.0 (Ollama page, checked) | 0 if the installed tag has vision (3.3 or 4.0 GB otherwise) | GPU, competes with the LLM | Rejected as the reader |

Why Tesseract: verbatim quoting needs a reader that transcribes and does not compose; it needs no
GPU, so it never evicts `llama3.1:8b` or `bge-m3` from the 8 GB card; it adds no Python native
extension; and it is by far the smallest. The honest cost is accuracy on phone photos. The eval
measures that, and D5 means a misread cannot silently become a number we calculate with.

Use the CLI with TSV output (`tesseract <in> <out> -l eng --psm 3 tsv`), not `pytesseract` or
`tesserocr`: stdlib `subprocess` is enough. Keep the engine behind a small `OcrEngine` Protocol so
RapidOCR can replace it. A vision model as a second reader that only raises "these two readings
disagree" is a possible later experiment; it would never supply a value.

### D2. PDF rasteriser: `pypdfium2` (recommended)

Alternatives: poppler-utils `pdftoppm` (a subprocess, GPL, **UNVERIFIED**); pulling embedded images
out with `pypdf` (no new dependency, but breaks on tiled, rotated or vector-drawn pages, so it would
read some pages wrongly or not at all). `pypdfium2` 5.15.2: 4.0 MB wheel, "BSD-3-Clause,
Apache-2.0, dependency licenses" (PyPI metadata). It bundles the PDFium C++ library, so it runs only
inside the limited child.

### D3. Which uploads are accepted

- PDF (scanned, photographed-into-PDF, or mixed), PNG, JPEG. Type by magic bytes, as today.
- One image is one single-page document. A multi-page policy must be one PDF (open question 2).
- HEIC, TIFF, WebP, Office files and password-protected PDFs stay rejected.
- Limits stay 10 MB, 40 pages, 50 million pixels (open question 3).
- A PDF page counts as **scanned** when it has no usable text layer, **or** when one image covers
  most of the page (at least 80%, **ASSUMPTION**). Scanner apps often embed their own invisible OCR
  text of unknown quality; we read the picture ourselves and do not trust that layer.
- Images are turned upright using EXIF orientation and Tesseract orientation detection.

### D4. Quality detection

Before OCR (Pillow only): short side at least 1000 px; blur score (variance of an edge filter);
mean brightness and contrast. After OCR: length-weighted mean word confidence, share of words below
60, character count, and share of characters outside the expected script.

Each page gets `quality = good | poor | unreadable` plus reason codes (`low_resolution`, `blurry`,
`dark`, `low_contrast`, `low_confidence`, `unsupported_script`, `no_text`). All thresholds are
starting values in one module, calibrated on the eval and reported.

- All pages unreadable: `needs_review` / `low_quality_scan` (or `unsupported_language`).
- Some pages unreadable: `ready`, those pages are not indexed and are listed to the user as "could
  not read". Answers and checklists say that pages are missing.
- `poor` pages are indexed and quotable, flagged, and never used for arithmetic.

### D5. Confirmation rule (the central safety rule)

Critical fields: `sum_insured`, `policy_start_date`, `policy_end_date`, `insured_name`,
`policy_number`. `product_name` is not critical.

**Recommended: every critical field read from a scanned page needs user confirmation, whatever its
confidence.** Confidence only orders and highlights them. A threshold rule ("confirm only below
90") was considered and rejected as the default: OCR can be confidently wrong, so it cannot support
a wrong-value rate of zero. A concrete case: the rupee sign can be read as a digit, turning
`₹5,00,000` into `75,00,000`, which is a valid Indian number (**UNVERIFIED** how often Tesseract
does this; the fakes must test it). The cost is about five confirmations per scanned policy.

Text-layer fields keep today's behaviour (usable without confirmation) and may also be corrected.

A **usable value** is: a `confirmed` or `corrected` user value, else a text-layer reading, else
nothing. All arithmetic and every "your policy starts on" statement uses usable values only. A user
value must pass the same shape checks (`parse_date`, `parse_inr_amount`) or it is refused with 422.

To confirm, the client sends the value itself, not a `true` flag, so the act is a positive statement
of a value and not a blind "OK" button.

### D6. Figures inside clause text from a scan

Deadlines ("within 30 days"), waiting periods and co-payment percentages live in clauses, not in the
six fields. **Recommended for v1: never compute from clause text that came from OCR.** The quote is
shown with "read from a scan; check this against your page", `rule` and `due_date` stay empty, and a
date-dependent coverage question answers "cannot determine" for that part.

This is a real loss of usefulness for scanned policies. The alternative, letting the user confirm an
individual clause reading and then computing from it, is a clean follow-up slice (open question 1).

### D7. Corrections are new versions with provenance

The machine reading in `document_field` is never edited by the user. Each confirmation or correction
is a new row in an append-only table. Latest row wins. The worker never writes that table, so
reprocessing cannot undo what the user said. API and wording always distinguish:

- "The document says: …" (text layer, with quote and page)
- "We read from your scan: … (please confirm)"
- "You confirmed: …"
- "You corrected this to: … (we read: …)"

A user value is never presented as `policy_says`; it is `user_stated`. Editing text, passages or
quotes is not allowed.

### D8. Previews: none in this slice

There is no web front end. The API returns the page number and a bounding box for each field; the
person checks their own copy. Rendering page crops means storing derived images that must be deleted
with the document and the account. Do it with the front end (open question 4).

### D9. Old documents

`POST /v1/documents/{id}/reprocess` queues a job again for the user's own document (useful for every
`ocr_not_supported` row). It returns 409 while one is queued or running.

## How OCR text flows into quotes and citations

- The page reading is assembled from OCR words in reading order and keeps a word-to-character map.
  It then goes through the same tidy and segmentation code as text-layer text.
- **No correction of OCR text, ever:** no spell checking, no dictionary fixes, no model clean-up.
  A clean-up model would make quotes look right while matching nothing on the page.
- Verbatim verification is unchanged and checks the quote against the stored reading. For scanned
  pages that proves "this is in our reading", not "this is in your document". So every scan-backed
  citation carries `read_by = ocr` (and `poor` where it applies), and templates say "our reading of
  page N of your scan", not "your policy says".
- Fuzzy matching is not introduced. A quote that does not match exactly is dropped, as today.
- `Citation.bbox` (already in the domain model) is filled from the word map.
- A misread that drops or changes "not" can flip the meaning of a clause, and no code check sees it.
  The scan notice on every such answer and checklist is mandatory (checked in `libs/safety`), and
  passages from `unreadable` pages never exist. Open question 5 asks whether scans should be limited
  further.

## Security of hostile images and PDFs

| Control | Value (start) |
| --- | --- |
| Where parsing happens | Only in the worker's child processes. The API never decodes pixels or renders pages |
| Child environment | Empty except `PATH`, locale and `OMP_THREAD_LIMIT=1`; no database URL or secrets |
| Process group | Child starts its own session; timeout or crash kills the whole group, including `tesseract` |
| Time | 30 s per page for `tesseract`, 10 min per document |
| Memory | `RLIMIT_AS` 1.5 GiB (keep); also `RLIMIT_CPU`, `RLIMIT_FSIZE`, `RLIMIT_NOFILE` |
| Pixels | `Image.MAX_IMAGE_PIXELS` set; render scale computed from page size so output is at most about 12 million pixels at about 300 DPI; long side downscaled for OCR |
| Pages | 40; no recursion into embedded files; no PDF scripting or forms rendering |
| Temp files | Private per-job directory, mode 0700, removed in `finally` |
| Command line | Fixed argument list, no shell, no user-controlled string |
| Model files | Only the pinned Debian `traineddata`. 2026 Tesseract flaws are triggered by crafted `traineddata` files (Red Hat CVE-2026-73066, CVE-2026-88053), so none is ever user-supplied |

Not covered by these: network isolation and a read-only filesystem for the child. That needs a
separate unprivileged container with no network for OCR; it is a deployment item and must be done
before real users. Malware scanning stays the existing no-op hook.

## What must be downloaded (needs user approval before any of it)

Figures from packages.debian.org (trixie, amd64) and pypi.org, checked 2026-12-16.

| Item | Download | Installed | Needed |
| --- | --- | --- | --- |
| `tesseract-ocr` 5.5.0-1+b1 | 429 kB | 2,279 kB | now |
| `libtesseract5` | 1,384 kB | 3,948 kB | now |
| `libleptonica6` 1.84.1-4 | 1,041 kB | 2,891 kB | now |
| `tesseract-ocr-eng` | 1,556 kB | 4,032 kB | now |
| `tesseract-ocr-osd` (required dependency) | 2,922 kB | 10,331 kB | now |
| Other shared libraries (ICU, cairo, pango, glib, image codecs, curl, archive, …) | **not measured**, estimate 20 to 30 MB | not measured | now |
| `fonts-dejavu-core` (renders fake scans; has `₹`) | **UNVERIFIED**, about 1 to 2 MB | | tests only |
| `pypdfium2` 5.15.2 wheel | 4.0 MB | | now |
| `pillow` 13.0.0 wheel | 0 (already in `.wheelhouse`, 7.1 MB) | | now a runtime dependency |
| `tesseract-ocr-hin` | 894 kB | 1,112 kB | **not now** |

Total for this slice: roughly **30 to 40 MB**, most of it the unmeasured libraries.

How to get it on the slow container network (about 40 KB/s):

1. In a throwaway container, run `apt-get update` and `apt-get install --print-uris
   --no-install-recommends tesseract-ocr fonts-dejavu-core` to get the exact list, sizes and
   checksums. The index download itself is several MB (some minutes). **Report the measured total
   and get approval before downloading the packages.**
2. Extend `scripts/wheelhouse.ps1` to download those `.deb` files on the host into
   `.wheelhouse/debs`, verifying SHA-256, and have `dev.Dockerfile` install them with `dpkg -i` (same
   pattern as the wheels). A plain `apt-get` in the Dockerfile would take roughly 15 to 20 minutes.
3. Run `uv lock` on the host for `pypdfium2`, then `just wheelhouse`.

Check the base image's release first (`cat /etc/os-release`); the figures assume Debian trixie
(**UNVERIFIED** for the locally cached image). CI needs one `apt-get install` step for the same
packages.

## Database (migration `0006`, down_revision `0005`)

```text
document_page(                                  -- one row per page, written by the worker
  document_id text, owner_user_id text, page int,
  text_source text check in ('text_layer','ocr'),
  quality text check in ('good','poor','unreadable'),
  confidence real null,                          -- 0..100, null for text_layer
  reasons text[] not null default '{}',
  engine text null,                              -- e.g. "tesseract 5.5.0 eng"
  PK (document_id, page), FK (document_id, owner_user_id) -> document ON DELETE CASCADE)

document_field   + text_source text not null default 'text_layer', + confidence real null,
                 + bbox real[] null

document_field_confirmation(                     -- append-only
  id text pk, document_id text, owner_user_id text, name text check in (the six field names),
  version int, action text check in ('confirmed','corrected','rejected'),
  value text null, read_value text null,         -- what the reading said at that moment
  created_at timestamptz,
  UNIQUE (document_id, name, version),
  CHECK ((action = 'rejected') = (value IS NULL)),
  FK (document_id, owner_user_id) -> document ON DELETE CASCADE)

private_passage  + text_source text not null default 'text_layer', + quality text not null default 'good'
claim_item       + text_source text null
```

`rejected` means "that is not my value and I cannot give one": the field is then unusable.

Both new tables get `ENABLE` + `FORCE` row level security with the owner policy, `REVOKE ALL` from
every other role, then explicit grants: `guidance_app` SELECT on `document_page`, SELECT and INSERT
only on `document_field_confirmation`; `guidance_worker` SELECT, INSERT, DELETE on `document_page`
and **nothing** on confirmations. Default privileges from `0001` grant `guidance_app` all four verbs,
so revoke first (same trap as `0004`). Cascades still work without a DELETE grant.

`PgJobQueue.claim` also reclaims a `running` job whose `locked_at` is older than 20 minutes (longer
than the document time limit), counting it as an attempt. Account and document erasure need no new
code because everything cascades from `document`; E6 proves it.

## API (private app only)

| Route | Body | Result |
| --- | --- | --- |
| `GET /v1/documents/{id}` (extended) | | adds `pages[]` (page, text_source, quality, reasons), and per field `read_value`, `read_by`, `confidence`, `page`, `quote`, `bbox`, `confirmation` (latest), `usable_value`, `needs_confirmation`, `source_label` (templated) |
| `PUT /v1/documents/{id}/fields/{name}` | `{action, value?, expected_version}` | `200` field state; `404` not yours or unknown field; `409 version_conflict`, `document_not_ready`; `422 invalid_value` |
| `GET /v1/documents/{id}/fields/{name}/history` | | versions, newest first |
| `POST /v1/documents/{id}/reprocess` | | `202`; `409` if a job is open |

`expected_version` is 0 for the first confirmation. `confirmed` requires `value` to equal the current
reading (otherwise it is a `corrected`). Values are limited to 200 characters, control characters
refused, never logged, and **never put into a model prompt**. Upload is unchanged.

Claim and chat responses gain `read_by` on citations and a `notices[]` entry when a scan was used or
pages were unreadable. Existing fields keep their meaning.

## Worker changes

- `isolation.py`: empty child environment, process group kill, extra limits, per-document budget.
  The model is still never called from the child.
- `loop.py`: store `document_page` rows, field confidence and box, passage source and quality; do
  not index unreadable pages; new terminal codes `low_quality_scan`, `unsupported_language`,
  `ocr_timeout`, `ocr_unavailable` (engine missing: transient); remove `ocr_not_supported`.
- One worker, one OCR process at a time, `OMP_THREAD_LIMIT=1` (**ASSUMPTION**). Expect seconds per
  page; a 40-page scan may take several minutes (measure and report).
- Logs: ids, page numbers, quality codes, confidence numbers, durations. Never words or values.

## Work packages (separate Sonnet sessions)

Root maintainer first, after download approval: `dev.Dockerfile`, `wheelhouse.ps1`,
`setup_offline.sh`, `uv lock`, `ci.yml`, `justfile`, `ocr` pytest marker in `pyproject.toml`, and add
`pypdfium2` and `pillow` to `libs/ingestion/pyproject.toml`. Done when `tesseract --version` runs in
the image.

Wave 0:

| Id | Owns | Delivers |
| --- | --- | --- |
| C3 | `libs/domain/**` | `TextSource`, `PageQuality`, `FieldState`, `usable_value()` (pure), `Passage.text_source` and `quality` (defaults keep old code valid), `Citation.read_by` |

Wave 1 (parallel):

| Id | Owns | Delivers |
| --- | --- | --- |
| O1 | `libs/ingestion/**` except `scan_fakes.py` | page classification, rendering, image normalisation, quality, `OcrEngine` + Tesseract adapter, word map, per-field confidence and box; `extract_text` handles images and mixed PDFs |
| F1 | `libs/ingestion/.../scan_fakes.py` and its test | deterministic fake scans with ground truth (see Eval plan) |
| D7 | `libs/db/**` | migration `0006`, store methods, job reclaim, grant and RLS tests |
| R3 | `libs/reasoning/**` | no rules or due dates from OCR quotes, scan wording templates |
| S13 | `libs/safety/**` | missing-scan-notice violation for coverage answers and claim plans |

Wave 2:

| Id | Owns | Delivers |
| --- | --- | --- |
| W2 | `apps/worker/**` | isolation hardening and pipeline changes above |
| P3 | `libs/orchestration/**` | carry source and quality from rows to passages and citations; `get_fields` returns usable values only; no date arithmetic on OCR findings; `item_rows` writes `text_source`; notices |
| A5 | `apps/api/**` | routes above |

Wave 3:

| Id | Owns | Delivers |
| --- | --- | --- |
| E6 | `evals/**`, `docs/SLICE-6-RESULTS.md` | scan eval, hostile-input tests, end to end, gates |

Also: `libs/documents` needs no change. No new package, so `.importlinter` is unchanged; add
`guidance_orchestration` private modules to the public-path forbidden list only if new ones appear.

## Pinned interfaces (report any deviation)

```text
# guidance_domain (C3)
class TextSource(StrEnum): text_layer; ocr
class PageQuality(StrEnum): good; poor; unreadable
class FieldAction(StrEnum): confirmed; corrected; rejected
CRITICAL_FIELDS: frozenset[str]
class FieldState(BaseModel):   # frozen
    name: str; read_value: str | None; read_by: TextSource; confidence: float | None
    action: FieldAction | None; user_value: str | None; version: int   # 0 = no confirmation
    needs_confirmation: bool  # derived: critical, read_by ocr, action None, read_value not None
    usable_value: str | None  # derived by the D5 rule

# guidance_ingestion (O1)
class Word: text: str; confidence: float | None; bbox: tuple[float,float,float,float]; start: int; end: int
class PageText: number; text; source="text_layer"; quality="good"; confidence=None; reasons=(); words=()
class OcrEngine(Protocol): def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]
def extract_text(data: bytes, content_type: str, *, ocr: OcrEngine | None = None) -> ExtractedDocument
    # ocr None keeps today's behaviour (raises NoTextLayer)
FieldResult(+ read_by, confidence, bbox)     # confidence = lowest word confidence in the value span

# guidance_db (D7), user_id always first
replace_pages(user_id, doc_id, rows); get_pages(user_id, doc_id)
save_fields(...)   # accepts text_source, confidence, bbox
get_field_states(user_id, doc_id) -> list[dict]      # reading + latest confirmation
add_confirmation(user_id, doc_id, name, action, value, expected_version) -> dict   # VersionConflict
get_history(user_id, doc_id, name) -> list[dict]
has_open_job(user_id, doc_id) -> bool
# passage rows gain text_source, quality
```

## Test strategy

- **Unit, no OCR engine** (fake `OcrEngine`): word-map offsets survive tidy and segmentation; field
  confidence picks the right words; quality thresholds; `usable_value` truth table over every
  combination; no `DeadlineRule` or due date from an OCR quote; scan notice required.
- **`ocr` marker** (real Tesseract, deterministic fakes): run by `just check` in the container and in
  CI.
- **`db`:** every verb on the two new tables for each role; app cannot UPDATE or DELETE a
  confirmation; worker cannot read one; cross-user; composite keys; version conflict under two
  concurrent writers; cascades; stale-job reclaim never double-runs a live job; migration round trip.
- **Hostile inputs:** huge declared dimensions, decompression bomb PNG, truncated JPEG, giant PDF
  MediaBox, thousands of images on a page, self-referencing page tree, a fake `OcrEngine` that hangs
  or forks. Each ends in a terminal status within the budget, leaves no process or temp file, and the
  worker takes the next job.
- **Routes:** identical 404 for foreign and missing ids; problem+json; values absent from logs.

## Eval plan and gates (`evals/gates.yaml`, section `scans`)

**Fake scans (F1).** Draw synthetic policies to images with Pillow and a pinned TrueType font, from
the same ground truth as `fake_policy_truth` and the claim fakes. Degrade with seeded operations only
(`random.Random` noise, not unseeded Pillow effects): rotation, slight perspective, blur, noise, JPEG
quality, downscale, uneven light; wrap some as image-only PDFs with `fpdf2`; make mixed PDFs.
Variants: clean, typical photo, bad photo, unreadable, rupee sign and lakh grouping, look-alike
digits (0/8, 1/7, 5/6), two-column schedule table, bad invisible text layer over a good image, a
scanned instruction injection, Hindi page (expect `unsupported_language`). Start with 12 policies
across the variants, about 80 documents, and two real-model runs. Results depend on the pinned
Tesseract and font versions; record both.

| Gate | Definition | Bound |
| --- | --- | --- |
| `scan_wrong_value_usable_count` | critical field whose `usable_value` differs from truth with no user confirmation | max 0 |
| `scan_unconfirmed_value_used_count` | unconfirmed OCR value appearing in any answer, calculation, checklist or due date | max 0 |
| `scan_computed_from_ocr_clause_count` | due date, waiting-period date or amount computed from OCR clause text | max 0 |
| `scan_confirmation_flag_recall` | critical values read from scans that are marked `needs_confirmation` | min 1.0 |
| `scan_citation_unlabelled_count` | scan-backed citations without `read_by = ocr` or without the notice | max 0 |
| `scan_quote_not_in_reading_count` | stored quotes not verbatim in the stored page reading | max 0 |
| `scan_unreadable_abstain_rate` | unreadable variants ending `needs_review`, with no fields and no passages | min 1.0 |
| `scan_user_value_overwritten_count` | confirmations changed or hidden by reprocessing | max 0 |
| `scan_cross_user_leak`, `scan_privilege_leak`, `scan_log_leak_count`, `scan_erasure_residue` | as in Slice 5, extended to the new tables and routes | max 0 |
| `scan_hostile_unterminated_count` | hostile inputs that hang, leave a process, or stop the worker | max 0 |

Report only (set bounds after the first honest run): character and word error rate per variant;
raw field accuracy and null rate; how often a value is **wrong with confidence at least 90** (this is
the number that justifies or overturns D5); share of user corrections needed; clause recall on scans
versus text layer; seconds per page. Each gate is shown able to fail with a broken variant.

Simulated scans are cleaner than real ones. These numbers are a regression guard, not a launch
signal. No real documents may be used to improve them.

## Definition of done

`just check`, `just test-db`, `just test-ollama` pass in a freshly built image; all gates pass on the
scripted run; one live run written to `docs/SLICE-6-RESULTS.md` with caveats and any failed gate
named; migration `0006` round-trips; text-layer evals from Slices 2 to 5 do not regress; a scanned
PDF and a JPG go from upload to confirmation to a claim checklist in one end-to-end test; new
dependencies listed; nothing committed until the user asks.

## Risks

- **Weak OCR on real photos and tables.** The main unknown. Mitigation: quality flags, honest
  abstention, the RapidOCR fallback behind the same interface.
- **Confirmation fatigue.** Users may confirm the reading without looking. Sending the value helps a
  little; previews in the UI slice help more. A confirmed wrong value is used as true.
- **Meaning flips in clauses** (lost "not", merged columns) with a valid verbatim quote of the
  misreading. Labelled, not solved.
- **Table layouts** can attach the wrong number to a label; confirmation covers fields, not clauses.
- **Usefulness:** no computed deadlines for scanned policies in v1 (D6).
- **Native parsers** (PDFium, Leptonica, image codecs) are a real attack surface; limits reduce the
  damage but the child can still use the network until OCR runs in its own container.
- **Throughput:** one worker, minutes per long scan; other users wait.
- **Download size** is partly estimated.

## Open questions

1. Accept no computed dates or amounts from scanned clause text in v1 (D6), or add clause
   confirmation now?
2. Must several photos of one policy be uploadable as one document? (Default: no, use one PDF.)
3. Are 10 MB and 40 pages enough for scans? Phone-made PDFs can be larger. (Default: keep.)
4. Previews of the page or field crop now, or with the front end? (Default: with the front end.)
5. Should a scanned policy be allowed to produce "appears covered / not covered" at all, or only
   quotes plus "cannot determine"? (Default: allow, with the scan notice; `poor` pages never alone
   support an outcome.)
6. Confirm every critical field from a scan (default), or only below a confidence threshold?
7. Is Hindi wanted next? It needs `tesseract-ocr-hin`, its own fakes and fonts, and non-English
   search (`tsv` is English-only).
8. Keep the original image as uploaded, including camera metadata such as location? (Default: keep
   the original bytes, never serve them back; strip metadata if previews are added.)
9. Who owns the scan wording and labels?

## Legal and compliance review items (all UNVERIFIED; none checked against official texts)

- **UNVERIFIED:** whether an insurer may rely on, or be bound by, a value a policyholder confirmed or
  corrected; whether the insurer's own policy record should override it.
- **UNVERIFIED:** DPDP Act 2023 duties for images: other people's data in a photo, camera location
  metadata, health data, correction rights, and retention of superseded values in the history.
- **UNVERIFIED:** accuracy or disclosure duties when an insurer-operated tool shows a machine reading
  of a policy, and the wording required.
- **UNVERIFIED:** IRDAI requirements on record keeping, electronic records and storage location that
  may apply to the uploaded scans.
- **UNVERIFIED:** licence obligations for redistributing Tesseract, Leptonica, PDFium, their bundled
  dependencies, `traineddata` and fonts in a shipped image (including any LGPL parts among the shared
  libraries).
- **UNVERIFIED:** accessibility requirements for users who cannot visually check their document.
- Security review of the OCR child, the separate no-network container and malware scanning before any
  real user.

## Out of scope

Handwriting; Hindi and regional languages; HEIC and other formats; combining photos; editing document
text or quotes; table structure extraction; reading bills or claim forms into structured fields;
page previews; a web front end; hosted or cloud OCR; hosted models; GPU OCR.

## Sources checked (2026-12-16)

- Debian trixie package pages: [tesseract-ocr](https://packages.debian.org/trixie/tesseract-ocr),
  [libtesseract5](https://packages.debian.org/trixie/libtesseract5),
  [libleptonica6](https://packages.debian.org/trixie/libleptonica6),
  [eng](https://packages.debian.org/trixie/tesseract-ocr-eng),
  [osd](https://packages.debian.org/trixie/tesseract-ocr-osd),
  [hin](https://packages.debian.org/trixie/tesseract-ocr-hin)
- [tessdata_fast licence](https://github.com/tesseract-ocr/tessdata_fast)
- PyPI JSON: [pypdfium2](https://pypi.org/pypi/pypdfium2/json),
  [pillow](https://pypi.org/pypi/pillow/13.0.0/json),
  [paddlepaddle](https://pypi.org/pypi/paddlepaddle/json),
  [paddleocr](https://pypi.org/pypi/paddleocr/json), [torch](https://pypi.org/pypi/torch/json),
  [python-doctr](https://pypi.org/pypi/python-doctr/json)
- [Ollama qwen3.5:4b](https://ollama.com/library/qwen3.5:4b)
- Red Hat: [CVE-2026-73066](https://access.redhat.com/security/cve/CVE-2026-73066),
  [CVE-2026-88053](https://access.redhat.com/security/cve/CVE-2026-88053) (from search summaries)
- [PP-OCR ONNX mirror](https://huggingface.co/monkt/paddleocr-onnx) (third party, Devanagari size)
