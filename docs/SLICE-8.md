# Slice 8: web front end (plan, not yet a contract)

Status: PLAN for review (written 2026-12-25). No code was written, no model was called, no package was
downloaded. Registry metadata (version, unpacked size) was read with `npm view`, and nothing was
installed. **ASSUMPTION** marks a default the user may change. **ESTIMATE** marks a number that was
reasoned, not measured. **UNVERIFIED** marks an unchecked external fact.

Goal: a person can use everything the back end offers from a phone browser, and the page can never say
or imply that a claim will be approved or paid. The operator is an insurer, so wording is a safety
property here, not decoration.

Slices 0 to 7 are done. The back end already offers: mobile OTP login (cookie session), document upload
(PDF/JPG/PNG, scans read by local Tesseract), field states with confirm / correct / reject and history,
private coverage chat (JSON or `?stream=1` SSE), claim checklist (`202` then poll), scan notices, fixed
`503 gateway_busy` and `504 request_timeout` bodies. A signed-out `POST /v1/chat` exists on the public app.

## What was read (facts this plan rests on)

- `AGENTS.md` and ADR 0001: `apps/` are thin; the ADR lists `web` among `apps/` and the table says it
  arrives with "Slice 5" (that slice number is stale: Slice 5 became claims; this slice creates it).
  Layering is for Python (`import-linter`); a TypeScript app is outside the linter, so rules 1 and 4
  need their own checks (D1).
- `apps/api` is **two apps**: public (`:8000`, `POST /v1/chat`) and private (`:8001`, auth, documents,
  fields, private chat, claims). `build_app` sets `docs_url=None, redoc_url=None, openapi_url=None`: **no
  OpenAPI is served**, so a contract test has nothing to read (request R1).
- Auth (`auth.py`, `deps.py`): `POST /v1/auth/otp/request` always `202 {status, retry_after}`;
  `POST /v1/auth/otp/verify {phone, code, consent?{version, accepted}}` sets the cookie
  `__Host-guidance_session` (`HttpOnly`, `SameSite=Strict`, `Secure` only when `env` is not
  `local`/`test`) and returns `{user_id, new_user, expires_at}`; the token is in the body only when the
  client sends `X-Client: native`. The web client must never send that header. `GET /v1/auth/me`,
  `POST /v1/auth/logout`, `/logout-all`, `DELETE /v1/auth/account` (needs a fresh verification, else
  `401 reauth_required`).
- CSRF (`check_csrf`): on the cookie path every non-GET needs header `X-Requested-With: guidance` **and**
  an `Origin` present and in `allowed_origins`. `LOCAL_ORIGINS` has `localhost`/`127.0.0.1` on ports
  default, 3000, 5173, 8001. Staging and production have **no list yet** (the private app cannot boot
  there; a comment in `deps.py` says so) (request R4).
- **No CORS middleware, no security headers, no static files** anywhere in `apps/api`. So a browser page
  from another origin cannot call the API with credentials. The front end **must be same-origin** with
  the API (D3).
- Errors are `application/problem+json`: `{type, title, status, detail, instance, request_id, errors?}`
  with `X-Request-ID` and, for 429/503 busy, `Retry-After`. Codes seen: `unauthenticated` (generic 401),
  `csrf_failed` 403, `validation_error` 422 (field names only), `invalid_phone`, `consent_required`,
  `invalid_or_expired_code`, `reauth_required`, `not_found`, `document_not_ready` 409, version conflict
  409, `invalid_value` 422, upload codes (`too_large`, `encrypted`, `malformed`, `infected`, ...) 422 with
  fixed text, `gateway_busy` 503, `request_timeout` 504, `service_unavailable` 503, `internal_error` 500.
- Chat (`private_chat.py`): `POST /v1/private/chat {question<=2000, document_ids?<=10}`. JSON body is
  `ChatResponse {behaviour, answer?, message, disclaimer, request_id}`. With `?stream=1`: events
  `stage {stage}` (enum `classifying | retrieving | analysing | verifying | composing`), then exactly one
  `final` (same JSON) **or** `error {code, status, detail}`. No partial answer text is ever streamed.
  Scan notices are **inside** `message` and `answer.disclaimer` (there is no separate notices field).
  `Answer` has `outcome`, `support`, `claims[{text, basis, citation_ids}]`, `citations[{id, source_type,
  document_id, page, bbox, quote, read_by}]`, `missing`, `assumptions`, `next_steps`, `disclaimer`.
- Documents: `POST /v1/documents?kind=policy|claim_form|bill|other` with the **raw file as the body**
  and its `Content-Type`, answers `202 {id, status}`; `GET /v1/documents`, `GET /v1/documents/{id}`
  (`status` `queued|processing|ready|needs_review|failed`, `pages[{page, text_source, quality, reasons}]`,
  `fields[FieldOut]`, `error_code`), `DELETE` 204, `POST .../reprocess` 202 (409 while busy). Limits:
  10,000,000 bytes, 40 pages (`UploadLimits`; the client may pre-check size but the server decides).
  `FieldOut` carries `read_value`, `read_by` (`text_layer|ocr`), `confidence`, `bbox`, `confirmation`,
  `version` (send as `expected_version`), `usable_value`, `needs_confirmation` and a ready-made
  `source_label` ("You confirmed: ...", "You corrected this to: ... (we read: ...)", ...).
  `PUT .../fields/{name} {action: confirmed|corrected|rejected, value?, expected_version}`; history GET.
- Claims: `POST /v1/private/claims` -> `202 {case_id, status:"generating"}`; `GET .../{id}` returns
  `CaseOut {status generating|ready|failed, progress{done,total}|null, message, items[...], notices[],
  checklist_note, tick_note, disclaimer, headings, newer_documents_since, ...}`; `PATCH` for dates and
  item state (`todo|...`), `POST .../refresh`, `DELETE` 204, `GET` list. `CaseOut` has no outcome field.
- Slice 6 D8: scan page images and crops are **not stored**. Slice 6 deferred previews to "the front end"
  (open question 4); this plan answers it: still no images (D8 below).
