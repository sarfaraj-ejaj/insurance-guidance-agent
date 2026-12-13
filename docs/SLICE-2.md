# Slice 2: private documents (plan, not yet a contract)

Status: PLAN for review. Q-1 answered by the user on 2026-12-13: **the operator is an insurer.**
Consequences are listed under "Legal review items"; nothing here is legal advice and none of it
has been checked against official texts.

Goal: a signed-in user uploads their own policy or claim document; the system validates it,
extracts text (and fields it can read with confidence), stores it privately with row-level
security, and makes it searchable for that user only. No coverage reasoning yet (that is Slice 3).

```text
upload -> validate (type, size, pages) -> store blob -> job queued
worker: extract text (PDF text layer, OCR for scans) -> segment clauses -> mask identifiers in logs
        -> extract fields (EXTRACT model, JSON schema, null when unsure) -> embed -> private_passage
status: queued | processing | ready | needs_review | failed   (user can read status and delete)
```

## Ground rules (same as Slices 0 and 1, plus)

- Every private table has `owner_user_id` and forced RLS; the app role is never the owner (see `libs/db` tests).
- Unknown stays `None` ("cannot determine"); a field is filled only when the text supports it, with its source page and quote.
- No document text, filenames with personal data, extracted values or identifiers in logs or traces: ids, sizes, page counts, durations only.
- Fake documents only: generated synthetic policies (clearly fake names, numbers such as `FAKE-0001`), never real ones.
- Identity: Slice 4 builds real identity. Slice 2 uses a **stub identity dependency** in `apps/api` that is refused unless `GUIDANCE_ENV` is `local` or `test`, so no stub can reach production.
- The public chat path (Slice 1) must stay unable to read private tables; keep its tests green.

## Work packages

Wave 1 (parallel, disjoint files):

| Id | Owns | Delivers |
| --- | --- | --- |
| D1 | `libs/db/**` | migration `0003`: `document`, `document_version`, `ingest_job`, `private_passage` (all with `owner_user_id`, forced RLS, `embedding vector(1024)`, `tsv`); delete cascade; `PgDocumentStore`, `PgJobQueue` (`FOR UPDATE SKIP LOCKED`), `PgPrivatePassageStore`; cross-user isolation tests for every table and every verb, including jobs and passages |
| D2 | `libs/documents/**` | models and states; `validate_upload` (magic-byte type sniffing for PDF/PNG/JPEG, size and page limits, reject encrypted or malformed files); `BlobStore` Protocol with a local-directory implementation (content-addressed, no user-controlled paths); a pluggable `scan(bytes)` hook (default no-op, documented as a legal/security review item) |
| D3 | `libs/ingestion/**` | `extract_text` (text-layer PDF with a pure-Python library; OCR via Tesseract in the dev image for scans, behind an interface), `segment_clauses`, `extract_fields` (EXTRACT model through `guidance_llm`, JSON schema, per-field `value | None` + page + quote, verified verbatim against the text), a fake-policy generator for tests; no database imports |

Wave 2 (after wave 1):

| Id | Owns | Delivers |
| --- | --- | --- |
| W1 | `apps/worker/**` | worker loop claiming jobs, running D3 over D2 blobs, writing through D1 stores, retries with backoff, poison-job handling, graceful shutdown; no document text in logs |
| A1 | `apps/api/**` | private app routes: `POST /v1/documents`, `GET /v1/documents/{id}` (status), `GET /v1/documents`, `DELETE /v1/documents/{id}`; stub identity; 404 (never 403) for other users' ids; problem+json |

Wave 3:

