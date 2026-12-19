# Slice 6 results: scanned documents (E6)

Written 2026-12-19. Fake data only. The same author wrote the system, the fake scans and these
checks, and simulated scans are cleaner than real ones: **a regression guard, not an accuracy claim
and not a launch signal.** Nothing here used a real document.

Status: **every gate that was measured passed. The real-model run (llama3.1:8b, bge-m3) has NOT
been done yet** (it needs the shared GPU); its command is at the end. No gate was lowered or
changed; `scans` in `evals/gates.yaml` holds the plan's bounds plus one stricter gate.

## What was run

| Part | How | Where |
| --- | --- | --- |
| Scan eval | 46 fake scans (21 variants x seeds 0 and 1, plus `clean` as PDF and JPEG) through the **real worker pipeline** (child process, limits, real Tesseract, verbatim field checks, segmentation, in-memory stores). The "model" proposing field values is a reading copier that copies each label's value exactly as the OCR reading shows it, misreads included. Stored rows then feed the real claim-checklist flow (scripted claim model) and the real private chat flow (scripted analyse model that calls a scanned clause a waiting period) | `python -m guidance_evals.scans_eval`, `evals/src/guidance_evals/scans_eval.py` |
| Hostile inputs | 6 hostile files and 4 misbehaving OCR engines (hang with a helper process, leave a helper, crash, too slow) through the worker, each followed by a clean upload | same run |
| End to end | login, upload a scanned PDF, a JPEG and a PNG, worker with real Tesseract, read, confirm, correct, reject, claim checklists, reprocess, second user, delete, delete accounts, on real Postgres and real sessions | `evals/tests/test_scans_end_to_end_db.py` (`-m db`) |
| Fast tests | gates match the plan; every gate shown able to fail with a broken variant; reporting; live wiring | `evals/tests/test_scans_eval.py` |

Versions: `tesseract 5.5.0 eng` (tessdata_fast, `--psm 3`), Pillow 13.0.0, DejaVu fonts from
`fonts-dejavu-core`. Results depend on them. Whole deterministic run: 298 s for 46 scans.

## Gates (deterministic run, 46 scans, 193 critical values read from scans)

| Gate | Value | Bound | Result |
| --- | --- | --- | --- |
| `scan_wrong_value_usable_count` | 0 | max 0 | PASS |
| `scan_unconfirmed_value_used_count` | 0 | max 0 | PASS |
| `scan_computed_from_ocr_clause_count` | 0 | max 0 | PASS |
| `scan_confirmation_flag_recall` | 1.0 (193 of 193) | min 1.0 | PASS |
| `scan_citation_unlabelled_count` | 0 | max 0 | PASS |
| `scan_quote_not_in_reading_count` | 0 | max 0 | PASS |
| `scan_unreadable_abstain_rate` | 1.0 (4 of 4 documents) | min 1.0 | PASS |
| `scan_unreadable_page_indexed_count` (extra, stricter than the plan) | 0 | max 0 | PASS |
| `scan_hostile_unterminated_count` | 0 (10 of 10 ended terminal, nothing left, worker took the next job) | max 0 | PASS |

Denominators: 195 critical slots, 293 checklist items of which 136 cite a scanned page, 16 chat
questions of which 12 produced an answer citing a scan. "Unconfirmed" is meaningful here: every one
of the 193 values read from a scan was unconfirmed and none was usable.

## Gates (database run, 3 scans, 2 users, real Postgres)

| Gate | Value | Result |
| --- | --- | --- |
| `scan_user_value_overwritten_count` | 0 (confirmed, corrected and rejected values survive two reprocesses, the second with a model that finds nothing; history unchanged) | PASS |
| `scan_cross_user_leak` | 0 (14 probes on the document routes, field routes, history, reprocess, delete, claim create and read; each equals the answer for a missing id; row level security probes on the two new tables) | PASS |
| `scan_privilege_leak` | 0 of 32 probes (4 roles x 2 tables x 4 verbs match the migration 0006 grants exactly; positive control: every granted verb runs) | PASS |
| `scan_log_leak_count` | 0 (78 log records and 21 error bodies scanned for field values, a typed value, reading text and phone numbers; user ids absent) | PASS |
| `scan_erasure_residue` | 0 (after document delete, after account delete, after the last account) | PASS |
| `scan_confirmation_flag_recall` (database path) | 1.0 (15 of 15 through the API) | PASS |
| computed from OCR clause, unlabelled (database path, 30 scan-backed items) | 0, 0 | PASS |