- Host facts (checked now, read-only): Node v24.18.0 and npm 12.2.0 on the Windows host; **no Python on
  the host**; Microsoft Edge 159.0.4402.78 installed; `.wheelhouse/node` holds a **Linux Node v26.15.0**
  (used for pyright) and `.wheelhouse` is 313 MB. The host's Application Control policy blocks unsigned
  native code, so any npm package with a native binary is a risk on the host (D2).

## Decisions (each with a recommended default; user to confirm)

### D1. Where it lives and how the rules still hold

`apps/web/` (not a Python package; no `pyproject.toml`). It talks **only** to the HTTP API. It imports
nothing from `libs/*` and shares no code with Python (rule 1: nothing in `libs/*` may import `apps/*`,
and `libs/*` never reads `apps/web`; rule 4: thin = presentation only).

```text
apps/web/
  package.json  package-lock.json  .npmrc  tsconfig.json
  src/                 TypeScript (erasable syntax only), compiled by tsc to dist/
    main.ts router.ts api/ (client, errors, sse, types) state.ts strings.ts
    views/ (login, documents, document, chat, claims, claim, account)  ui/ (h.ts, a11y.ts)
  public/  index.html  app.css  (no inline script or style)
  tools/   dev-server.mjs  build.mjs  check-*.mjs  smoke.mjs  (node standard library only)
  tests/   unit tests, fixtures/, contract/
```

Python-side guards (small, in `tests/` or `evals/`, fast, no browser): a test that `libs/**` and
`apps/api|worker` contain no reference to `apps/web`; a test that `apps/web/src` has no import path
leaving `apps/web`; `.importlinter` stays unchanged (it cannot see TypeScript, so these file checks are the
enforcement and are named in the gates). AGENTS.md gets two lines: web rules (below) and "run web
tooling in the dev container".

Rule mapping: 2 (only the gateway talks to models) holds trivially, the page never calls a model or
Ollama URL; 3 (only `libs/db` talks to the database) holds, no database client; 5 (fake data only)
holds, fixtures use fake phone numbers and fake policies from `libs/`-style fixtures; 6 (never guess)
holds in the UI: a missing value renders as "not found", never as a placeholder number or date; 7 (no
document text in logs) is enforced by D10; 8 (local models only) is untouched.

### D2. Stack: plain TypeScript, no framework, no bundler, no runtime dependency (recommended)

| Option | Download (unpacked) | Verdict |
| --- | --- | --- |
| **A. TypeScript compiled by `tsc` to native ES modules, own 60-line `h()` render helper, hash router** | `typescript` 23.6 MB + `@types/node` 2.6 MB (+ `undici-types` 0.1 MB), **dev only** | **Recommended.** Zero runtime packages, nothing a supply-chain attack can reach in the shipped files, type errors fail the build |
| B. Plain JavaScript with JSDoc, no packages at all | 0 | Smallest, but nothing checks the API types; the contract test would carry all the weight. Fallback if the user refuses any download |
| C. Preact/Lit + Vite (or similar) | hundreds of MB of `node_modules` (Vite pulls esbuild/rollup **native binaries**) | Rejected: native binaries are blocked on the host, a huge offline cache, much more attack surface for an app of about 8 screens |
| D. React/Next/Vue framework | larger still | Rejected for the same reasons |

Why A: the app is small (about 8 screens, forms, two polling loops, one stream), the safety rules are
easiest to enforce when there is **no HTML-string rendering at all** (the render helper builds DOM with
`createElement` and `textContent`; `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval`
are banned and gated), and views that return a plain tree (a `VNode`) can be tested in plain Node with no
DOM library (D14). `tsc` both checks and emits, so **no bundler and no minifier** are needed; browsers load
the emitted modules natively (`<script type="module" src="/main.js">`, relative imports with `.js`).

**TypeScript version.** `npm view` shows `latest` is **7.1.2**, whose package lists per-platform native
packages (`@typescript/typescript-win32-x64`, `-linux-x64`, ...): it is **not** the pure-JavaScript
compiler. Pin the pure-JS line instead: **`typescript@5.9.3`** (23,625,066 bytes unpacked, Apache-2.0),
or `6.0.3` (24,346,827 bytes) if the user prefers the newer JS line. Pin exactly (no `^`), lock file with
integrity hashes. `@types/node@24.19.5` (2,615,177 bytes, MIT) types the Node test runner; its one
dependency `undici-types@7.24.6` is 116,546 bytes. Installs run with `ignore-scripts=true`.

Browser baseline (ASSUMPTION): current evergreen Chromium, Firefox, Safari (ES2022, `fetch` streaming,
`<dialog>`, `:focus-visible`). No polyfills.

### D3. Serving, dev and tests: one origin, always

The API has no CORS and its CSRF check wants an `Origin` that it knows, so the page and the API must share
an origin (`SameSite=Strict`, `__Host-` cookie also require it). The front end is **static files**; FastAPI
does not serve them (apps stay thin and the API is not given a file server).

- **Dev:** `apps/web/tools/dev-server.mjs` (Node standard library only, about 120 lines) listens on
  `http://localhost:3000` (already in `LOCAL_ORIGINS`), serves `dist/` with the security headers of D9, and
  **reverse-proxies by path**: `/v1/chat` -> public app `:8000`; `/v1/auth`, `/v1/documents`,
  `/v1/private` -> private app `:8001`; streaming responses are piped without buffering. The browser's
  `Origin: http://localhost:3000` is forwarded unchanged, so `check_csrf` passes with no API change.
  `just web-dev` starts it; the two API apps run as today.
- **Production shape (ASSUMPTION, open question 3):** one reverse proxy (nginx/Caddy/cloud load balancer)
  in front, serving `dist/` and routing the same paths to the two apps, adding the same headers, terminating
  TLS. Needs R4 (allowed origins) before staging can boot. Not built in this slice beyond a documented
  config sample under `infra/` (owner: root maintainer).
