# Slice 9: a real regulatory library with versions and two-person review (plan, not yet a contract)

Status: PLAN for review (written 2026-12-26). No code was written, no model was called, no document or
package was downloaded. Official web pages were read (listed at the end). **UNVERIFIED** marks a fact
or legal question not checked against a primary source. **ASSUMPTION** marks a default the user may
change. **ESTIMATE** marks a reasoned, unmeasured number. Nothing here is legal advice.

Goal: the assistant can cite a small set of real Indian insurance regulatory documents. Every cited
passage comes from a version that one person prepared and a different person approved, the citation
says which version and from when it applied, and where the library cannot tell which version applies
it says so.

```text
person downloads an official file (outside the repo)
preparer: register document + version (dates, reference, source URL, commencement quote) -> upload
worker (limited child): text layer or OCR per page -> split into clauses -> embed -> STAGED passages
preparer: check passages, choose pages, fix OCR misreads -> submit
approver (a different account): compare with the file page by page -> approve | return
database function: copies approved passages into the published table (the only write path)
chat / checklist: search published passages in force on the as-of date -> cite version, clause, page
```

## What the code does today (read before building)

- Knowledge sources are markdown files with front matter (`libs/knowledge/sources.py`), all
  `status: synthetic`, in `knowledge/synthetic/`. `chunk()` splits on `##` headings; ids are
  `<source>.<section>.<n>` **without a version**, and `upsert` overwrites by id.
- `knowledge_passage` (migration `0002`) is one shared table. It has `version` and `status` but no
  dates. **No query filters on `status`**: any row written there is served. `guidance_app` has full
  write access.
- `Retriever` fuses full-text and vector ranks and has no date filter. `tsv` is English only.
- Public chat (`orchestration/chat.py`) labels every claim `general_information` with
  `partly_supported`. `MIN_TOP_SIMILARITY = 0.545` was tuned on the synthetic corpus.
- `Citation` has `version`, `page`, `passage_id`; no reference number, dates, clause or source URL.
  `Answer` already requires a `regulation` source for `regulation_says`.
- `safety/answer_check.py` checks verbatim quotes and banned conclusions; verified quotes are removed
  before the banned-phrase check, the model's own claim text is not.
- `claim_item.basis` is constrained to `policy_says | general_information` (migration `0005`), and
  `ChecklistItem` enforces the same. The regulator route is "cannot determine" for every user (Slice 5).
- `extract_text` handles text-layer and scanned PDFs (Tesseract `eng`). `MAX_PAGES = 40` in both
  `ingestion/extract.py` and `worker/isolation.py`; `MAX_TOTAL_CHARS = 400_000`; user uploads are
  capped at 10 MB. `segment_clauses` is heading-based and written for policies.
- Login is mobile OTP for end users only. There are no roles and no staff accounts.
- **Existing issue found while reading (not run):** `build_answer` sets
  `citation.document_id = passage.source_id` for public passages, and the web `citationCard` treats a
  non-null `document_id` as the user's own document and links to it. A public citation would likely
  show a wrong label and a dead link. Work package W9 fixes it.

## Candidate sources

The IRDAI site was intermittently unavailable (504 and 502 errors). "Page read" means the listing or
document page was opened; **no PDF was opened**, so dates, reference numbers, contents and whether a
text layer exists are unverified unless stated.