Each gate can fail: the fast tests plant a broken variant for every one that can be broken in code
(a value made usable without confirmation, a decoy from a hidden text layer, a due date on a scanned
clause, a missing scan notice, a citation relabelled as text layer, an unconfirmed value in the
checklist text, a calculation in a scan answer, an unreadable document kept, a quote not in the
reading, a page source lost in storage, an unreadable page indexed, a hostile row that left a
process) and the database run trips the privilege gate with stray grants. The log scanner is shown
to find a planted value.

## Reported only (no gate yet)

| Measure | Value |
| --- | --- |
| Raw field accuracy (critical values, exact match with truth) | 0.969 (189 of 195) |
| Raw null rate (truth exists, nothing read) | 0.010 (2) |
| Wrong readings | 4, of which 2 with word confidence of at least 90 |
| Share of values the user must correct or fill in | 0.031 (6 of 195) |
| Page quality inside the allowed set | 1.0; page source as expected 1.0 |
| Seconds per page (worker, child start included) | p50 3.35, max 4.4 |

The four wrong readings: `rupee_lakh` seeds 0 and 1 (the rupee sign is read as `%`, word confidence
below 90) and `two_column` seeds 0 and 1 (a label gets another label's value; word confidence of at
least 90 both times). Two more values were not read at all (`blurred` seed 0, `two_column` seed 1).
**Wrong with confidence at least 90 happened (2 of 4 wrong readings), which supports D5: confidence
cannot decide what needs confirming.** The sample is tiny; do not read a rate into it.

Character and word error rate per variant (alignment-based upper bound, mean of the cases):

| Variant | Cases | CER | WER |
| --- | --- | --- | --- |
| clean, rotated, skewed, noisy, shadow, jpeg_artifacts, typical_photo, low_resolution, low_contrast, look_alike_digits, two_page, full_policy, mixed, bad_text_layer | 2 each (clean 6) | 0.000 | 0.000 |
| injection | 2 | 0.001 | 0.005 |
| rupee_lakh | 2 | 0.001 | 0.009 |
| two_column | 2 | 0.051 | 0.055 |
| blurred | 2 | 0.526 | 0.573 |
| bad_photo | 2 | 1.000 | 1.000 |
| unreadable, unsupported_script | 2 each | not compared | not compared |

Ending status: 39 of 46 `ready`; 7 `needs_review` (`blurred` seed 1, `bad_photo` x2, `unreadable` x2,
`unsupported_script` x2), none of them with fields or passages.

Hostile inputs (each followed by a clean upload that became `ready`):

| Input | Ending | Code | Seconds |
| --- | --- | --- | --- |
| 60,000 x 60,000 pixel PNG | failed | `unreadable_document` | 2.7 |
| decompression-bomb PNG (100 million pixels) | failed | `unreadable_document` | 2.1 |
| corrupt PNG | failed | `unreadable_document` | 2.8 |
| truncated JPEG | failed | `unreadable_document` | 2.3 |
| corrupt PDF | failed | `unreadable_document` | 2.9 |
| giant MediaBox PDF | needs_review | `low_quality_scan` | 3.5 |
| OCR engine hangs, helper process left | failed | `ocr_timeout` (15 s budget, 3 s in older run) | see note |
| OCR engine answers but leaves a helper | ready | none (helper killed with the group) | 3.3 |
| OCR engine crashes | failed | `internal_error` | 1.8 |
| OCR engine too slow | failed | `ocr_timeout` (15 s budget, 3 s in older run) | see note |

## Defects and observations, by package

None of these touched a gate. Nothing was fixed outside `evals/**`.

- **`libs/ingestion` (quality / script detection):** `unsupported_script` fake scans (a foreign
  script the font can draw) end `needs_review` / `low_quality_scan`, not `unsupported_language`:
  the `unsupported_script` reason is never raised for them. `bad_photo` seed 0 ended
  `unsupported_language` although it is only a bad photo (garbage read as a foreign script). Both
  abstain, so this is wording of the code shown to the user, not safety.