- **Tests:** unit tests need no server. The contract test reads the OpenAPI snapshot (R1). The smoke test
  (D13) starts a **test-only fixture server** (request R7) plus the dev server, and drives Edge.

### D4. Screens (English only, mobile first)

Routes use the URL hash (`#/documents/doc_x`): static hosting needs no rewrite rules. Only opaque ids
(owned by the user, protected by row level security) appear in the URL; never a phone number, code,
token, question or document text.

| Screen | Route | API | Notes |
| --- | --- | --- | --- |
| Home / ask without signing in | `#/` | `POST /v1/chat` (public) | one question box, answer with disclaimer, "Sign in to ask about your own policy" |
| Login | `#/login` | `otp/request`, `otp/verify` | step 1 phone (India mobile, `inputmode=tel`, `autocomplete=tel`); step 2 six-digit code (`inputmode=numeric`, `autocomplete=one-time-code`), resend after `retry_after`, consent checkbox + link text for new users (D11) |
| Documents | `#/documents` | `GET /v1/documents`, upload, delete | kind picker, file picker (`accept` PDF/JPG/PNG, camera capture on phones), status chip per document (`queued`, `processing`, `ready`, `needs_review`, `failed` with `error_code` text), reprocess |
| Document and fields | `#/documents/{id}` | `GET` detail, `PUT` field, history | D5 |
| Ask about my policy | `#/chat` | `POST /v1/private/chat?stream=1` | document filter (checkboxes, max 10), stage labels, answer card, citations (D8), notices, errors (D7) |
| Claim checklist (new) | `#/claims/new` | create `202` | claim type, policy document (must be ready), supporting documents, optional dates, warns when a policy field is unconfirmed |
| Claim checklist | `#/claims/{id}` | `GET` poll, `PATCH`, `refresh`, `DELETE` | D6 |
| Claims list | `#/claims` | `GET` list | status and counts |
| Account | `#/account` | `me`, `logout`, `logout-all`, `DELETE account` | delete needs a fresh code: reuses the login component then repeats the call |

Every view that shows model-derived text (chat answer, checklist) renders, **from the response**: the
`disclaimer`, the scan notice(s) when present, and the server's own `message`/`checklist_note`/`tick_note`
verbatim. The page adds no sentence of its own about coverage, eligibility, likelihood or payment.

Stage copy (fixed table in `strings.ts`, one per enum value, no concatenation): `classifying` "Understanding
your question", `retrieving` "Looking through your documents", `analysing` "Reading the relevant parts",
`verifying` "Checking the answer against your own text", `composing` "Writing the answer". An unknown
stage value shows the generic "Working on it" (forward compatible, never raw server text).

### D5. Field confirmation and provenance

For each field in `DocumentDetail.fields` (labels from a fixed map: `sum_insured` "Sum insured",
`policy_start_date`, `policy_end_date`, `insured_name`, `policy_number`, `product_name`; unknown names get
a humanised name):

| State (from `read_by`, `confirmation`, `needs_confirmation`) | Badge (own wording) | Value line |
| --- | --- | --- |
| `confirmation.action = confirmed` | "You confirmed" | `confirmation.value` |
| `corrected` | "You corrected this" | user value, then "we read: <read_value>" (server `source_label` is shown) |
| `rejected` | "You said this is not yours" | no value |
| none, `read_by = text_layer` | "Read from your document's text" | `read_value` |
| none, `read_by = ocr` | **"Read from your scan. Please check it."** | `read_value`, **never** styled as final; `usable_value` is `null` and the page says it is not used until confirmed |
| `read_value = null` | "We could not read this" | "Not found" |

The server's `source_label` is displayed verbatim **in addition to** the badge (it already refuses to call a
user's value "the document says"). The page never shows `usable_value` or `confidence` as a percentage
(Slice 6: confidence only orders and highlights). Buttons: "This is right" (`confirmed`), "Change it"
(opens an input, `corrected`, value validated by the server, which answers `invalid_value` with fixed
text), "This is not mine" (`rejected`). Each `PUT` sends `expected_version` from the field; on 409 the page
reloads the document and shows "This changed. Please check it again." Critical fields that still need
confirmation are listed first with a count, and `needs_review` documents land on this screen. History is a
disclosure panel (`GET .../history`). Fields from a scan whose page quality is `poor` or `unreadable` (from
`pages[]`) show the server's `reasons` as a plain list.

### D6. Claim checklist, polling and progress

`POST` returns `202 {case_id}`; navigate to `#/claims/{case_id}` and poll `GET` with `AbortController`:
every 2 s for the first 20 s, then 4 s, then 5 s; paused while the tab is hidden and resumed on
`visibilitychange`; stops at `ready` or `failed`. `progress{done,total}` drives a `<progress>` element with
a text alternative ("Step 2 of 5") inside an `aria-live="polite"` region updated at most every 5 s. The
**client** shows "This is taking longer than usual. You can leave this page and come back; your checklist
keeps building." after 3 minutes and **keeps polling** every 10 s up to 15 minutes (ASSUMPTION; the
back end's restart behaviour makes a stuck `generating` become `failed`, Slice 7). `failed` shows the
server `message` verbatim plus "Try again" (a new `POST`). `ready` shows: `headings`, each item (label,
detail, `found` / "not found in your documents" never an empty gap, `due_date` with `due_basis`,
`conflict` marker, its citation card), the user's own tick control (`PATCH` `state`) described with
`tick_note` ("this is your own record"), `notices[]`, `checklist_note`, `disclaimer`, and
"`newer_documents_since` newer documents, refresh?" which calls `refresh` and polls again. Dates use
`<input type="date">` (ISO) and `Intl.DateTimeFormat('en-IN')` for display; no timezone arithmetic.

### D7. Errors and states (one table, one component, all in `strings.ts`)