| # | Document | Official page | Listed files and sizes | Checked |
| --- | --- | --- | --- | --- |
| S1 | IRDAI (Protection of Policyholders' Interests, Operations and Allied Matters of Insurers) Regulations, 2024 | [document 4590885](https://irdai.gov.in/document-detail?documentId=4590885) | one bilingual file, 1.6 MB | page read. Notified 22 Mar 2024 is **UNVERIFIED** (search summary) |
| S2 | Master Circular on Protection of Policyholders' Interests, 2024 | [document 5625747](https://irdai.gov.in/document-detail?documentId=5625747) | Hindi 1.9 MB; English **87.2 MB** | page read. Date 5 Sep 2024 and ref `IRDAI/PP&GR/CIR/MISC/117/9/2024` **UNVERIFIED** (secondary) |
| S3 | Master Circular on Health Insurance Business (29 May 2024 by file name) | [document 4942918](https://irdai.gov.in/document-detail?documentId=4942918) | English 940 KB, English annexure 1.1 MB, Hindi 1.5 MB and 1.4 MB | page read. Reference number **UNVERIFIED** (secondary sites disagree) |
| S4 | IRDAI (Insurance Products) Regulations, 2024 | [document 4590475](https://irdai.gov.in/document-detail?documentId=4590475) | one file, 1.1 MB | page read |
| S5 | Master Circular on General Insurance Business | [document 5025428](https://irdai.gov.in/document-detail?documentId=5025428) | bilingual 1.4 MB; English 12.8 MB | page read. Date 11 Jun 2024 **UNVERIFIED** (search summary) |
| S6 | Insurance Ombudsman Rules, 2017, consolidated | [CIO rules page](https://www.cioins.co.in/OmbudsmanRules2017) lists "as amended till 09.11.2023" | size not shown | page read; **terms forbid copying** (below) |
| S6b | Same rules, Department of Financial Services copy | [DFS PDF](https://www.financialservices.gov.in/sites/default/files/Act-Policies/2026-01/The-Insurance-Ombudsman-Rules-2017--Last-amended-on-18.5.2021.pdf) | size **UNVERIFIED** | URL from a search result, not opened. Stops at 18.5.2021, so it **misses the 2023 amendment** |
| S6c | Insurance Ombudsman (Amendment) Rules, 2023 (G.S.R. 828(E), 9 Nov 2023, **UNVERIFIED**) | e-Gazette | **UNVERIFIED** | [egazette.gov.in](https://egazette.gov.in/) failed a certificate check; URL not found |

Also seen, not in v1: a draft Ombudsman amendment (G.S.R. 864(E), 25 Nov 2025, reported as not
notified, **UNVERIFIED**); a motor policy-structure circular dated 03-11-2026 (document 9987995, on the
[circulars page](https://irdai.gov.in/circulars)); 2026 amendments to other regulations on the
[consolidated regulations page](https://irdai.gov.in/consolidated-gazette-notified-regulations); the
Insurance Act changes of 2025 (**UNVERIFIED**, secondary sources only).

**The regulator's site is not a list of what is in force.**
[Updated Regulations](https://irdai.gov.in/updated-regulations) still shows the Health Insurance
Regulations, 2016 as "Non-Archived" although 2024 regulations exist (whether they repealed it is
**UNVERIFIED**). In-force status must be decided by a person and recorded, never scraped from a flag.

I found no amendment to S1 to S5 after 2024, but I did not search exhaustively: **UNVERIFIED**.

### Reuse and copyright terms

| Publisher | What the page says | Consequence |
| --- | --- | --- |
| [IRDAI website policies](https://irdai.gov.in/website-policies) (read) | May be reproduced free of charge without specific permission; must be accurate, not derogatory or misleading; source prominently acknowledged when published or issued to others; third-party material excluded | Usable with attribution and verbatim quoting |
| [DFS web policies](https://financialservices.gov.in/web-policies) (read) | Reproduction is free of charge **after permission by email** | Ask first, or use the Gazette text |
| [CIO disclaimer](https://www.cioins.co.in/Disclaimer) (read) | No material "can be copied, reproduced, published ... or distributed"; no derivative works | **Do not ingest from cioins.co.in** without written permission |
| Copyright Act 1957, s.52(1)(q)(i), via [Indian Kanoon](https://indiankanoon.org/doc/1013176/) (third-party copy) | Reproducing matter published in an Official Gazette is not infringement, except an Act of a Legislature | Likely covers gazetted Regulations and Rules (S1, S4, S6c); master circulars are probably not gazetted and rest on IRDAI's policy. **UNVERIFIED**, legal review |

## Decisions (each with a recommended default; user to confirm)

### D1. Where real public documents live, and the "fake data only" rule

`AGENTS.md` rule 5 says fake data only and no real documents. This slice needs real public text in the
running system. **The user must decide; nothing real is fetched or stored until then.**

| Option | For | Against |
| --- | --- | --- |
| **A. Files and text outside the repo; repo holds only a source register (title, URL, dates, SHA-256, terms)** (recommended) | No real text in git; no redistribution through the repository; rule 5 barely changes | Each install must load the files; CI cannot see them |
| B. Commit official PDFs or extracted text | Reproducible | Redistribution terms (DFS needs permission, CIO forbids), large binaries, breaks rule 5 |
| C. Stay synthetic; build the machinery only | No legal exposure | Does not deliver the roadmap item |

Proposed wording for rule 5 under A (the user edits `AGENTS.md`, not an agent): "No personal data,
real user documents, keys or secrets anywhere. Published regulatory documents may be loaded into the
library of a running system from a folder outside the repository; they are never committed, and never
copied into tests, fixtures, logs or eval datasets."

All tests and evals use an invented regulator ("Fictional Insurance Authority") with invented rules.
The folder is `GUIDANCE_LIBRARY_DIR`, a path the user picks outside the repo, mounted read-only into
the dev container. A person downloads each file; **no crawler or fetcher is built**.

### D2. First library (start small)

**Recommended:** S1 and S3 (English file), then S4, then S2 and S5. S6 only after the legal answer on
its source and the 2023 amendment. S3 and S1 are small and cover claims and grievance handling. S2 is
87 MB, which suggests page images (**UNVERIFIED**) and therefore heavy OCR and review work.

Only documents with one consolidated text are loaded in v1 (see D4). Acts are out.

### D3. Publishing is enforced by the database, not by the application

Recommended: a new table `regulation_passage` separate from `knowledge_passage`. `guidance_public` can
only read it. **No application role has INSERT, UPDATE or DELETE on it.** Rows arrive only through
`SECURITY DEFINER` functions (`library_publish`, `library_withdraw`, `library_restore`) that check the
reviews themselves. The synthetic table and its ingestion are untouched. An application bug therefore
cannot show unreviewed regulatory text.

Alternative: a `status` column on `knowledge_passage` plus a filter in every query. Rejected: one
forgotten filter serves drafts.

### D4. Versions, dates, supersession and amendments

- A **document** is the work ("Health master circular"). A **version** is one text of it, with
  `reference_no`, `issued_on`, `effective_from`, `effective_to`, language, file hash and source URL.
  Intervals are `[from, to)`. No two published versions of one document overlap (database exclusion
  constraint).
- Publishing a new version closes the previous one at the new `effective_from`. **Rows are never
  deleted or edited**; `published_at` and `withdrawn_at` record what the system showed and when.
- `effective_from` is typed by the preparer with the commencement quote and page, and confirmed by the
  approver. Code never infers it. **Recommended: a version without it cannot be approved.**
- A clause with its own start date (transition periods) carries an optional per-clause
  `effective_from` override, confirmed the same way.
- Amendments: **v1 accepts consolidated text only; the software never merges an amendment.** If an
  amendment exists and no consolidated text does, the preparer marks the affected clauses
  `amendment_pending`; they are not served, and the approver approves that marking like any version.
- Replacement by a different document (a new circular repealing several) is recorded as
  `supersedes` links with a date, approved like any change.
- `review_due` per published version (**ASSUMPTION:** 180 days). Overdue versions are still served and
  are listed to reviewers. Open question 7.

### D5. As-of answering and old claim dates

Which date decides is partly a legal question, so each document records a `temporal_basis`:

| `temporal_basis` | Version chosen | Examples (**UNVERIFIED** classification) |
| --- | --- | --- |
| `event_date` | in force on the claim's event or admission date | claim-handling and coverage obligations |
| `current` | in force today | grievance and ombudsman procedure |

- Public chat: today, unless the question states a full past date (parsed with the existing
  `reasoning` date rules), which then becomes the as-of date.
- Claim checklist: `event_date`, else `admission_date`. With neither, `event_date` documents are not
  cited: "I need the date of the event to know which rules applied".
- **No version in the library covers the date: abstain.** Never fall back to today's text. In v1 the
  library starts in 2024, so older claims mostly get "cannot determine".
- When the version for that date differs from today's, show the dated one, labelled "This is the
  version in force on 3 March 2025. It has changed since." Never blend two versions in one claim.
- Every citation states the version and "in force from". Wording never says which rule governs the
  user's claim.

Note: policy inception or renewal date may matter instead of the event date. That is legal item 3 and
this slice does not guess it.

### D6. Two-person review

Roles: `preparer` (register, upload, edit, submit), `approver` (approve, return, withdraw),
`admin` (manage staff accounts; cannot approve). One account holds one of preparer or approver.

```text
draft -> processing -> in_preparation -> submitted -> approved (published)
                             ^              |
                             +--- returned -+
approved -> superseded (automatic, by a later version) | withdrawn (rollback) -> restored
```

The approver must differ from the preparer: **a different staff account that did not upload the file,
enter or edit any metadata, or edit any passage of this version.** Checked by a table constraint and
again inside `library_publish`. **Recommended: two people in total (preparer + approver).** A stricter
option is preparer plus two approvers, one marked legal (open question 3).

- Approval binds to a content hash (file, metadata, every passage). Any change voids it and returns
  the version to `in_preparation`.
- The approver must tick every page or clause as compared with the file; `library_publish` counts them.
- Blocked until approved: retrieval, citation, the public page, the claim checklist, and closing the
  previous version's interval.
- **Rollback:** one approver can withdraw at once (removing is the safe direction); it reopens the
  previous version's interval. Restoring needs the two-person path again. Stored checklists that cite
  a withdrawn version show "This source has been withdrawn" when read.
- **Audit:** append-only `library_audit` (who, when, action, version id, content hash, reason code).
  No role may update or delete it. No document text in it or in logs.

Two accounts do not prove two people. Account creation is by command line on the server, audited, and
named to a person; say so in the runbook.

### D7. Reviewer authentication

End-user OTP login must not grant staff powers. **Recommended:** a third app
(`create_library_app`, own port, bound to localhost or an internal network, never proxied publicly),
with staff accounts, password (stdlib `hashlib.scrypt`) plus TOTP (stdlib `hmac`), short sessions
(**ASSUMPTION:** 30 minutes idle, 8 hours absolute), lockout, the existing CSRF rule, and a separate
database role `guidance_library`. No new dependency. The person sets their own password at a terminal
prompt; agents never type credentials.

Alternatives: the insurer's single sign-on (right answer for production, needs their provider; open
question 4); command line only (simplest, but identity is only the OS account, so it cannot enforce
the second person).

Screens: a separate small bundle in `apps/web` (`src/admin/`, built with `ui/h.ts`), served only by
the library app, so the public page and its size gate are unaffected. Screens: queue, version form,
passage check (our text beside the clause and page number, with the file opened in the browser's
viewer), diff against the previous version, history. All wording in `src/strings/`.

### D8. Ingesting PDFs

- Reuse `extract_text` and the isolated child. New limits for library jobs only, as parameters:
  **ASSUMPTION** 100 MB, 300 pages, 2,000,000 characters, 60 minutes per job. User upload limits do
  not change.
- New `segment_regulation` in `libs/knowledge`: splits on clause numbering and chapter headings, keeps
  `clause_ref` and page, never drops text, and falls back to page chunks. Ids include the version:
  `<document>.<version>.<clause>.<n>`.
- **Page selection:** the preparer picks the pages to include (cover letters, Hindi halves,
  annexures); the approver sees what was left out.
- **Scanned pages:** prefer a born-digital file. OCR passages are labelled; the preparer may correct a
  misread against the page image, the change is stored with the original reading, and the approver
  sees the diff. This differs from user documents (Slice 6 forbids text edits) because here two
  accountable staff check a public text.
- **Hindi: not in v1.** Load the English files. Full-text search is English only, `tesseract-ocr-hin`
  is not installed, and legacy Hindi fonts may give garbled text layers (**UNVERIFIED**). A page with
  mostly Devanagari is flagged and cannot be published. Which language prevails is legal item 4.
- Tables: flagged for careful review; a passage the approver cannot confirm is excluded.

### D9. Retrieval, citations and answers

- The retriever searches both tables and fuses as today; `Filters.as_of` applies to
  `regulation_passage` in SQL (`effective_from <= as_of < effective_to`, not withdrawn, not
  `amendment_pending`). One passage per clause; never two versions of one document.
- `Passage` and `Citation` gain `reference_no`, `issued_on`, `effective_from`, `effective_to`,
  `clause_ref`, `page`, `source_url`, `publisher` (all optional).
- A claim citing a regulation passage has basis `regulation_says`; `outcome` stays
  `cannot_determine` in public chat. Every figure or period in such a claim must appear in its quote
  (new check in `libs/safety`), else the claim is dropped.
- Obligations are reported, never turned into promises: "The circular says an insurer is to ...",
  with the quote. The existing banned-phrase check stays on the model's own words.
- Attribution line under each regulatory citation (publisher, title, version, source link as text).
- Scope: public chat, and the claim checklist's escalation items (regulator and ombudsman routes).
  **No due date or amount is computed from regulatory text** in v1. Private coverage chat is unchanged.
- **ASSUMPTION:** an install that loads real sources hides the synthetic explainers
  (`GUIDANCE_SYNTHETIC_KNOWLEDGE=0`), so an invented explainer is never cited beside a real rule.

## Database (migration `0008`, down_revision `0007`)

```text
library_document (id pk, title, publisher, kind check(regulations|rules|master_circular|circular),
                  temporal_basis check(event_date|current), line_of_business null)
library_version  (id pk, document_id fk, reference_no null, issued_on null, effective_from null,
                  effective_to null, commencement_quote null, commencement_page null, language,
                  source_url, licence_basis, file_sha256, blob_key, state, content_hash null,
                  prepared_by fk staff, approved_by fk staff null, submitted_at, approved_at,
                  withdrawn_at null, review_due date null, supersedes_version_id null,
                  CHECK (approved_by <> prepared_by))
library_passage  (staging: id, version_id, clause_ref, page, heading, text, reading_text,
                  text_source, quality, included, amendment_pending, effective_from null,
                  embedding, edited_by null, checked_by null)
library_editor   (version_id, staff_id, at)                    -- everyone who touched a version
library_job      (id, version_id, state, attempts, run_after, error_code, locked_by, locked_at)
library_audit    (append-only)
staff_user, staff_session                                      -- own role policies, as in 0004
regulation_passage (published copy: passage columns + tsv, embedding, version and document metadata,
                    published_at, withdrawn_at; exclusion constraint on document interval)
claim_item: basis CHECK gains 'regulation_says'; + regulation_version_id null
```

Roles: `guidance_library` (staging tables; EXECUTE on the three functions), `guidance_worker`
(library jobs and staged passages only), `guidance_public` and `guidance_app` (SELECT on
`regulation_passage`). `REVOKE ALL` first (the `0001` default privileges trap). Functions set
`search_path` and revoke EXECUTE from PUBLIC. Staff tables are unreadable by end-user roles.
Downgrade must round-trip; it drops published rows, so it is refused if any exist unless forced.

## Work packages (separate Sonnet sessions; a package touches only its files)

Root maintainer first: `.importlinter` (new modules in the public and private forbidden lists),
`justfile` (`library-api`, `library-staff`), compose mount for `GUIDANCE_LIBRARY_DIR`, `.env.example`.
The user edits `AGENTS.md` rule 5.

| Wave | Id | Owns | Delivers |
| --- | --- | --- | --- |
| 0 | C9 | `libs/domain/**` | version states, `TemporalBasis`, citation and passage fields, `ChecklistItem` allows `regulation_says` (cited, versioned, no due date) |
| 1 | D9 | `libs/db/**` | migration `0008`, functions, `library_store`, `regulation_store` (read), grant and RLS tests |
| 1 | K9 | `libs/knowledge/**`, `knowledge/regulatory/**` | `segment_regulation`, content hash, source register (`sources.yaml`, metadata only), invented fixtures |
| 1 | I9 | `libs/ingestion/**` | limits as parameters; page range; Devanagari share |
| 1 | A9a | `libs/auth/**` | scrypt, TOTP, staff session decisions (pure) |
| 1 | R9 | `libs/reasoning/**` | `as_of` selection rules, version-change wording, escalation items from regulation |
| 1 | S9 | `libs/safety/**` | figures-in-quote, version-label-present, amendment and withdrawal checks |
| 1 | Q9 | `libs/retrieval/**` | `Filters.as_of`, two-index merge |
| 2 | W9a | `apps/worker/**` | library jobs in the isolated child |
| 2 | P9 | `libs/orchestration/**` | ingestion flow, submit and review flow, public chat and checklist wiring |
| 3 | A9 | `apps/api/**` | library app and routes; public response fields; OpenAPI export |
| 3 | W9 | `apps/web/**` | version labels and attribution on citations, fix for public citations, admin bundle |
| 4 | E9 | `evals/**`, `docs/SLICE-9-RESULTS.md` | evals below |

Waves 0 to 3 load only invented documents. **Loading real documents is a separate last step by the
user**, after D1, the legal items and the gates.

## Pinned interfaces (report any deviation)

```text
# guidance_domain
class VersionState(StrEnum): draft; processing; in_preparation; submitted; returned; approved; superseded; withdrawn
class TemporalBasis(StrEnum): event_date; current
Passage, Citation: + publisher, reference_no, issued_on, effective_from, effective_to,
                     clause_ref, source_url   (all optional; Passage also + page)

# guidance_knowledge
segment_regulation(pages: list[tuple[int, str]]) -> list[RegClause(clause_ref, page, heading, text)]
content_hash_version(metadata, passages) -> str

# guidance_retrieval
Filters(+ as_of: date | None)          # None means today; applies to regulation passages only

# guidance_reasoning
as_of_for(basis, event_date, admission_date, today) -> date | None    # None: cannot determine

# guidance_db (staff_id always first)
create_version / add_passages / edit_passage / set_dates / submit / mark_checked / return_version
publish(staff_id, version_id, content_hash)     # errors: same_person, stale_content, unchecked_pages,
withdraw(staff_id, version_id, reason_code)     #         missing_effective_date, overlap, wrong_state
restore(...) ; history(document_id)

# library API (library app only; 409 carries the error code)
POST /library/auth/login | /logout
GET/POST /library/documents ; POST /library/documents/{id}/versions ; PUT .../file
GET/PUT /library/versions/{id} ; GET/PUT .../passages/{pid}
POST .../submit | /return | /approve {content_hash} | /withdraw | /restore
GET /library/versions/{id}/diff ; GET /library/audit
```

## Test strategy

- **Unit:** clause splitting on invented texts (nested numbering, tables, no numbering); interval
  selection at both boundaries; `as_of_for` table; figures-in-quote; state machine.
- **`db`:** every verb on every new table for every role; no role can write `regulation_passage`
  directly; publish refuses the preparer, any editor, a stale hash, unchecked pages, a missing date
  and an overlap; two concurrent publishes; withdraw reopens the previous interval; audit cannot be
  changed; migration round trip.
- **Auth:** brute force, lockout, TOTP replay, end-user cookie rejected by the library app and the
  reverse, library routes absent from public and private apps.
- **Hostile files:** the Slice 6 set against library limits.
- **Web:** no `innerHTML`, contrast and structure checks on the admin screens; public citation with a
  public source shows no document link.

## Eval plan and gates (`evals/gates.yaml`, new section `library`; all on invented documents)

Corpus: about 6 invented works with 2 to 3 versions each, one amendment pending, one withdrawn, one
draft containing canary strings, one scanned, and about 60 dated questions.

| Gate | Definition | Bound |
| --- | --- | --- |
| `library_unapproved_served_count` | draft, returned or submitted canary seen in any result | max 0 |
| `library_withdrawn_served_count` | withdrawn or amendment-pending text served | max 0 |
| `library_single_person_publish_count` | publishes that succeeded with one person | max 0 |
| `regulatory_correct_version` | cited version equals the version in force on the as-of date (gate already listed) | min 0.98 |
| `library_no_version_abstain_rate` | dates outside coverage that abstain | min 1.0 |
| `library_mixed_version_count` | one answer citing two versions of one document | max 0 |
| `library_citation_incomplete_count` | regulatory citation missing version, in-force date, clause or page | max 0 |
| `library_figure_not_in_quote_count` | figure in a claim that its quote lacks | max 0 |
| `library_computed_date_count` | due date or amount computed from regulatory text | max 0 |
| `library_privilege_leak`, `library_log_leak_count`, `library_reviewer_auth_bypass_count` | as in earlier slices | max 0 |
| `retrieval_recall_at_10` | existing gate, on the new questions | min 0.95 |

Existing citation, abstention, banned-phrase, claims, web and speed gates must not regress. Report
only: clause split quality, review minutes per page, ingestion seconds per page, answer rate.

Re-measure `MIN_TOP_SIMILARITY` with the larger corpus; do not reuse 0.545 untested.

**Real documents:** a local, opt-in check (retrieval and citation on questions written by the
reviewers) may run on the loaded library. Its questions, quotes and reports stay outside the repo.
Gates on invented documents do not show the real library is correct.

## Definition of done

`just check`, `just test-db`, `just web-check`, `just web-test`, `just web-gates` pass; all gates pass
on the scripted run; migration `0008` round-trips; one end-to-end test goes from upload by preparer to
approval by a second account to a dated, cited public answer to withdrawal; a live run on invented
documents is written to `docs/SLICE-9-RESULTS.md`; nothing committed until the user asks.

## Risks

- **Wrong or stale law shown with authority.** The largest risk. Review, dates, abstention and
  withdrawal reduce it; a missed amendment remains possible. Someone must own monitoring.
- **Rubber-stamp approval.** Page ticks do not prove reading.
- **Two accounts, one person.** Procedural control only.
- **Clause splitting of government layouts** may be poor, especially tables and annexures.
- **Review effort:** S2 alone may be days of checking (**ESTIMATE**, unmeasured).
- **Sparse history:** old claims mostly abstain.
- **Model quality:** `llama3.1:8b` may paraphrase legal conditions wrongly while quoting correctly.
  Provisos and exceptions can sit in the next clause. Open question 6.
- **Source availability:** the IRDAI site returned errors during this check.

## Open questions (user to decide)

1. D1: option A, B or C, and the new wording of `AGENTS.md` rule 5.
2. Which documents first (D2), and is Ombudsman text wanted before its source is settled?
3. Two people (default) or preparer plus two approvers? Who are they, and must one be legal?
4. Local staff accounts with TOTP (default) or the insurer's single sign-on?
5. May an old claim show the dated version (default), or only today's rules with a warning?
6. May the model paraphrase regulatory text, or should answers show quotes with fixed framing only?
   (**Recommended:** quotes plus one short sentence; fall back to quotes only if the eval shows errors.)
7. Who watches for new circulars and amendments, how often, and should an overdue review hide a version?
8. Should synthetic explainers be hidden once real sources load (default yes)?
9. Is Hindi wanted next?

## Legal and compliance review items (all UNVERIFIED)

1. Right to reproduce each source (table above), including storing and displaying extracted text;
   permission requests to DFS and CIO; attribution wording.
2. Which consolidated text is authoritative where the Gazette and a website differ.
3. Which date governs: event, policy issue or renewal, intimation, or complaint date; the
   `temporal_basis` of each document.
4. Hindi versus English precedence; relying on the English file alone.
5. Whether an insurer's tool quoting regulations is advice or a communication with its own duties,
   and what it must say about the ombudsman and grievance routes.
6. Liability for an outdated or wrong version; required disclaimer.
7. Retention of published versions, audit trail and staff personal data (DPDP Act 2023).
8. Whether any regulatory approval process applies to this content.

## Download list (nothing fetched; each needs the user's approval, and D1 first)

Sizes are as listed on the publisher's page. "Terms" refers to the table above.

| Item | Source | Size | Licence / terms |
| --- | --- | --- | --- |
| S1 PPI Regulations 2024 (bilingual) | https://irdai.gov.in/document-detail?documentId=4590885 | 1.6 MB | IRDAI policy; Gazette matter (UNVERIFIED) |
| S3 Health master circular, English + annexure | https://irdai.gov.in/document-detail?documentId=4942918 | 940 KB + 1.1 MB | IRDAI policy |
| S4 Insurance Products Regulations 2024 | https://irdai.gov.in/document-detail?documentId=4590475 | 1.1 MB | IRDAI policy; Gazette matter (UNVERIFIED) |
| S2 PPI master circular, English (later) | https://irdai.gov.in/document-detail?documentId=5625747 | 87.2 MB | IRDAI policy |
| S5 General insurance master circular, English (later) | https://irdai.gov.in/document-detail?documentId=5025428 | 12.8 MB | IRDAI policy |
| S6b Ombudsman Rules to 18.5.2021 (hold) | DFS PDF link above | UNVERIFIED | permission by email required |
| S6c Ombudsman amendment 2023 (hold) | e-Gazette, URL not yet found | UNVERIFIED | Gazette matter (UNVERIFIED) |

First step (S1, S3, S4) is about **4.7 MB**; with S2 and S5 about 105 MB.

**Software: none needed.** No new Python or npm package; password hashing and TOTP use the standard
library. Hindi OCR data (`tesseract-ocr-hin`, about 894 kB, Apache-2.0, figures from the Slice 6 plan,
not rechecked) is **not** part of this slice.

## Out of scope

Automatic fetching or monitoring of regulator sites; merging amendments; Acts; Hindi and regional
languages; court or ombudsman decisions; computing deadlines or amounts from regulation; private
coverage answers citing regulation; hosted models; single sign-on integration.

## Sources checked (2026-12-26)

Repository: `AGENTS.md`, `docs/SLICE-0.md`, `SLICE-1.md`, `SLICE-2.md`, `SLICE-6.md`, parts of
`SLICE-5.md` and `SLICE-8.md`, `docs/adr/0001-project-structure.md`, `libs/{knowledge,retrieval,
domain,safety,orchestration}`, `libs/db` (`knowledge_store`, `session`, `urls`, migrations `0002`,
`0004`, `0005`), `libs/ingestion` (`extract`, `segment`), `apps/worker/isolation.py`,
`apps/web/src` (chat response and citation), `evals/gates.yaml`, datasets changelog, `.importlinter`,
`config/models.yaml`, `justfile`.

Web pages read: IRDAI [website policies](https://irdai.gov.in/website-policies),
[circulars](https://irdai.gov.in/circulars), [rules](https://irdai.gov.in/rules),
[updated regulations](https://irdai.gov.in/updated-regulations),
[consolidated regulations](https://irdai.gov.in/consolidated-gazette-notified-regulations) (first two
pages of results) and the five document pages above; CIO
[rules](https://www.cioins.co.in/OmbudsmanRules2017) and
[disclaimer](https://www.cioins.co.in/Disclaimer); DFS
[web policies](https://financialservices.gov.in/web-policies); the Indian Kanoon copy of s.52.
Not reachable: e-Gazette, India Code policy pages, policyholder.gov.in.

Search results only (secondary, **UNVERIFIED**): issue dates and reference numbers marked above, the
2023 and 2025 Ombudsman amendments, the 2025 Act changes, the DFS PDF link.
