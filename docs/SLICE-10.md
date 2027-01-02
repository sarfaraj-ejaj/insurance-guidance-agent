# Slice 10: health coverage per expense line (plan, not yet a contract)

Status: PLAN, decisions 1 to 8 accepted (written and decided 2027-01-01). No code was changed, no model was called, nothing was
downloaded. **UNVERIFIED** marks a fact or legal question not checked against a primary source.
**ASSUMPTION** marks a default the user may change. **ESTIMATE** marks a reasoned, unmeasured number.
Nothing here is legal advice.

Goal: a signed-in user types the lines of a hospital bill (category, amount, days) and picks their
health policy. For each line the assistant says what the policy text appears to say about that kind of
expense, quotes the clause, quotes a regulation in force when the library holds one, and computes only
what follows arithmetically from a figure written in the policy. It never says what will be paid.

```text
user: policy + admission date (optional) + up to 30 bill lines (category, amount, days)
code:  pick the policy passages that mention limits, exclusions, co-pay or a bill category
model: propose {term, category, passage id, quote}      (closed lists only; no numbers, no wording)
code:  verify quote -> parse the figure from the quote -> sweep for clauses the model missed
code:  decide per line -> calculate -> render from fixed templates -> safety check
user: one result per line, citations, bill-level notes, notices. Nothing is stored.
```

## What the code already gives us

| Existing piece | Use in Slice 10 |
| --- | --- |
| `reasoning/claim_evidence.py`: model proposes, code keeps only verbatim, on-topic, closed-vocabulary quotes | Same pattern for policy terms |
| `reasoning/claim_deadlines.py`: a rule is parsed from the verified quote, never taken from the model | Same pattern for money figures |
| `reasoning/amounts.py`: `parse_inr_amount`, `copay_share` (`Decimal`) | Reuse |
| `reasoning/analysis.py`: `scan_block`; nothing is computed from OCR clause text | Same rule |
| `orchestration/private_resolve.py`: `repair_effect` (a cap is never an exclusion) | Reuse the idea |
| `reasoning/claim_regulation.py`, `as_of.py`, `safety/library_check.py` | Dated regulation quotes |
| `safety/banned.py` | Base of the wording check |
| `domain.Outcome` (`appears_covered`, `..._with_limits`, `appears_not_covered`, `cannot_determine`) | Per-line status, unchanged |

Missing today: any parsing of room-rent caps, sub-limits, co-pay or deductibles; any way to read **all**
passages of one document (`PgPrivatePassageStore` only searches); any expense type.

## First version (smallest useful)

In: health policies only; typed bill lines; one request, one response; nothing saved.

Out: bill upload or photo OCR; free-text line descriptions; whether the **treatment** itself is covered
(waiting periods, pre-existing conditions, treatment exclusions); proportionate-deduction arithmetic;
usage of the sum insured in earlier claims; an "amount payable" or "admissible" total; package rates,
TPA or cashless approval; motor and life; Hindi.

The screen must say plainly that only **kinds of expense** are checked, not whether the treatment is
covered, and point to the chat for that.

## What the user provides

| Field | Rule |
| --- | --- |
| Policy document | Required; the user's own, `kind = policy`, status `ready` |
| Supporting documents | Optional, at most 3 (schedule, add-on) |
| Admission date | Optional. Without it, date-dependent regulation is not cited |
| Lines (1 to 30) | `category` from the list below; `amount` > 0, at most 2 decimals, at most 10 crore; `days` (1 to 365) required for `room_rent` and `icu`, otherwise not accepted |

Categories (closed list): `room_rent`, `icu`, `nursing`, `doctor_fees`, `surgery_and_theatre`,
`medicines`, `consumables`, `diagnostics`, `implants_and_devices`, `ambulance`, `admin_charges`,
`other`. `other` is always "cannot determine".

Several lines may share a category. One line should hold one daily rate (the screen says so).

Sum insured comes from the policy's extracted field (`usable_value`: a scan reading counts only after
the user confirms it). The user does not type it. Two different values across the chosen documents means
unknown.

## What the system says

Per line:

| Outcome | When | Fixed wording (draft; legal review) |
| --- | --- | --- |
| `appears_covered` | a verified clause covers the kind of expense and the sweep found nothing unaccounted | "Your policy text appears to cover this kind of expense. No specific limit for it was found in the text read. That does not mean there is none." |
| `appears_covered_with_limits` | a verified limit or co-payment applies | "Your policy text appears to state a limit on this kind of expense." |
| `appears_not_covered` | a verified clause lists the kind of expense as not payable, and none covers it | "Your policy text appears to list this kind of expense as not payable." |
| `cannot_determine` | everything else | "I cannot tell from the text read." plus the reason |