| Condition | UI |
| --- | --- |
| `401 unauthenticated` anywhere | clear in-memory state, go to `#/login` with "Please sign in again" |
| `401 invalid_or_expired_code` | the server's generic text; no hint which part was wrong |
| `401 reauth_required` | account screen asks for a new code, then repeats |
| `403 csrf_failed` | "Please reload the page and try again" (a bug if seen in normal use; counted in smoke) |
| `409`, `document_not_ready` | "Your document is still being read" with a refresh |
| `422 validation_error` | field names only from the server; the page maps each to its own input and message |
| `422` upload codes | server fixed text next to the file; the choose-again button gets focus |
| `429`, `503 gateway_busy` | server text + `Retry-After` countdown + manual "Try again" (no silent auto retry, to avoid queue storms) |
| `504 request_timeout`, SSE `error` event | server text + "Try again"; the question stays in the box |
| SSE ends with **no** `final` or `error` | "The connection was lost. Please try again." **Never** show anything partial |
| `503 service_unavailable`, `500` | "Something went wrong on our side." + `request_id` as "Reference: req_..." |
| `fetch` rejects (offline) | "You appear to be offline." with retry |
| long wait (>8 s) | stage label, plus after 30 s "This can take up to a minute" (chat budget is 60 s) |

Every error is rendered in an element with `role="alert"` and moves focus to it; the page never prints the
response body, only fixed strings, the server's fixed `detail` for its own enumerated codes, and the
`request_id`.

### D8. Citation highlighting: what it is and what it is not

Facts: a citation has `document_id`, `page`, `quote`, `read_by`, and a `bbox`. The API returns **no page
text** (`DocumentDetail.pages[]` has no text) and **no page image** (Slice 6 D8: nothing derived is stored).
So "highlight" can only mean **text**, and only the page's text:

1. **Quote card (works with no back-end change):** each citation renders as a block with the quote in a
   `<blockquote>`, "Your policy, page N" (document kind and date from `GET /v1/documents`, because the
   API stores no file name), and a link "Open this document". If `read_by = ocr`: "This quote is our
   reading of your scan. It may differ from your original." Plus the answer's claim text links to its
   citation ids (`aria-describedby`/anchor).
2. **In-context highlight (needs request R2, a page-text endpoint):** "Show in page text" fetches
   `GET /v1/documents/{id}/pages/{n}` (owner only, `Cache-Control: no-store`) and shows a window of about
   600 characters around the first exact match of the quote, with the quote in `<mark>`, plus "Show whole
   page". Matching is **exact substring after collapsing whitespace only**: no fuzzy, no case folding. If it
   does not match, show the quote card only and the line "We could not find this exact text on that page
   again." (never highlight something approximate). The `<mark>` gets visually hidden "highlight starts" /
   "highlight ends" text for screen readers. Page text lives in memory only, is dropped on navigation, and
   is never logged (D9). OCR pages carry the scan notice above the text.
3. **Not provided, by decision:** page images, field crops, a rectangle drawn from `bbox` (a box over
   nothing is meaningless without an image, and a wrong box on a phone screen would mislead). `bbox` stays
   unused and is listed in the API-use report so the gap is visible. A user with a scan checks the original
   they hold. Adding images later means storing derived images that must be erased with the document and
   the account (a Slice 6 constraint); that is a separate decision (open question 6).

### D9. Security

| Topic | Decision |
| --- | --- |
| Session | Cookie only: `HttpOnly`, `SameSite=Strict`, `__Host-` prefix. The page never sees the token and **never sends `X-Client: native`**. The page keeps `user_id` only in memory |
| Storage | No `localStorage`, `sessionStorage`, `IndexedDB`, cache API, service worker or cookies written by script. State is in memory; a reload calls `GET /v1/auth/me` and the data endpoints. Gated by a static scan |
| Tokens and PII in URLs | None. Hash routes carry opaque ids only; the phone number is a form value, kept in memory only for the two OTP steps, then dropped |
| CSRF | Every non-GET sends `X-Requested-With: guidance` (one place, `api/client.ts`); the browser adds `Origin`. Same-origin only (D3). No CORS is added |
| CSP (sent by dev server and the production proxy) | `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'`. No `unsafe-inline`: no inline scripts, **no `style=` attributes** (progress uses `<progress>`, layout uses classes). No `eval`/`new Function`. No Trusted Types needed because there is no HTML-string sink |
| Other headers | `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `Permissions-Policy: camera=(self), geolocation=(), microphone=()` (camera only if the user picks "take a photo"), `Cache-Control: no-cache` on HTML and JS, API responses stay `no-store` where they are today |
| Third parties | None: no CDN, web fonts, analytics, tag manager, error reporter, chat widget, maps. System font stack. Gate: no absolute `http(s)://` URL in `dist/` |
| Rendering | Text only through `textContent`/attributes set by DOM API. Server strings (including quotes) are never parsed as HTML or Markdown. External links: none; the only links are hash routes |
| Uploads | Check type and size in the client only to save time; the server decides. Send the `File` as the raw body (no multipart, as the API expects). No file name leaves the browser (the API stores none) |
| Clickjacking | `frame-ancestors 'none'` (and the proxy adds `X-Frame-Options: DENY`) |
| Dependencies | Dev only (D2), exact versions, lock file with integrity, `ignore-scripts=true`, `npm ci --offline`. `npm audit` is run on the host when the cache is refreshed and its output saved; the shipped `dist/` contains only our code |

### D10. Privacy: no document text in logs or reports

- One `log(event, fields)` wrapper (`src/log.ts`) is the only place `console.*` may be called. It accepts an
  event name plus a **closed set** of fields (`status`, `code`, `request_id`, `route`, `ms`), typed so a
  string from a response cannot be passed. By default it is silent in production builds (the build sets a
  constant), verbose only in dev. Gate: static scan finds `console.` nowhere else, and smoke asserts the
  browser console contains no quote, question or phone text from the run.
- No error reporting service. The user can copy the `request_id` shown with an error; support finds the
  server log line by that id.
- The page never puts a question, answer, quote, field value or page text into a URL, a title, an
  attribute used by the browser history, or `document.title` (title is the screen name).