| Id | Owns | Delivers |
| --- | --- | --- |
| E1 | `evals/**` | extraction eval over generated fake policies (field F1, null-correctness: wrong value is worse than null), isolation eval (user B can never see user A's passages through search), end-to-end run on the real stack; results doc |

Root maintainer (me): `justfile` recipes (`just worker`), Dockerfile (Tesseract), `.importlinter` (add `guidance_documents`, `guidance_ingestion`; `guidance_worker` above them; keep public path rule), compose changes if the worker needs a service.

## Decisions (approved by the user on 2026-12-13)

1. **Text-layer PDFs only for now.** Scans and images are accepted by validation but end as `needs_review` with error code `ocr_not_supported`; OCR (Tesseract) is a flagged follow-up.
2. **English only first;** Hindi later with its own eval set.
3. **Upload limits:** 10 MB (`10_000_000` bytes) and 40 pages.

## Pinned interfaces (wave 1 sessions build to these; report any deviation)

Shared vocabulary (strings, stored as text): status `queued | processing | ready | needs_review | failed`; kind `policy | claim_form | bill | other`; extracted field names (`FIELD_NAMES`): `policy_number`, `insured_name`, `product_name`, `policy_start_date`, `policy_end_date`, `sum_insured`. Error codes are short stable snake_case strings. No package imports another wave-1 package; plain dicts and dataclasses cross the boundaries and the worker adapts them.

**D1 `guidance_db` (migration `0003`)**, all tables have `owner_user_id text not null`, ENABLE and FORCE RLS with the same fail-closed `nullif(current_setting('app.current_user_id', true), '')` policy as `rls_probe`:

- `document(id text pk, owner_user_id, kind, content_type, size_bytes int, page_count int null, sha256, blob_key, status, error_code null, created_at, updated_at)`. No original filename column (it can hold personal data).
- `document_field(document_id fk cascade, owner_user_id, name, value null, page int null, quote null, primary key (document_id, name))`.
- `private_passage(id pk, document_id fk cascade, owner_user_id, page int null, heading null, text, embedding vector(1024), tsv generated english tsvector)` with GIN and HNSW indexes.
- `ingest_job(id pk, document_id fk cascade, owner_user_id, state `queued|running|done|failed`, attempts int, run_after timestamptz, error_code null, locked_by null, locked_at null, created_at)`. The worker cannot act as one user before it has claimed a job, so add a login role `guidance_worker` (NOBYPASSRLS, not owner) with an extra policy on `ingest_job` only that lets it see and claim all jobs; on every other private table it gets only the normal owner policy, used after `set_config('app.current_user_id', <job owner>)`. Document this deliberate exception and test that `guidance_worker` cannot read documents or passages without setting a user.
- Stores (sync engine, async methods via `asyncio.to_thread`, like `knowledge_store`): `PgDocumentStore`: `create(user_id, doc: dict)`, `get(user_id, doc_id) -> dict | None`, `list(user_id) -> list[dict]`, `set_status(user_id, doc_id, status, error_code=None)`, `delete(user_id, doc_id) -> bool` (cascades), `save_fields(user_id, doc_id, fields: list[dict])`, `get_fields(user_id, doc_id)`. `PgJobQueue`: `enqueue(user_id, doc_id) -> str`, `claim(worker_id) -> dict | None` (`FOR UPDATE SKIP LOCKED`, respects `run_after`), `complete(job_id)`, `fail(job_id, error_code, retry_at=None)`. `PgPrivatePassageStore`: `replace_document(user_id, doc_id, rows)`, `fulltext(user_id, query, limit)`, `vector(user_id, embedding, limit)`.
- Tests marked `db`: for EVERY table and verb, user A cannot see, update, delete or insert for user B; no user set sees nothing; cascade delete removes fields, passages, jobs; job claim never hands one job to two workers.

**D2 `guidance_documents`**: `DocStatus`, `DocKind` StrEnums; `UploadLimits(max_bytes=10_000_000, max_pages=40)`; `validate_upload(data: bytes, declared_content_type: str | None, limits: UploadLimits = UploadLimits()) -> ValidatedUpload(content_type, size_bytes, page_count, sha256)`; failures raise `UploadRejected(code)` (a `guidance_core` `ValidationError`) with codes `empty`, `too_large`, `unsupported_type`, `type_mismatch`, `too_many_pages`, `encrypted`, `malformed`. Type comes from magic bytes (PDF, PNG, JPEG), never from the filename or the declared type alone. `BlobStore` Protocol: `put(data: bytes) -> str` (key = fresh random 64-char hex, one blob per upload; changed after review: content-addressed keys would share one blob between users, and row-level security stops the app counting references across users, so deletion could not be done safely; the content hash is stored in `document.sha256` instead), `get(key) -> bytes`, `delete(key)`; `LocalBlobStore(root: Path)` with keys validated as hex so no path can escape. `scan(data) -> None` hook (default no-op, replaceable; raises `UploadRejected("infected")`). Dependencies: `pypdf` (pure Python) only, plus workspace `guidance-core`.

**D3 `guidance_ingestion`**: `extract_text(data: bytes, content_type: str) -> ExtractedDocument(pages: list[PageText(number, text)])`, raising `NoTextLayer` when a PDF has no usable text or the type is an image; `segment_clauses(doc) -> list[Clause(id, page, heading, text)]` (heading-aware, stable ids `p<page>.c<n>`); `async extract_fields(doc, gateway, ...) -> list[FieldResult(name, value, page, quote)]` for `FIELD_NAMES` through `guidance_llm` with a JSON schema; a value is kept only if its quote occurs verbatim on the stated page, otherwise it becomes `None`; invalid model output yields all-`None`, never a guess; `guidance_ingestion.testing.fake_policy_pdf(seed: int) -> bytes` builds a clearly fake text-layer policy PDF (names like `Test Person`, numbers like `FAKE-0001`) with `fpdf2` as a dev dependency. Imports only `guidance_llm`, `guidance_domain`, `guidance_core` and `pypdf`; no database, no documents package.

## Risks

- Extraction quality on layout-heavy tables is the main unknown; the eval measures it honestly, and low confidence routes to `needs_review`, not a guess.
- Model latency: extraction runs in the worker, not in the request path (upload returns immediately).
- 8 GB GPU: the worker runs one model at a time; tests use `FakeGateway`.

## Legal review items (insurer operator; to verify against official IRDAI and DPDP texts, none verified here)

- Retention and deletion of uploaded policy and claim documents versus record-keeping duties of an insurer.
- Where documents may be stored and processed (data localisation for policy and claim records, cloud and audit requirements); the local-only model setup avoids third-party model processing but storage location still needs review.
- Consent, notice and purpose limitation for processing a policyholder's documents and any family members' data inside them.
- Whether guidance output counts as a communication or advice subject to specific rules for insurers.
- Breach reporting duties and timelines.
- Scanning of uploads for malware, and logging of access to private documents (Slice 4 adds the audit log).