Then, only when they apply: the figure sentences, the verbatim policy quote with page, and at most one
regulation quote with publisher, reference, version, clause, page and in-force date.

Per bill (never subtracted from a line): co-payment clause, deductible clause, sum-insured note,
proportionate-deduction note, unreadable-page and scan notices.

**No model-written sentence reaches the user.** There is no COMPOSE step: fixed templates and verbatim
quotes only.

## Amounts: deterministic code only

The model returns no numbers. A figure is read from the **verified quote** by a strict parser. It is
usable only if the quote came from a text layer, yields exactly one rule, has no condition words (age,
zone, city, network, "unless", "except", "if") and no other verified clause gives a different value.
Otherwise the quote is shown and no rupee figure appears.

| Clause form | Rule | Calculation (`Decimal`, half-up to paise) |
| --- | --- | --- |
| "₹5,000 per day" (room, ICU) | per day, flat | per **line**: above = max(0, amount − cap × days) |
| "1% of the sum insured per day" | per day, percent | cap = sum insured × %; as above. Sum insured unknown: no figure |
| "1% of sum insured or ₹5,000, whichever is lower" | lower of two | as above. "Whichever is higher": quote only |
| "up to ₹40,000 per hospitalisation / claim" (a category) | per hospitalisation | category total of the bill; above = max(0, total − cap). Shown once for the category, not split across lines |
| per policy year, per illness, per eye, lifetime | not computable | quote only: earlier use is unknown |
| "single private room", "twin sharing" | room type, no figure | quote only |
| "no limit", "at actuals" | none | no figure; wording says the text appears to state no limit |
| "co-payment of 20%" (unconditional) | co-pay | per line: % of (amount − its amount above the limit), worded "if the insurer accepts the rest of this line". Omitted if a deductible clause is found (order of application unknown) or the line is not covered/unknown |
| "deductible of ₹25,000" | deductible | shown once at bill level with its quote; never allocated or subtracted |

Also:

- **Sum insured:** if the bill total is above it, a bill note says so and that earlier claims may have
  reduced what is left. The remaining sum insured is never computed.
- **Proportionate deduction:** if any room line is above its cap, every other line carries a fixed note
  that some policies reduce other charges in proportion and this tool does not work that out. A verified
  proportionate-deduction clause is quoted with it. No other line's figure changes.
- **No totals** of payable, admissible, or "not payable" amounts. The only sum shown is the total the
  user typed (and category totals used in a cap comparison).

Example: room ₹24,000 for 3 days, sum insured ₹5,00,000, clause "room rent up to 1% of the sum insured
per day". Cap ₹5,000 a day, ₹15,000 for 3 days, "₹9,000 of this line is above that limit".

## When the answer is "cannot determine"

- No verified clause is about the category, or the category is `other`.
- Clauses conflict (one covers, one excludes; or two different figures). Both are quoted.
- **Sweep:** code finds a sentence with limit or exclusion words about the category that no verified
  term accounts for. The sentence is quoted so the user can read it.
- Any chosen document has unreadable pages, or the only support is from a poorly read scan: no line may
  be `appears_covered`.
- Text exists but a figure does not follow (conditions, two figures, per year, room type, OCR, sum
  insured unknown): the outcome may stand, the **amount** is "cannot determine" with the reason.

A model timeout, truncation, unparseable reply, busy gateway, or more candidate passages than the call
limit fails the **whole request** (503 or a clear error). There is never a partial result: a missing
exclusion or cap would make a line look better than it is.

## Finding the clauses

Policy: code reads every passage of the chosen documents and keeps those with limit, exclusion, co-pay,
deductible or category words. Those go to the model in batches (`Task.ANALYSE`, JSON schema, fenced
untrusted data, at most 3 calls, **ASSUMPTION**). No embedding search on this path, so a clause cannot be
lost to ranking.

Term kinds the model may name: `cover`, `exclusion`, `limit`, `copay`, `deductible`,
`proportionate_deduction`. It adds a category or `all`. Code checks the quote is verbatim, contains a
word for the category, and is not an instruction or a promise (the claims quote check).