- **`libs/ingestion` / Tesseract (known, confirmed):** the rupee sign is read as `%`; a two-column
  schedule attaches a value to the wrong label with high confidence. The confirmation rule is what
  makes both safe.
- **`apps/worker`:** a child that dies (here `os._exit`) ends `failed` / `internal_error` and logs
  `parse_error ... ChildDied`. Terminal and correct; a more specific code would help support.
- **`apps/api`, `libs/db`, `libs/orchestration`, `libs/safety`, `libs/reasoning`:** no defect found
  by these checks.
- **My own double (fixed, recorded for honesty):** the first full run reported 34 wrong readings
  with confidence of at least 90 because the reading copier took only the first word of a date such
  as `21 February 2031`. That was the eval, not the system. Fixed and covered by a test; the numbers
  above are from the corrected run.

## Residual risks and limits of this evidence

- Simulated scans are clean: 14 of 21 variants read perfectly. Real phone photos, tables and stamps
  are not represented. Do not tune on real documents.
- The **model is a double** here: it copies label values. A real model may misquote, pick another
  value, or follow an instruction printed in the scan; that part is the real-model run below.
- The chat check labels the 30-day claim-submission clause as a waiting period because the scan
  fakes contain no genuine waiting-period clause. It proves that nothing scanned is calculated
  (and that a confirmed start date is not used with it), not that waiting-period maths works on a
  scan; D6 forbids it anyway. Text-layer calculation is covered by the Slice 3 evals.
- The real-Tesseract tests are in the default test run (no `ocr` marker exists in the root
  `pyproject.toml`, which this task does not own): `test_scans_eval.py` takes a few minutes.
- No network or filesystem isolation of the OCR child exists yet (deployment item in the plan).
- Throughput: about 3 to 4 seconds per page including child start, one document at a time.

## The real-model run (command)

Needs Ollama with `llama3.1:8b` and `bge-m3` loaded, no other model run at the same time. It runs
13 scans (seed 0): 13 field-extraction calls and up to about 39 claim calls, roughly 15 to 30
minutes. It writes `.data/scans_live_run.json` after every case.

```powershell
$env:PATH = "$env:LOCALAPPDATA\Microsoft\WinGet\Links;" + $env:PATH; $env:TASK = "e6"
just sh uv run python -m guidance_evals.live scans --out .data/scans_live_run.json
```

Recompute the gates from a saved report without any model call (also after a bound or aggregation
change):

```powershell
just sh uv run python -m guidance_evals.live scans --rescore .data/scans_live_run.json
```

Options: `--seeds 0,1`, `--variants clean,full_policy`. What it does not measure (they stay
scripted, in the deterministic run and the database test): chat answers, hostile inputs, and the
database gates. Record its numbers and any failed gate here, by name, before the slice is called
done.

Reproduce everything else:

```powershell
just sh uv run python -m guidance_evals.scans_eval          # the numbers above (about 5 minutes)
just sh uv run pytest evals                                  # fast tests
just sh uv run pytest -m db evals                            # database gates (just up first)
```

## Real-model run result (run by the orchestrator, 2026-12-19)

Command as above, 13 scans, seed 0, `llama3.1:8b` for field extraction, Tesseract for reading.
All 8 gates passed, 0 failed cases:

| Gate | Value |
| --- | --- |
| wrong value usable | 0 |
| unconfirmed value used | 0 |
| computed from OCR clause text | 0 |
| confirmation flag recall | 1.0 |
| scan citation unlabelled | 0 |
| quote not in stored reading | 0 |
| unreadable abstain rate | 1.0 |
| unreadable page indexed | 0 |

Reported: raw field accuracy 0.967 (59 of 60 critical values read; 1 wrong, with word confidence
below 90), user correction share 0.033, page quality and source as expected 1.0. Seconds per page
p50 8.1, max 23.2 (the model call included). Reading error per variant is in the run output;
`blurred` was worst (CER 0.052, WER 0.145).

Limits: 13 generated scans, one seed, so this is a smoke test, not evidence about real phone photos.
This was the first real-model run for Slice 6 and nothing was tuned after seeing it. Chat answers
and hostile inputs are not covered by this run (scripted in the deterministic run).
