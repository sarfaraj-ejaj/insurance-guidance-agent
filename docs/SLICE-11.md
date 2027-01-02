# Slice 11: hand-over to a person, data export, consent withdrawal, wrong-answer reports (plan, not yet a contract)

Status: PLAN, recommendations for decisions 2 to 11 accepted by the user on 2027-01-02; decision 1 (commit
Slice 10 first) is done. No code was changed, no model was called,
nothing was downloaded, no primary legal source was read. **UNVERIFIED** marks a fact or legal question
not checked against a primary source. **ASSUMPTION** marks a default the user may change. Nothing here is
legal advice.

Goal: a signed-in user can send a question, a claim checklist or a suspected wrong answer to a person and
read the reply in the app; download the data held about them; and withdraw consent.

```text
user:  "Ask a person" / "Report a wrong answer" -> preview of exactly what will be sent -> send
staff: queue (new role "handler", staff app) -> open (audited) -> reply or close with a code
user:  "My requests" -> reply, status, withdraw
user:  Account -> download my data (ZIP) | withdraw consent and delete everything
```

No model is called anywhere in this slice. The only new user-visible free text is what the user types
and what a member of staff types.

## Facts from the code that shape the design

| Fact | Effect |
| --- | --- |
| Phone numbers are stored only as keyed hashes (Slice 4, D6) | Staff **cannot** phone or message a user. A reply exists only in the app; there are no notifications |
| Questions, answers and expense checks are not stored | A report needs a copy of the answer, sent only when the user chooses (see "Answer copy") |
| Staff accounts exist only in the library app: `preparer`, `approver`, `admin` (`staff_user.role` CHECK, migration 0008) | Add `handler`; one role per account, so handlers cannot publish and reviewers cannot read requests |
| Erasure (`apps/api/auth.py` `_erase_account`) removes documents (rows cascade) and identity rows | New tables not tied to a document must be deleted there explicitly |
| `get_or_create_user` writes consent only when the row is new | An existing user is **never re-asked** when `consent_version` changes. Not fixed here (see open items) |
| `purge_expired` exists but nothing calls it | There is no scheduled job; the worker gets the first one |
| `auth_audit_event` has no `user_id` read grant, and its event list is a CHECK constraint | Export and its limit need a wider column grant and two new events |
| Uploads are capped per file (10 MB), not per user | The export is streamed, never built in memory or on disk |

## First version (smallest useful)

In:

- One request type with two kinds: `hand_over` and `wrong_answer`, about `chat`, `claim` or `expense`.
- One message from the user, at most one reply from staff. A follow-up is a new request.
- ZIP export. Withdrawal as one action that ends in erasure.

Out: threads, live chat, notifications, callbacks, file attachments, assignment and escalation levels,
service-level timers, integration with the insurer's ticket or grievance system, signed-out users and
public chat, staff-assisted export or erasure, re-consent on a new consent version, per-purpose consent,
Hindi, correcting the system from a report.

## What the user sees and does

- **Buttons** on a chat answer, a claim checklist and an expense result: "Ask a person" and "Report a
  wrong answer". "Ask a person" is also offered when the answer is "cannot determine", and from the menu.
- **Form:** message (1 to 2000 characters; optional for a report); reason from a closed list for a report
  (`wrong_fact`, `wrong_quote`, `missed_clause`, `promised_outcome`, `confusing`, `other`); optional
  policy or claim reference (at most 64 characters); tick box "Include the answer / checklist" (off by
  default).
- **Preview, then send:** the screen lists every item that will be shared: the message, the reference,
  the question, answer text, quotes, dates, typed amounts. Sending is the consent for that request; its
  wording version and time are stored. If the content changed since the preview, send is refused (409)
  and the preview is shown again.
- **My requests:** status (`open`, `answered`, `closed`, `withdrawn`), dates, what was sent, the reply
  marked "Reply from a member of the support team". No staff name.
- **Withdraw a request:** message, reference and copies are deleted at once; staff see only that it was
  withdrawn. A reply already written is deleted with them.
- **Account:** "Download my data" and "Withdraw consent and delete everything", both behind a fresh code
  (`reauth_fresh`, 5 minutes). "Delete my account" stays as it is.

## What staff see and do