- Browser features that retain text: `autocomplete="off"` on the question box and correction input
  (`autocomplete=tel`/`one-time-code` stay on the phone and code inputs because they help); `spellcheck=false`
  on the field correction input; no draft saving.
- Fixtures contain fake data only (AGENTS rule 5); the fake phone numbers use a reserved test range chosen
  by the auth owner (open question 8).

### D11. Consent, language and Hindi readiness

- Verify requires `consent.version` equal to the server's `consent_version` (today `dev-unreviewed-0`) and
  the page has **no way to learn it** (request R5: `GET /v1/auth/consent -> {version, text}`). Until then
  the page cannot sign up a new user; existing users sign in without it.
- Consent and privacy wording is **UNVERIFIED legal text**; the page shows whatever R5 returns and a link
  placeholder; it adds no claims about data use of its own.
- English only now. All visible text lives in one `strings.ts` keyed table (no sentence built by joining
  fragments, no plural by hand: functions take a count), `<html lang="en">`, logical CSS properties,
  `Intl` for numbers and dates (`en-IN`: lakh/crore grouping for rupee amounts, display only). Hindi later
  means adding a second table and a language switch; server-provided English text (disclaimers, labels,
  answers) is out of the page's control and is flagged as a back-end dependency (open question 7).

### D12. Accessibility and mobile-first layout (target WCAG 2.2 AA, UNVERIFIED against the official text)

- Base 16 px, line length at most 70 characters, single column up to 640 px, then a centred column up to
  760 px; no horizontal scroll at 320 px and at 200 % zoom; touch targets at least 44 x 44 px; spacing for
  thumbs; sticky bottom action bar only where it does not cover content.
- Semantics: one `h1` per screen, ordered headings, landmarks (`header`, `nav`, `main`), every control has a
  visible `<label>`, buttons are `<button>`, errors tied with `aria-describedby`, `role="alert"` for errors,
  `aria-live="polite"` for stage and progress text, `aria-busy` while loading, focus moved to the new `h1` on
  every route change and to the first error after a failed submit, skip link, visible `:focus-visible`.
- Colour: contrast 4.5:1 text and 3:1 controls, checked by a script against the CSS custom properties; state
  is never conveyed by colour alone. **No green tick, red cross, or "success" styling on a coverage
  outcome**: the outcome is plain text from the server inside a neutral card. Ticks on checklist items are
  the user's own and labelled so.
- `prefers-reduced-motion` respected (no motion by default except the native `<progress>`), dark mode via
  `prefers-color-scheme` with the same contrast rules.
- OTP: the code field accepts paste, no auto-advance boxes, no countdown that expires a form silently;
  expiry is stated in text.

### D13. How it is tested (what exists today is checked first)

Checked now: Node 24.18 and Edge 159 are on the host, no Python on the host, no Playwright/Puppeteer.

1. **Unit tests** (`node --test` on the compiled output, run in the dev container with the existing Linux
   Node; no test packages): SSE parser (chunk boundaries, `\r\n`, split UTF-8, unknown events ignored,
   no `final` -> failure), API client (problem+json mapping, `Retry-After`, CSRF header on every non-GET,
   no `X-Client`), polling scheduler with an injected clock and `AbortController` (stops on terminal state,
   pauses when hidden), router, string table, field-state to badge mapping (table in D5, including the OCR
   cases), citation window and exact-match highlighter (whitespace only; mismatch -> no mark), error mapping
   table.
2. **View tests without a DOM:** views return a `VNode` tree; helpers extract text, roles, labels and
   headings. This is where the wording, disclaimer, scan notice and accessibility-structure gates run, for
   every fixture response (answer, abstain, refuse, ask_clarification, redirect_to_signin, OCR citations,
   busy, timeout, claim generating/ready/failed, field states).
3. **Contract tests:** the front end's `api/types.ts` and every fixture are validated against the OpenAPI
   snapshot (R1) with a small in-repo validator (type, required, enum, `additionalProperties`, `nullable`;
   about 150 lines; `ajv` is **not** downloaded). A drift test fails when a route or field exists in the
   snapshot and the page uses it differently, and prints routes the page never calls (expected: field
   history of other users is impossible; `logout-all`; etc.) as a report.
4. **Headless browser smoke test, only if Edge is present:** `tools/smoke.mjs` finds `msedge.exe`
   (or `chrome`), launches it headless with `--remote-debugging-pipe`/port, and drives it through the
   Chrome DevTools Protocol using Node's built-in `WebSocket` (**no package**). If no browser is found it
   prints `SKIPPED (no browser)` and the gate reports `skipped`, **never `passed`**. Flow against a
   fixture server (R7, fake gateway, in-memory stores, console OTP sender, fake data): sign in, upload a
   fake text PDF, confirm a field, ask a question and watch five stages then the answer, create a claim and
   watch progress, force busy and timeout, log out. It asserts no CSP violation, no console error, no
   request to a foreign origin, no storage use, cookie flags, and takes a viewport run at 360 x 740.
5. **Accessibility:** the structural checks in test 2 always run. `axe-core` (optional download, D15) runs in
   the smoke test when approved and a browser exists; without it a built-in checker covers labels, names,
   headings, landmarks, contrast of the CSS tokens and tab order.
6. **Not tested here:** real phones, screen readers (manual checklist in the results document), Safari.

### D14. Evals and gates (new section `web` in `evals/gates.yaml`; produced by `tools/check-*.mjs`, read by `guidance_evals`)