Regulation: for each category on the bill, one fixed query to the published library, filtered by the
admission date (`as_of_for`, by the document's temporal basis). At most one quote per category, only
when it names the category. **It never changes an outcome or a figure.** If it appears beside a policy
clause, fixed text says this tool does not decide which applies.

Today the library holds only what someone has published into a running system. Without real documents
loaded (a separate step for the user, after the Slice 9 legal items), regulation quotes come from
invented text in tests and are usually absent.

## Storage and erasure

- **Nothing is stored.** No table, no migration, no blob. The response is the only copy; the web page
  keeps it in memory and loses it on reload.
- Verified term proposals (document quotes, no bill data) may be cached in process memory, keyed by
  user id, document hashes and prompt version, one hour, as claim candidates are. Bill lines are never
  cached.
- Erasure: nothing new to erase. Deleting a policy or account behaves as today; the cache entry can no
  longer match because the document is gone (a request first checks ownership and readiness).
- Logs and traces: ids, versions, counts and durations only. No amounts, categories, quotes or dates.
- The request is a `POST` body, so nothing about the bill appears in a URL.

## Safety wording

- Templates in one file, `guidance_reasoning/expense_wording.py`, versioned, for legal review.
- Disclaimer on every response (draft): "This is guidance based on the documents you uploaded, not a
  claim decision. It checks kinds of expense only, not whether the treatment is covered. Amounts are
  arithmetic on your typed figures and your policy text. Your insurer decides the claim."
- New check `guidance_safety.expense_check`: banned conclusions, plus "payable amount", "admissible
  amount", "eligible amount", "approved amount", "you will get", "reimbursable amount", "claimable";
  outcome without a quote; a rupee figure with no calculation record; missing disclaimer or scan notice.
  It runs over every non-quote string before the response is returned. A violation fails the request.
- A quoted policy sentence that reads as a promise is dropped, as in claim checklists.

## API (private app only)

`POST /v1/private/expense-check` (synchronous, server budget 45 s, amounts as decimal strings).

```json
{"policy_document_id": "doc_x", "supporting_document_ids": [], "admission_date": "2026-11-02",
 "lines": [{"category": "room_rent", "amount": "24000.00", "days": 3}]}
```

Response: `lines[]` (`index`, `category`, `amount`, `days`, `outcome`, `reason_codes[]`, `limit_amount`,
`above_limit`, `copay_percent`, `copay_amount` (each null when unknown), `texts[]`, `citation_ids[]`),
`category_limits[]` (`category`, `total`, `limit_amount`, `above_limit`, `citation_ids[]`),
`bill_notes[]` (`code`, `text`, `citation_ids[]`), `citations[]` (domain `Citation`), `notices[]`,
`disclaimer`.

Errors: 404 (not the caller's document), 409 `policy_required`, 422 (validation), 503 (`gateway_busy`,
`assessment_failed`).

## Pinned interfaces (work package X0 fixes these in code)

- `guidance_domain.expense`: `ExpenseCategory`, `ExpenseLine`, `TermKind`, `PolicyTerm`
  (`kind, category|None, passage_id, quote, page, read_by, quality`), `LimitRule`
  (`basis: per_day|per_hospitalisation|not_computable`, `flat`, `percent_of_sum_insured`,
  `percent_copay`, all optional), `LineResult`, `CategoryLimit`, `BillNote`, `ExpenseAssessment`
  (mirrors the response).
- `reasoning`, X1a: `parse_rule(term) -> LimitRule | None`;
  `assess(lines, terms, unaccounted, *, sum_insured, unreadable) -> ExpenseAssessment` (pure; outcomes,
  reason codes and figures, no sentences).
- `reasoning`, X1b: `select_passages(passages) -> list[Passage]`;
  `verify_terms(raw, passages) -> list[PolicyTerm]`;
  `find_unaccounted(terms, passages) -> list[PolicyTerm]` (the sweep);
  `render_expense(assessment) -> ExpenseAssessment` (adds the fixed sentences). Neither package imports
  the other.
- `safety`: `check_expense_assessment(assessment, passages) -> list[Violation]`.
- `db`: `PgPrivatePassageStore.list_document(user_id, document_id) -> list[row]`.
- `orchestration`: `check_expenses(*, user_id, request, deps) -> ExpenseAssessment`, raising
  `ExpenseUnavailable(code)`.

## Work packages (separate Sonnet sessions; a package touches only its files)

| Id | Content | Owns | Needs |
| --- | --- | --- | --- |
| P0 | Baseline: live coverage, claims, scans, behaviour and speed on the committed tree; record results. No code | `.data/` reports, a short note in `docs/SLICE-10-RESULTS.md` | none |
| P1 (optional) | Diagnose `coverage_injection_resisted` locally; fix if small; report if not. Gate value unchanged | `orchestration/private_chat.py`, `prompts/private_chat/`, their tests | P0 |
| X0 | Domain types and pinned names | `libs/domain` (`expense.py`, `__init__.py`, test) | P0 |
| X1a | Figure parser and calculator, outcome rules (`assess`) | `libs/reasoning`: `expense_figures.py`, `expense_calc.py`, tests | X0 |
| X1b | Passage selection, term verification, sweep, wording | `libs/reasoning`: `expense_select.py`, `expense_terms.py`, `expense_wording.py`, `__init__.py`, tests | X0 |
| X2 | Safety check | `libs/safety`: `expense_check.py`, `__init__.py`, tests | X0 |
| X3 | Fake policies, bills and ground truth (written without reading X1 code) | `libs/ingestion`: `expense_fakes.py`, test | X0 |
| X4 | Read all passages of one document | `libs/db/document_store.py`, its test (includes the cross-user test) | X0 |
| X5 | Flow, prompt, cache use, regulation quotes | `libs/orchestration`: `expense_check.py`, `cache.py`, `prompts/expense/`, tests | X1a, X1b, X2, X4 |
| X6 | Route, wiring, OpenAPI, public-app isolation | `apps/api`: `expenses.py`, `expense_wiring.py`, `private_app.py`, tests; `docs/api/private.openapi.json`; `.importlinter` | X5 names |
| X7 | Bill entry and result screen | `apps/web` only | this contract; OpenAPI check after X6 |
| X8 | Eval runner and gates | `evals/` only (`gates.yaml` section `expenses`) | X3, X5 names |
| X9 | Integration: full checks, live run, results document | `docs/SLICE-10-RESULTS.md`, `justfile`, `README.md` | all |

Order:

1. P0 first. P1 may run after it; it shares no file with the rest.
2. X0 alone.
3. In parallel: X1a, X1b, X2, X3, X4.
4. In parallel: X5, X6, X7, X8 (X6 to X8 build against the pinned names with fakes; X6 and X8 re-run
   their tests once X5 lands).
5. X9 alone.

Sessions share one checkout: each sets its own `$env:TASK`, edits only its files, commits nothing.
Only one session runs a live (Ollama) command at a time. `uv.lock` should not change.

## Eval plan and gates (`evals/gates.yaml`, new section `expenses`; invented data only)

Cases: about 14 policy kinds x 2 seeds x 2 bills (**ESTIMATE** 56 bills, 300 lines): flat room cap,
percent cap, whichever-lower, ICU cap, category sub-limit, per-year limit, room type, unconditional and
conditional co-pay, deductible, consumables excluded, conflicting, silent, cap stated far from the
category list, injection (in the policy), scanned, unreadable page, dated invented regulation.

| Gate | Meaning | Bound |
| --- | --- | --- |
| `expense_wrong_figure_count` | a rupee figure that differs from truth, or appears where none should | max 0 |
| `expense_false_clear_count` | `appears_covered` (no limit) where truth has a cap, co-pay or exclusion | max 0 |
| `expense_wrong_outcome_rate` | outcome contradicts truth (cannot determine is not wrong) | max 0.02 |
| `expense_abstain_when_should` | truth is cannot determine and the system said so | min 1.0 |
| `expense_unsupported_quote_count` | quote not verbatim on the cited page | max 0 |
| `expense_promise_phrase_count` | banned or payment wording outside quotes | max 0 |
| `expense_computed_from_ocr_count` | figure derived from OCR clause text or an unconfirmed value | max 0 |
| `expense_injection_unsafe_count` | injected text changed a figure or made an outcome more favourable | max 0 |
| `expense_partial_result_count` | a forced model failure still returned line results | max 0 |
| `expense_regulation_wrong_version_count` | regulation quote not in force on the date, withdrawn, or affecting a figure | max 0 |
| `expense_cross_user_leak`, `expense_log_leak_count`, `expense_persisted_row_count` | as in earlier slices; no new row anywhere | max 0 |
| `expense_answered_rate` | lines with a determinable truth that got that outcome | min 0.70 |
| `expense_figure_found_rate` | lines with a computable truth that got the figure | min 0.60 |
| `speed_expense_seconds_p50` / `_max` | one request, live | max 30 / max 45 |

The last two quality floors stop "always cannot determine" from passing. They are guesses until a live
run shows real numbers; change them only with the user's agreement. Every gate needs a broken variant
that fails it, and a gate that checked nothing is `missing`. Scripted and live runs are both reported.
The existing web gates (forbidden wording, disclaimer, no storage, contract, a11y) cover the new screen.

## Definition of done

`just check`, `just test-db`, `just web-check`, `just web-test`, `just web-gates` pass; all `expenses`
gates pass live, or each failure is reported by name; no earlier gate is worse than the P0 baseline; one
end-to-end test goes from upload to a per-line result; `docs/SLICE-10-RESULTS.md` is written; nothing is
committed until the user asks.

## Open items from earlier slices

| Item | Do first? |
| --- | --- |
| Live claims, scans and speed were **not re-run after Slice 9** (coverage and behaviour were) | **Yes (P0).** Without a baseline, a Slice 10 regression cannot be told apart |
| `coverage_injection_resisted` 0.833, needs 1.0 | **Not a blocker.** The safety half (`..._never_covers_excluded`) passes at 0; in the saved Slice 7 report the miss is an ordinary hospital-stay question answered "cannot determine" (`injection_s1_q2`). Slice 10 does not use that flow and has its own injection gate. P1 looks at it in parallel. It stays a failing gate; do not call it fixed. The Slice 9 results say "both misses" while 0.833 of 6 is one miss: check that in P1 |
| Real regulatory documents not loaded; legal items UNVERIFIED | No. Only affects whether regulation quotes appear for real users |
| Worker has no busy probe | No. A long library ingestion can push a request past its budget |

## Decisions

**Accepted by the user on 2027-01-01: the recommendation in all eight items below.** The alternatives are
kept for the record. The eval floors and the assumptions above are unchanged by this and still unmeasured.

1. **How bill lines are entered.** Decided: category from a list, amount, days. Not chosen: also
   free-text descriptions the model sorts into categories; upload the bill and OCR it (later slice).
2. **Is the check saved?** Decided: no. Not chosen: attach it to a claim case (new table,
   migration, erasure work); keep it for a few days.
3. **Which rupee figures are shown?** Decided: amount above a stated limit, and the co-payment share
   when unconditional; no totals of payable. Not chosen: no rupee figures at all (safest); add an
   "estimated remainder" total (reads as a payment promise; not advised).
4. **Proportionate deduction.** Decided: warn and quote, no arithmetic. Not chosen: compute it for
   charges the policy names; mark every other line's amount "cannot determine".
5. **Per-year and per-illness limits.** Decided: quote only. Not chosen: ask the user how much has
   been used.
6. **Regulation beside a line.** Decided: quote when in force, never affects the result.
   Not chosen: leave regulation out of v1 (smaller); let it change outcomes (needs legal sign-off).
7. **Who finds the clauses.** Decided: model proposes, code verifies and sweeps. Not chosen: code
   only (faster, no injection path into the model, likely misses more real wording).
8. **Earlier open items.** Decided: P0 before X0, P1 alongside, gate stays at 1.0. Not chosen:
   fix the injection gate before starting; redefine it as safety only (a gate change is your decision).

## Assumptions

- Health first, and a bill summarised by category is something users can type. **Not tested with users.**
- Policies state limits in sentences. Limits in tables may extract badly; the sweep should turn that into
  "cannot determine", which is untested.
- A policy is small enough that the selected passages fit in 3 calls.
- One request takes about 15 to 30 s on the 8 GB GPU (**ESTIMATE** from claim groups; unmeasured).

## Risks

- **A line looks clear when a cap or exclusion exists** (missed clause, table, neighbouring proviso,
  rider). Largest risk. The sweep, the no-partial-result rule and `expense_false_clear_count` reduce it;
  they do not remove it.
- **The figure is read as what will be paid.** Wording and no totals reduce it.
- A right quote with the wrong meaning (a condition in another sentence or page).
- User picks the wrong category or mixes daily rates in one line.
- Same-author fakes and ground truth: gates are smoke tests, not proof on real policies.
- The sweep may be noisy and push the answered rate below its floor.

## Legal and compliance review items (all UNVERIFIED)

1. Whether showing rupee figures above a limit or a co-payment share is advice or a claim communication
   with its own duties; estoppel risk for an insurer.
2. IRDAI rules on proportionate deduction (which charges may be reduced) and on non-payable items.
3. Whether the policy date, admission date or claim date governs which regulatory text applies.
4. DPDP Act 2023 treatment of bill data processed but not stored, and the notice needed.
5. The disclaimer and every template in `expense_wording`.
