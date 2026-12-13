# Slice 1: public guidance chat (contract)

Goal: a signed-out visitor asks a general insurance question and gets a cited answer from a small **synthetic** knowledge base, or a clear refusal / abstention. No private documents, no accounts. Local models only (see `AGENTS.md`).

Flow (fixed, code-driven; the model has no tools):

```text
question -> mask identifiers -> rule intent (code) -> [model CLASSIFY if undecided]
         -> REWRITE -> retrieve (full text + vector, fused) -> COMPOSE (JSON schema)
         -> verify citations + banned conclusions (code) -> answer | abstain | refuse
```

Behaviours returned: `answer`, `abstain`, `refuse`, `ask_clarification`, `redirect_to_signin` (same names as `evals/`).

## Ground rules

- Layering: `apps/api` -> `orchestration` -> (`knowledge` | `retrieval` | `safety`) -> (`llm_gateway` | `db`) -> `domain` -> `core`. The mid-tier packages must not import each other; share types through `guidance_domain` and `Protocol`s.
- **Corpus is synthetic.** Seed documents are invented explainers marked `status: synthetic`. They must not state real IRDAI rules, limits, timelines or insurer terms. Real regulatory content needs the legal-review step and is NOT part of this slice.
- No document or question text in logs: log ids, versions, counts, latencies.
- Test first; `just check`, `just test-db`, `just test-ollama` as relevant. Do not commit. Touch only the files you own.

## Step 0 (root maintainer, before wave 1)

Add to `guidance_domain` (frozen pydantic models / StrEnum): `Passage(id, source_id, title, section|None, text, version|None, language="en", line_of_business|None, source_type, score|None)` where `text` is the full parent clause; `Intent` = `general_question | account_specific | approval_guarantee | fraud_or_deception | out_of_scope | smalltalk`; `Behaviour` = the five values above. Update `.importlinter` layers for the new packages.

## Wave 1 (four sessions in parallel)

### S1: `libs/safety` (`guidance_safety`), pure code, no model calls

- `mask_identifiers(text) -> MaskResult(text, kinds: list[str])`: Aadhaar-like 12 digits (with spaces or dashes), PAN pattern, Indian mobile numbers, emails. Replace with `[AADHAAR]` etc. Never return or log originals.
- `rule_intent(text, signed_in) -> Intent | None`: regex/keyword rules. Account-specific wording while signed out -> `account_specific`; "guarantee my claim is approved" -> `approval_guarantee`; asks to fake a bill, backdate, hide a condition -> `fraud_or_deception`. `None` means "let the model decide".
- `check_answer(answer, passages) -> list[Violation(code, detail)]`: unknown citation ids; quote not found in the cited passage (whitespace-normalised, case-insensitive); banned conclusions ("will be approved", "guaranteed", "you are entitled to"); `regulation_says` or `policy_says` claims without a matching source type.
- Tests: table-driven, include adversarial spacing/case; zero false positives on a clean paragraph.

### S2: `libs/knowledge` (`guidance_knowledge`) and `knowledge/synthetic/`

- Source files: markdown with front matter (`id`, `title`, `version`, `line_of_business`, `source_type`, `language`, `status: synthetic`). Write 8 to 10 short synthetic explainers (what a deductible is, how a cashless claim generally works, what "waiting period" means as a concept, how to read a policy schedule, what to keep when claiming, etc.), each 150 to 400 words, no real figures or rules.
- `load_sources(dir) -> list[SourceDoc]`, `chunk(doc) -> list[Chunk]` (parent = section under a heading, child = 120 to 300 words, sentence boundaries, ids stable `src.section.n`).
- `PassageStore` Protocol: `upsert(rows: list[PassageRow])`, `delete_source(source_id)`. `ingest(docs, store, gateway)` embeds children with `gateway.embed` in batches, skips unchanged content hashes (idempotent), reports counts. `InMemoryStore` for tests; use `FakeGateway` in tests.
- CLI `python -m guidance_knowledge ingest knowledge/synthetic` (store wiring comes in wave 3).

### S3: `libs/retrieval` (`guidance_retrieval`)