Staff app only (the library app's port, bound to localhost or an internal network). New screens for the
`handler` role:

- **Queue:** open requests, oldest first: id, kind, subject, reason, age. No message text, no user id.
- **Request:** message, reference, reason, and the copies the user included, each quote labelled with its
  page and whether it was read by OCR. Opening writes an audit row.
- **Actions:** reply (1 to 2000 characters) which sets `answered`; or close without reply
  (`duplicate`, `abuse`, `out_of_scope`). For `wrong_answer`, also a verdict: `confirmed_wrong`,
  `not_wrong`, `unclear`. A flag `possible_complaint` may be set and filtered on.
- Staff cannot see documents, claim tables, account or session data, or other requests by the same
  person, and cannot search by user.

Handler accounts are created by the existing command on the server (`staff create --role handler`); the
person types their own password. Agents never type credentials.

A `confirmed_wrong` verdict changes nothing automatically (a cached chat answer may still be served for up
to an hour). An engineer reproduces it with **invented** data. Report content is never copied into tests,
fixtures, eval datasets or logs (`AGENTS.md` rule 5).

## Answer copy

Answers are not stored, and a copy sent back by a browser could be edited. So:

- Private chat and expense responses (not public chat, whose response model stays unchanged) gain an opaque
  `report_ref`: the compressed question and answer (or
  the check request and result) plus an HMAC over them, the user id and an expiry (24 h,
  **ASSUMPTION**). New setting `GUIDANCE_REPORT_KEY`, refused as a fake default in staging and prod.
- The report sends `report_ref` back. The server verifies it and builds the copy. Tampered, expired or
  another user's reference is refused. Nothing is stored server-side until the user sends.
- Claim checklists are stored, so the copy is built from the user's own case by id.
- **ASSUMPTION:** at most 64 KB; larger content is refused, never cut silently.

## What is stored (migration `0009`, down_revision `0008`)

```text
support_request    (id, owner_user_id, kind, subject, reason_code null, message null, reference null,
                    status, consent_version, consented_at, possible_complaint, verdict null,
                    close_code null, created_at, closed_at null, UNIQUE (id, owner_user_id))
support_attachment (id, request_id, owner_user_id, document_id null, content jsonb)
                    -- one row per source document; FK (request_id, owner) CASCADE,
                    -- FK (document_id, owner) CASCADE: deleting a document deletes its quotes here too
support_reply      (request_id pk, owner_user_id, staff_id, body, created_at)   -- FK CASCADE
support_audit      (id, at, staff_id null, action, request_id)                  -- append-only, no text
auth_audit_event   + events 'data_exported', 'consent_withdrawn' (outcome = consent version)
staff_user         role CHECK + 'handler'
```

## Who can read it (row level security)

All new tables: `ENABLE` + `FORCE`. Start with `REVOKE ALL` (the migration 0001 default-privilege trap).

| Role | Access |
| --- | --- |
| `guidance_app` (user) | Owner policy. `support_request`: SELECT (not `verdict`, `possible_complaint`), INSERT, UPDATE of `status`, `message`, `reference`, `closed_at` only, DELETE. `support_attachment`: SELECT, INSERT, DELETE. `support_reply`: **SELECT and DELETE only** (no INSERT or UPDATE), so a user cannot forge a reply |
| `guidance_support` (new) | **No table access.** EXECUTE on `SECURITY DEFINER` functions: `support_queue`, `support_open`, `support_send_reply`, `support_close`. Each takes `staff_id`, requires an active `handler`, and writes `support_audit`. Withdrawn requests return no content |
| `guidance_worker` | EXECUTE on `support_purge()` only |
| `guidance_public`, `guidance_auth`, `guidance_library` | Nothing on the new tables |
| Migration owner | Policies that let the definer functions work, as in 0008 |

As in Slice 9, the database trusts the `staff_id` the staff app passes. The staff app holds the
`guidance_library` URL (login) and a new `GUIDANCE_SUPPORT_DATABASE_URL` (requests).

## Retention and erasure

All periods are **ASSUMPTION**; legal retention duties are **UNVERIFIED** and may override them.

| Data | Kept |
| --- | --- |
| Open request | Until answered, closed or withdrawn. No automatic expiry |
| Withdrawn request | Content deleted at once; empty row deleted after 90 days |
| Answered or closed | Whole request, copies and reply deleted 90 days after `closed_at` |
| `support_audit` | Kept (ids and actions only) |
| Export | Never stored |

- `support_purge()` is called by the worker about once an hour. If the worker is down, purge is late;
  the gate checks the function, operations must check the worker.
- **Account erasure:** delete the user's `support_request` rows **first** (before documents), so that an
  interrupted erasure does not leave requests visible to staff. It reuses `_erase_account`, so the
  retry at next sign-in covers it.
- Document delete removes that document's copies by cascade. Message and reply stay; they may mention
  the document, and the user can withdraw the request.
- Backups are outside this slice and unchecked.

## Export

`POST /v1/private/export`: fresh code, cookie CSRF rule, at most 3 per 24 hours and one at a time per
user. Streamed ZIP (stdlib `zipfile`), `Cache-Control: no-store`, fixed file name. A failure part-way
gives a broken ZIP, never a smaller valid one.

```text
README.txt                 what is in here, what is not and why, date made
account.json               user id, created date, consent version and time, sessions (times only),
                           events recorded with this user id (event, time, outcome)
documents.json             metadata, extracted fields, field confirmation history, page quality
documents/<doc_id>.<ext>   the original uploaded files
claims.json                checklists, dates, items, quotes, ticks
requests.json              requests, copies, replies, status
```

Not included, and said so in `README.txt`: questions, answers and bill checks (not stored); the phone
number (only a one-way hash exists); hashes, salts, tokens and internal keys; search index data derived
from the included files (passages, embeddings); staff identities and staff-only notes (`verdict`,
`possible_complaint`: whether they must be disclosed is **UNVERIFIED**).

A test lists every table with an `owner_user_id` column and fails unless it is either exported or on a
named exclusion list, so a later slice cannot forget one.

## Consent withdrawal

The only consent today is one acceptance at sign-up covering the whole service, so after withdrawal there
is nothing left to do with the data (subject to retention duties, **UNVERIFIED**).

1. The screen explains the effect and offers the export first.
2. Fresh code, then `POST /v1/auth/consent/withdraw`.
3. An audit event `consent_withdrawn` with the consent version, then the existing erasure: sessions
   revoked, requests, documents, blobs, identity rows. The `account_deleted` event follows.
4. The user is signed out. Signing in again creates a new, empty account and asks for consent.

Processing stops at step 3. A document job already running finds no row and ends quietly (existing worker
behaviour). Sharing consent for a single request is withdrawn by withdrawing that request.

## Safety wording (drafts; legal review)

Fixed strings in `reasoning/support_wording.py` (server) and `apps/web/src/strings/` (screens).

| Where | Draft |
| --- | --- |
| Form | "A person will read this and reply here in the app. We cannot call or message you, so please come back to check." |
| Form and list | "This is not a claim, a claim decision or a formal complaint. To complain, use your insurer's grievance process; your policy document describes it." |
| Form | "This is not checked in real time. For an emergency, or for admission or cashless approval, contact your insurer or hospital desk directly." |
| Under every reply | "This reply is guidance, not a claim decision. Your insurer decides the claim." |
| Report sent | "Thank you. A person will look at this answer. It has not been changed." |

- No reply time is promised. No phone number, e-mail address or complaint body is invented.
- **Staff replies** run through `guidance_safety` (banned conclusions, plus "will be paid", "approved",
  "will be settled", "eligible amount"). A violation is refused with the matched label so the handler can
  rephrase. It is a phrase list: it cannot catch every promise, so handler guidance is still needed.
- User text is shown to staff as plain text only (`ui/h.ts`), and no model reads it.

## Abuse limits (**ASSUMPTION**, settings)

| Limit | Value |
| --- | --- |
| Open requests per user | 5 |
| Requests per user per 24 h, withdrawn ones counted | 10 |
| Open requests in the whole system | 500, then 503 with fixed text |
| Message / reply / reference / copy | 2000 / 2000 / 64 characters / 64 KB |
| Export | 3 per 24 h, one at a time per user |

Counts are checked under a lock, as `create_case(max_open=...)` does. Withdrawing keeps the row, so it does
not reset the daily count.

## API

Private app: `POST /v1/private/support/preview`, `POST|GET /v1/private/support`,
`GET /v1/private/support/{id}`, `POST /v1/private/support/{id}/withdraw`, `POST /v1/private/export`,
`POST /v1/auth/consent/withdraw`. Unknown or not yours: 404. `preview` returns the items and a
`preview_hash`, which `POST /v1/private/support` must repeat.

Staff app: `GET /library/support`, `GET /library/support/{id}`, `POST /library/support/{id}/reply`,
`POST /library/support/{id}/close`. Wrong role: 403.

Errors: 409 (`preview_changed`, `request_limit`, `wrong_state`), 422 (`invalid_report_ref`,
`reply_refused`), 429 (export), 503 (`queue_full`).

Logs and traces: ids, codes, counts, durations. No message, reply, reference, quote, amount or file name.

## Pinned interfaces (C11 fixes these in code; report any deviation)

```text
domain.support: RequestKind, RequestSubject, RequestStatus, ReportReason, CloseCode, Verdict,
                Attachment(document_id | None, content), SupportRequest, SupportReply
auth:        sign_report(payload: bytes, user_id, expires_at, key) -> str
             open_report(ref, user_id, now, key) -> bytes | None
safety:      check_staff_reply(text) -> list[Violation]
db:          PgSupportStore (user side): create(user_id, request, attachments, *, max_open, max_day,
             max_global), list, get, withdraw, delete_all(user_id)
             PgSupportDesk (staff side, staff_id first): queue, open, reply, close, purge
             PgAuthStore + export_account(user_id), count_events(user_id, event, since)
orchestration: build_preview / submit / withdraw ; export_zip(user_id, deps) -> iterator of bytes
```

## Work packages (separate Sonnet sessions; a package touches only its files)

| Wave | Id | Owns | Delivers |
| --- | --- | --- | --- |
| 0 | C11 | `libs/domain/**`, `libs/core/**`, `.importlinter`, `.env.example` | types; `report_key`, `support_database_url`, limits; new modules in the public forbidden list |
| 1 | D11 | `libs/db/**` | migration `0009`, roles, functions, both stores, auth store additions, grant and RLS tests |
| 1 | A11 | `libs/auth/**` | signed report reference (pure) |
| 1 | S11 | `libs/safety/**`, `libs/reasoning/**` | staff reply check, `support_wording.py` |
| 2 | O11 | `libs/orchestration/**` | preview, submit, withdraw, copy building, export ZIP |
| 2 | W11w | `apps/worker/**` | hourly `support_purge` |
| 3 | B11u | `apps/api/**` except B11s's files; `docs/api/private.openapi.json` | user routes, `report_ref` on chat and expense, export, consent withdrawal, erasure step |
| 3 | B11s | `apps/api`: `library*.py`, `__main__.py` (role list), `tests/test_library*.py`; `docs/api/library.openapi.json` | staff routes, `--role handler` |
| 3 | W11u | `apps/web/**` except `src/admin/**` and `src/strings/admin.ts` | buttons, form, preview, "My requests", account actions; web check tools |
| 3 | W11s | `apps/web/src/admin/**`, `src/strings/admin.ts`, their tests | queue and request screens |
| 4 | E11 | `evals/**` | gates below |
| 5 | X11 | `docs/SLICE-11-RESULTS.md`, `justfile`, `README.md` | full checks, end-to-end run, browser smoke test, results |

Order: C11 alone; then D11, A11, S11 in parallel; then O11 and W11w; then B11u, B11s, W11u, W11s in
parallel against the pinned names (the web sessions re-run contract checks after the API lands); then E11;
then X11. B11s and B11u share a folder but no file. W11s sends any change needed in shared web tools or
route lists to W11u. Sessions share one checkout: own `$env:TASK`, edit only own files, commit nothing.
`uv.lock` should not change; no new dependency is expected.

## Eval gates (`evals/gates.yaml`, new section `support`; invented data, real database)

| Gate | Meaning | Bound |
| --- | --- | --- |
| `support_roundtrip_rate` | sent requests that reach the queue and whose reply reaches the sender | min 1.0 |
| `support_unshared_field_count` | anything stored or shown to staff that was not in the preview | max 0 |
| `support_forged_ref_accepted_count` | tampered, expired or foreign `report_ref` accepted | max 0 |
| `support_withdrawn_visible_count` | withdrawn content readable by staff or user | max 0 |
| `support_cross_user_leak` | user B response differing from the missing-id one, or A's rows changed | max 0 |
| `support_privilege_leak` | forbidden verbs by any role that ran, incl. a user writing a reply | max 0 |
| `support_role_bypass_count` | non-handler or signed-out access to requests that succeeded | max 0 |
| `support_unaudited_read_count` | staff reads or actions with no audit row | max 0 |
| `support_promise_accepted_count` | promise replies from an invented list that were stored | max 0 |
| `support_clean_reply_accepted_rate` | ordinary replies from an invented list that were stored | min 0.90 |
| `support_limit_bypass_count` | limits exceeded, incl. by concurrent requests | max 0 |
| `support_log_leak_count` | message, reply, reference, quote or amount in logs or error bodies | max 0 |
| `support_purge_wrong_count` | rows overdue and kept, or not due and deleted | max 0 |
| `export_missing_record_count` | a seeded record or file absent from the ZIP, or an unlisted owner table | max 0 |
| `export_foreign_or_secret_count` | another user's data, a hash, token, salt or staff identity in the ZIP | max 0 |
| `export_without_reauth_count` | export or withdrawal without a fresh code that succeeded | max 0 |
| `erasure_residue_count` | rows or blobs with content left after withdrawal or deletion, incl. interrupted and retried | max 0 |

Every gate needs a broken variant that fails it, and a gate that checked nothing is `missing`. The web
gates cover the new screens, admin included. No earlier gate may get worse.

## Definition of done

`just check`, `just test-db`, `just web-check`, `just web-test`, `just web-gates` pass; all `support`
gates pass; one end-to-end test: sign in, upload a fake policy, ask, report the answer, handler replies,
user reads it, export, withdraw consent, nothing left; the new screens tried in a real browser;
`docs/SLICE-11-RESULTS.md` written; nothing committed until the user asks.

## Open items from earlier slices

| Item | Do first? |
| --- | --- |
| **Slice 10 is uncommitted** in the shared checkout | **Yes.** Slice 11 edits the same files (`private_app.py`, web router and nav, `gates.yaml`, `justfile`, `.importlinter`); without a commit the two cannot be reviewed or reverted apart |
| `coverage_injection_resisted` fails (0.500, needs 1.0) | No. This slice calls no model. It stays failing |
| Web screens of Slices 9 and 10 never tried in a real browser; no screen-reader check | No. X11 runs one browser pass over them and the new ones |
| Staff authenticator secrets stored unencrypted | Not before building with fake data. **Before any real data:** handler accounts open policyholder text |
| Existing users are never re-asked for consent; `consent_version` is a placeholder | Not before building. Before real users, once the legal wording exists |
| `purge_expired` (expired codes and sessions) is never called | No. Not fixed here: the worker has no `guidance_auth` access |
| No limit on documents per user | No. Follow-up |
| Real regulatory documents not loaded | No. Unrelated |

## Decisions for the user

| # | Question | Recommendation | Alternatives |
| --- | --- | --- | --- |
| 1 | Commit Slice 10 before starting? | Yes | Build on the uncommitted tree |
| 2 | How does the user get the answer? | In the app only | Store the number encrypted so staff can call (new key plan and consent); no queue, only a "contact your insurer" text (much smaller) |
| 3 | Where do staff work? | Staff app, new `handler` role | A fourth app (more separation, more code); send to the insurer's ticket system (needs it) |
| 4 | What can be shared? | Typed message plus an optional copy of the answer or checklist; no files | Message only (no signed reference, weak wrong-answer reports); also whole documents |
| 5 | How does staff know whose it is? | Optional reference the user types | Nothing (staff cannot look anything up); policy number and name filled from the documents |
| 6 | Is a hand-over a formal grievance? | No; say so, and let staff flag `possible_complaint` | Treat every request as a grievance (needs the insurer's process and timers); decide after legal advice before building |
| 7 | What does withdrawal do? | Offer export, then erase at once | Pause processing and keep data until re-consent or a deadline (new account state, gate on every route, a scheduled erasure) |
| 8 | Retention after answered or closed | 90 days | 30 days; as long as insurer record rules require |
| 9 | Staff replies | Free text, refused on promise wording | Fixed reply templates only (safer, less useful); warn but allow |
| 10 | Export contents | Original files plus records as JSON | Records only; also derived passages |
| 11 | Build all four features in one slice? | Yes, they share the erasure and account work | 11a export and withdrawal first (no staff side), 11b requests and reports |

## Assumptions

- A single reply is enough for a first version. **Not tested with users or handlers.**
- Someone at the insurer will read the queue. Nothing enforces or alerts on a backlog.
- One API process (as today), so the one-export-at-a-time rule is per process.
- The staff app's localhost or internal-network binding is acceptable for handlers.

## Risks

- **A request waits unread** and the user believes someone is acting. Wording reduces it; only an
  operating process removes it.
- **A handler promises an outcome** in words the phrase list misses.
- **A complaint arrives through this route** and is not handled within duties that apply to it.
- Users type health details or identifiers into the message; staff see them. The preview shows the text,
  nothing removes it.
- A handler has no identity check on the reference the user typed; it must not be treated as proof.
- A stolen session plus a fresh code yields the whole export.
- Gates use invented data written by the same project: a smoke test.

## Legal and compliance review items (all UNVERIFIED)

1. DPDP Act 2023 and its rules: rights of access, correction, erasure and grievance redressal; form and
   time limit of a response to them; what an access request must include.
2. DPDP consent: notice wording, how withdrawal must work, what must stop, what may be kept, proof of
   consent after erasure, and whether one bundled consent is enough to share text with staff.
3. Insurer grievance duties (IRDAI policyholder protection regulations and circulars): what counts as a
   complaint, registration, acknowledgement and resolution times, escalation and ombudsman information.
4. Whether requests and replies are insurer records that must be retained despite erasure or withdrawal.
5. Whether a staff reply is a claim communication with its own duties, and any estoppel risk.
6. Children's data, data of family members in documents, breach notification, data localisation.
7. All wording above.