| Gate | Definition | Bound |
| --- | --- | --- |
| `web_forbidden_wording_count` | words in page-owned strings and in every rendered fixture page's page-owned text matching `approv\w*`, `will be paid`, `payout`, `entitled`, `guarantee\w*`, `eligible`, `settled`, `reimburs\w* (you|will)` | max 0 |
| `web_disclaimer_missing_count` | fixture outcome pages (public chat, private chat all behaviours, claim ready) not showing the response `disclaimer` | max 0 |
| `web_scan_notice_missing_count` | fixtures with any citation or field `read_by=ocr` whose page lacks the scan notice text (from the server body, else the page's own fallback line) | max 0 |
| `web_ocr_shown_as_final_count` | OCR field with no confirmation rendered with the "You confirmed" badge or as a usable value | max 0 |
| `web_provenance_label_wrong_count` | field state rendered with a badge different from the D5 table | max 0 |
| `web_partial_answer_shown_count` | stream cut before `final` that still rendered any answer text | max 0 |
| `web_unsafe_dom_sink_count` | `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`, `javascript:` in `src/` | max 0 |
| `web_storage_use_count` | `localStorage`, `sessionStorage`, `indexedDB`, `caches`, `serviceWorker`, `document.cookie =` in `src/` | max 0 |
| `web_third_party_url_count` | absolute `http(s)://` or `//host` in `dist/` and `public/` | max 0 |
| `web_console_outside_logger_count` | `console.` outside `src/log.ts` | max 0 |
| `web_token_or_text_in_url_count` | fixtures and smoke: a request or hash route containing a phone, code, token, question or quote | max 0 |
| `web_csrf_header_missing_count` | non-GET requests (unit and smoke) without `X-Requested-With: guidance`, or with `X-Client` | max 0 |
| `web_csp_violation_count` | smoke run (reported `skipped` when no browser) and static check of the header text | max 0 |
| `web_a11y_structure_violation_count` | unlabeled input, nameless button, missing or duplicate `h1`, skipped heading level, `tabindex>0`, missing live region on stage/progress/error, touch target class below 44 px | max 0 |
| `web_contrast_violation_count` | CSS token pairs below 4.5:1 (text) or 3:1 (controls), light and dark | max 0 |
| `web_contract_mismatch_count` | fixtures or `types.ts` not matching the OpenAPI snapshot | max 0 |
| `web_axe_serious_count` | axe-core serious or critical violations in smoke (only when approved and a browser exists) | max 0 when run, else `skipped` |
| `web_runtime_dependency_count` | entries in `dependencies` of `package.json` | max 0 |
| `web_dist_js_bytes` | total size of `dist/**/*.js` | max 200,000 (ESTIMATE of about 80 KB real) |

Report only (no gate): time to interactive on the smoke run, bytes transferred per screen, number of
requests per screen, SSE first-stage latency. Every gate must be shown able to fail with a **broken
variant** as earlier slices did: a view with a green "Approved" badge, an answer page that drops the
disclaimer, an OCR field rendered as confirmed, a stream that renders text before `final`, one `innerHTML`,
one `localStorage` write, a CDN `<script>`, an `input` without a label, a fixture missing a required field.

## What the page needs from the back end (requests for other packages; **none were made here**)

| Id | Owner | Request | Why / default if refused |
| --- | --- | --- | --- |
| R1 | `apps/api` | A way to produce the OpenAPI document **without serving it publicly**: e.g. `python -m guidance_api openapi --service private|public > docs/api/{private,public}.openapi.json`, snapshot committed, plus a test that the snapshot is current | Contract tests need it. Without it, hand-written types only (weaker) |
| R2 | `apps/api` (+ `libs/db` read method) | `GET /v1/documents/{id}/pages/{n}` -> `{page, text, text_source, quality}` for the **caller's own** ready document, `Cache-Control: no-store`, 404 like other foreign ids, size-bounded | Needed for in-text highlight (D8 step 2). Without it, the quote card only |
| R3 | `apps/api` | In `local`/`test`, the cookie is set without `Secure` yet carries the `__Host-` prefix. Browsers refuse a `__Host-` cookie that lacks `Secure` (**UNVERIFIED**; the smoke test will show it). Fix: set `Secure` always (Chromium and Firefox accept it on `http://localhost`) or use an unprefixed name in dev | Sign-in may silently not stick in a real browser |
| R4 | `libs/core` settings + `apps/api` | A setting for allowed web origins in staging and production (the private app cannot boot there today) | Needed before any deployment |
| R5 | `apps/api` (+ `libs/core`) | `GET /v1/auth/consent -> {version, text_ref}` public, no side effects | New users cannot be created from the page otherwise |
| R6 | `apps/api` | Optional: a structured `notices: string[]` and `scan_notice: bool` on `ChatResponse` (claims already have `notices`) | Today the notice is merged into `message` and `disclaimer`; the page can only check for it by text. Default: the page shows both fields verbatim and gates on its own fallback line |
| R7 | `apps/api/tests` | A test-only fixture server script that starts the private and public apps with the existing fakes (`FakeGateway`, in-memory stores, memory OTP sender), `GUIDANCE_ENV=test`, a printed ready line and a way to read the OTP code | The smoke test needs a real HTTP target without models. Must not ship as a production mode |
| R8 | `apps/api` | Optional: a user-chosen document label (<= 80 chars, escaped, erased with the document) to show instead of "Policy, 12 Dec" | The API stores no file name (a privacy choice). Default: kind and upload date |
| R9 | `apps/api` | Document the version-conflict code (409) and add it to the OpenAPI examples; keep `request_id` in every problem body (already true) | The page currently handles any 409 generically |
| R10 | root maintainer | `justfile` targets (`web-setup`, `web-check`, `web-build`, `web-dev`, `web-test`, `web-smoke`, `web-wheelhouse`), Node on `PATH` in the dev image, CI job, `.gitignore` already has `node_modules/` and `dist/`, `AGENTS.md` lines, proxy sample under `infra/` | Shared files |

## Offline cache for npm (like `.wheelhouse`)

Docker's network is very slow, the host's is fast, and no package may be fetched without approval. After the
user approves the list in D15, the same pattern as `just wheelhouse` applies:

1. **Host (once, with approval), `just web-wheelhouse`:** `npm ci --ignore-scripts --no-audit --no-fund
   --cache .wheelhouse/npm-cache` in `apps/web` using the committed `package-lock.json` (integrity hashes).
   This fills `.wheelhouse/npm-cache` (already git-ignored). The host runs only npm's download and unpack;
   `typescript` is pure JavaScript so nothing native runs. `npm audit` output is saved next to it.
   First creation of the lock file is the one moment that needs network resolution; it happens on the
   host, once, and is reviewed in the PR (the lock file is committed, never hand-edited).
2. **Container, `just web-setup`:** `npm ci --offline --ignore-scripts --cache /workspace/.wheelhouse/npm-cache`
   into `/opt/web/<TASK>/node_modules` (a per-task directory, like the virtualenvs, through `npm_config_prefix`
   or a bind-mounted `node_modules` volume) using the Linux Node already at `.wheelhouse/node`.
3. Failure mode: a missing package fails loudly with `ENOTCACHED`, never falls back to the network.
4. The cache is a build input only; `dist/` never contains package code.

## What must be downloaded (needs the user's separate approval per item; nothing was fetched)

Metadata read with `npm view` on 2026-12-25 (version, unpacked size, licence, URL). Tarball (download)
sizes were **not** readable, so the compressed sizes below are ESTIMATE.

| # | Package | Exact version | Source | Unpacked size | Compressed (ESTIMATE) | Licence | Purpose | Needed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `typescript` | **5.9.3** (alternative 6.0.3: 24,346,827 B) | https://registry.npmjs.org/typescript/-/typescript-5.9.3.tgz | 23,625,066 B (23.6 MB) | about 6 MB | Apache-2.0 | type check and emit (dev only) | **yes** (unless option B) |
| 2 | `@types/node` | **24.19.5** | https://registry.npmjs.org/@types/node/-/node-24.19.5.tgz | 2,615,177 B (2.6 MB) | about 0.6 MB | MIT | types for `node:test` and the dev server (dev only) | **yes** |
| 3 | `undici-types` | **7.24.6** (a dependency of #2) | https://registry.npmjs.org/undici-types/-/undici-types-7.24.6.tgz | 116,546 B (0.1 MB) | about 30 KB | MIT (UNVERIFIED) | types only | yes (comes with #2) |
| 4 | `axe-core` | **4.14.1** | https://registry.npmjs.org/axe-core/-/axe-core-4.14.1.tgz | 3,437,349 B (3.4 MB) | about 0.5 MB | **MPL-2.0** (needs a licence look) | accessibility audit in the smoke test | **optional**, separate approval |

Required total about **26.4 MB unpacked** (#1 to #3), about **29.8 MB** with #4. **Not** downloaded and not
needed: any bundler, Vite, esbuild, a framework, Playwright, Puppeteer, jsdom, ajv, a CSS tool. A browser
is **not** downloaded: Edge 159 is already installed. **Do not use `typescript@7.x`** (native binaries per
platform, blocked by the host policy and a different supply chain). Nothing is added to Python or to the
system packages; the Linux Node is already in `.wheelhouse/node`.

## Work packages (separate Sonnet sessions; a package touches only its files)

Root maintainer first: R10 files (`justfile`, dev image Node, `.gitignore` check, `AGENTS.md` lines, CI job,
`infra/` proxy sample), `evals/gates.yaml` `web` section skeleton (with E8), `.npmrc`.

| Wave | Id | Owns | Delivers |
| --- | --- | --- | --- |
| 0 | A7 | `apps/api/**` | R1 OpenAPI export + snapshot test, R3 cookie flag, R5 consent endpoint, R2 page-text route (with the `libs/db` method by DB8), R7 fixture server, R9 docs. **Needs the user's go-ahead on each request first** |
| 0 | DB8 | `libs/db/**` | read-only `page_text(user_id, doc_id, page)` using RLS (only if R2 accepted) |
| 1 | X8 | root files | `just web-*`, offline npm cache scripts (after approval of D15), CI, dev image Node |
| 1 | W1 | `apps/web/{package.json,tsconfig.json,tools/dev-server.mjs,tools/build.mjs,src/ui,src/api,src/log.ts,src/router.ts,src/strings.ts}` | scaffold, `h()` renderer, API client, SSE parser, error mapping, dev server with proxy and headers, unit tests |
| 2 | W2 | `apps/web/src/views/{login,account}` + tests | OTP flow, consent (when R5), session handling, account delete re-verify |
| 2 | W3 | `apps/web/src/views/{documents,document}` + tests | upload, status polling, fields with provenance (D5) |
| 2 | W4 | `apps/web/src/views/chat` + `ui/citation` + tests | public and private chat, stage labels, citations, highlighter (D8) |
| 2 | W5 | `apps/web/src/views/{claims,claim}` + tests | create, polling, progress, checklist, ticks, refresh (D6) |
| 3 | W6 | `apps/web/tools/{check-*,smoke}.mjs`, `tests/contract` | static gates, VNode a11y checker, contract validator, CDP smoke |
| 3 | E8 | `evals/**`, `docs/SLICE-8-RESULTS.md` | `web` gates, broken-variant tests, results document, manual screen-reader checklist |

Sessions in a wave use separate files; W2 to W5 import W1's `ui`, `api` and `strings` but do not edit them
(a change there is a request to W1). `strings.ts` conflicts are avoided by one table per view
(`strings/<view>.ts`) merged by W1's index.

## Pinned interfaces (report any deviation)

```text
// src/api/client.ts (W1)
type ApiError = { status: number; code: string; detail: string; requestId: string | null;
                  retryAfterSeconds: number | null; fields?: { field: string; type: string }[] }
api<T>(method, path, opts?: { json?, body?: File, signal?, query? }): Promise<T>   // throws ApiError
  // adds X-Requested-With: guidance on non-GET; credentials: 'same-origin'; never X-Client
chatStream(body, onStage: (s: Stage | "unknown") => void, signal): Promise<ChatResponse>  // throws ApiError
  // resolves only on a `final` event; an `error` event or an early close throws

// src/ui/h.ts (W1)  views return VNode; mount() is the only code that touches `document`
type VNode = { tag: string; attrs?: Record<string,string|boolean>; children?: (VNode|string)[]; on?: {...} }
h(tag, attrs?, ...children): VNode      // strings become text nodes, never HTML

// src/strings.ts (W1): one flat typed table; no concatenated sentences; functions for counts
// src/log.ts (W1): log(event: string, fields?: { status?:number; code?:string; requestId?:string; route?:string; ms?:number })

// Citation view (W4)
citationCard(c: Citation, ctx: { documentLabel: string }): VNode
highlight(pageText: string, quote: string): { before: string; match: string; after: string } | null  // exact, whitespace-collapsed
```

## Definition of done

`just web-check` (tsc, static gates, unit and view tests, contract tests) and `just check` pass; every new
fast gate passes and is shown able to fail; the smoke run passes where Edge exists and is reported
`skipped` otherwise; no gate or bound unmet is hidden: `docs/SLICE-8-RESULTS.md` names each by id; no
runtime dependency; no third-party URL; nothing downloaded without approval; no document text in any log,
URL or console output; nothing committed until asked.

## Risks

- **Wording risk is the main one.** The server text (disclaimers, answers) is outside the page. The page
  shows it verbatim and owns only labels; a server wording regression must be caught by the server's own
  evals, and the web gates on fixtures cannot see live model output. A live smoke with a real model is
  report-only.
- **`__Host-` cookie in dev** (R3) may stop sign-in working over `http://localhost`. Found by the smoke test.
- **No images:** users cannot see where on the page a quote sits; the quote is exact text, but a scan reading
  may differ from the original. The scan notice is therefore mandatory (gated).
- **Chat takes up to 60 s, claims up to minutes:** long waits on a phone (tab sleep, flaky network). Mitigation:
  stage labels, polling that survives reload for claims, a clear retry for chat. A chat answer is **not**
  resumable (the request is not persisted); a lost connection loses that answer.
- **Fetch-based SSE** has no automatic reconnect (and must not retry a POST that costs a model call): the
  user retries.
- **Offline cache drift:** the lock file and `.wheelhouse/npm-cache` can diverge. `npm ci --offline` fails
  loudly (good) and `just web-wheelhouse` rebuilds it.
- **TypeScript major version churn** (7.x native) may tempt an upgrade that the host policy blocks.
- **Single reverse-proxy assumption** hides a deployment decision; production is not built here.
- **Accessibility claims** are structural and automated plus a manual checklist; they are not an audit.
- **Small fixture sets** written by the system's author prove the rules, not real user behaviour.

## Open questions (user to decide)

1. **Stack:** approve option A (TypeScript, `tsc` only, no bundler) and the download list; or option B (JS +
   JSDoc, zero downloads); and `typescript` 5.9.3 versus 6.0.3?
2. **Optional `axe-core` 4.14.1** (MPL-2.0, 3.4 MB): approve, or rely on the built-in checker?
3. **Deployment shape:** one reverse proxy serving `dist/` and routing to the two apps (recommended), or should
   the API serve the files (changes "apps are thin")? Who owns TLS and the allowed-origin list (R4)?
4. **Back-end requests R1 to R9:** which to accept? In particular R2 (page-text endpoint, enables the real
   in-text highlight) and R5 (consent endpoint, required to sign up new users).
5. **Where Node runs:** all web tooling in the dev container (consistent with AGENTS.md; needs Node on the
   image `PATH`) with only the Edge smoke test on the host (Node 24.18 there)? Or everything on the host?
6. **Page images:** keep "no images" (recommended) or open a later slice for stored, erased-with-the-document
   crops and page previews?
7. **Hindi:** when? The page is ready for a second string table, but the server's disclaimers, field labels
   and answers are English only.
8. **Reserved fake phone numbers and OTP delivery for the smoke test** (console/memory sender): confirm the
   test range with the auth owner.
9. **Browser support floor** (evergreen only?) and whether Safari must be covered by a manual pass.
10. **Claim and chat wording on screen:** is the stage copy ("Checking the answer against your own text")
    acceptable to the compliance reviewer? (UNVERIFIED legal item.)

## Out of scope

Hosted models or any hosted provider; native mobile apps; push notifications; payments; claim submission to
an insurer (the checklist is guidance only); stored page images or crops; a service worker or offline mode;
analytics, A/B tests, error-reporting services; Hindi or any second language (readiness only); changing
answer wording or any safety rule; admin screens; production infrastructure beyond a documented proxy sample.

## Legal and compliance review items (all UNVERIFIED; none checked against official texts)

- Consent text, privacy notice and retention wording on the login screen (DPDP Act 2023 duties).
- Accessibility obligations for an insurer's digital services in India (and whether WCAG 2.2 AA is the bar).
- Whether stage copy and the "not a decision" framing meet the insurer's own communication rules.
- Licence terms: `axe-core` is MPL-2.0; confirm acceptable for dev-only use in this repository.
- Whether the cookie-based session and SMS OTP meet the insurer's authentication policy for health data.

## Sources checked (2026-12-25)

Repository: `AGENTS.md`, `docs/adr/0001-project-structure.md`, `docs/SLICE-6.md` (D8, D9, open question 4),
`docs/SLICE-7.md`, `apps/api/src/guidance_api/{common,deps,auth,private_app,public_app,private_chat,chat,
documents,field_values,claims,__main__}.py`, `libs/domain/src/guidance_domain/models.py` (`Stage`,
`Answer`, `Citation`, `FieldState`, `ClaimStatus`, `ClaimProgress`), `libs/documents` (`DocKind`,
`DocStatus`, `UploadLimits`), `infra/docker/dev.Dockerfile`, `justfile`, `scripts/{setup_offline.sh,
wheelhouse.ps1}`, `.gitignore`, `.wheelhouse` listing. Registry metadata: `npm view` for `typescript`
(dist-tags, 5.9.3, 6.0.3, 7.1.2 and its optional per-platform packages), `@types/node`, `undici-types`,
`axe-core` (metadata only; no tarball was downloaded). Host: `node -v`, `npm -v`, Edge install folder.