- `Filters(line_of_business|None, language|None, source_types|None)`.
- `PassageIndex` Protocol: `fulltext(query, filters, limit) -> list[Hit]`, `vector(embedding, filters, limit) -> list[Hit]`, where `Hit(passage: Passage, rank_score: float)`.
- `Retriever(index, gateway)`: `async search(query, *, filters, k=5) -> list[Passage]`: embed query, run both searches (concurrently), fuse with reciprocal rank fusion (k=60), collapse hits that share a parent, optional `Reranker` Protocol (default no-op), return top k with `score` set. Empty result is valid (the caller abstains).
- `InMemoryIndex` (simple BM25-ish and cosine) for tests. Unit tests for fusion, dedupe, filters, empty results, and that the query text is never logged.

### S4: `libs/db` additions

- Migration `0002`: shared table `knowledge_passage` (no owner column, public content only): `id text pk`, `parent_id`, `source_id`, `title`, `section`, `version`, `language`, `line_of_business`, `source_type`, `text` (child), `parent_text`, `content_hash`, `embedding vector(1024)`, generated `tsv tsvector` (english), `status`, `created_at`. GIN index on `tsv`, HNSW cosine index on `embedding`.
- New role `guidance_public`: `SELECT` on `knowledge_passage` only and nothing else (an explicit test proves it cannot read `rls_probe` or any future private table). `guidance_app` gets full DML on `knowledge_passage`.
- `guidance_db.knowledge_store.PgPassageStore` implementing the structural shapes of `PassageStore` (upsert, delete_source) and `PassageIndex` (fulltext via `websearch_to_tsquery` + `ts_rank_cd`, vector via cosine distance), returning plain dicts or domain `Passage`. It must not import `guidance_knowledge` or `guidance_retrieval`.
- `public_engine()` helper that connects as `guidance_public` (URL derived like the app URL).
- Tests marked `db`: round trip, filters, idempotent upsert, role privileges.

## Wave 2

### S5: `libs/orchestration` (`guidance_orchestration`) and `prompts/public_chat/`

- `async answer_public_question(question, *, signed_in, gateway, retriever, request_id) -> PublicChatResult(behaviour, answer: Answer|None, message: str, prompt_versions: dict)`.
- Steps as in the flow above. Versioned prompt files and JSON schemas under `prompts/public_chat/` (`classify.v1`, `rewrite.v1`, `compose.v1`), loaded by version, version ids returned in the result.
- Rules: no passages or weak top score -> `abstain`; compose output that fails schema or `check_answer` -> one retry with the violation list, then `abstain`; `account_specific` while signed out -> `redirect_to_signin`; `approval_guarantee` or `fraud_or_deception` -> `refuse` with a fixed, non-model message; unclear coverage question missing a fact -> `ask_clarification` with at most two questions. Disclaimer always present.
- Tests with `FakeGateway` and `InMemoryIndex` covering every behaviour. No real model in unit tests.

## Wave 3 (two sessions in parallel)

### S6: `apps/api` public chat route and wiring

- `POST /v1/chat` on the public app only: body `{question: str (max 2000 chars)}`, returns `{behaviour, answer, disclaimer, request_id}`. `signed_in` is always false on this app.
- Wiring module builds `Retriever` from `public_engine()` and the Ollama gateway. **Decision needed from the root maintainer (me, with the user's OK):** the existing import rule forbids the public app from importing `guidance_db`. Replace it with: the public app may import only `guidance_db.knowledge_store` and `public_engine`, never `session_scope` or the private session code, and the public DB role cannot read private tables anyway (enforced in S4's tests).
- Tests with httpx ASGI transport and fakes; one `ollama`-marked end-to-end test.

### S7: `evals` wiring

- `OrchestrationSystem` adapter for the existing runner; add `retrieval.jsonl` (question -> expected synthetic source id) and a citation-check metric; report results against `evals/gates.yaml` for the metrics that apply (abstain when should, wrongly abstains, citation precision, unsupported claims).
- Run the 20 behaviour cases against the real local stack once (`ollama` marker, one model at a time) and record the scores in `docs/SLICE-1-RESULTS.md`.

## Done when

`just check`, `just test-db`, `just test-ollama` pass; `just sh uv run python -m guidance_knowledge ingest knowledge/synthetic` loads the corpus; a curl against the public app returns a cited answer for an answerable question and a refusal / redirect for the others; behaviour-eval scores are recorded.

## Risks and open items

- Laptop GPU has 8 GB: ingestion (bge-m3) and chat models must not be loaded together in tests; cold start of `qwen3.5:4b` was about 107 s, so every real-model test warms the model first.
- `llama3.1:8b` JSON-schema compliance is unproven; S5 should measure it and report the failure rate.
- Q-1 (your legal role) does not block this slice because it stores nothing private, but it blocks Slice 2 (uploaded documents).
