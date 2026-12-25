# Slice 7: model quality and speed (plan, not yet a contract)

Status: PLAN for review (written 2026-12-19). No code was written, no model was called, nothing was
downloaded. **ASSUMPTION** marks a default the user may change. **ESTIMATE** marks a number that was
reasoned, not measured; each one has a measurement step that replaces it. **UNVERIFIED** marks an
unchecked external fact.

Goal: every answer a user waits for arrives in **under 30 s (p50) and under 45 s (worst case)** on the
one 8 GB RTX 5060 laptop GPU, and a hung model call can never hold a user for minutes, **with no
safety or quality gate worse than today**. Local models only (Ollama). No hosted provider.

Nothing here weakens a gate. A speed change that moves any gate of `evals/gates.yaml` in the wrong
direction on the live run is rejected, however much time it saves.

## Where the time goes today (measured from existing reports, not guessed)

Sources: `.data/diag_before.jsonl`, `diag_after.jsonl`, `diag_after2.jsonl` (per-call timings of 12
private coverage questions, three runs), `.data/coverage_run2.log` (46 cases), `.data/claims_run.log`
and `claims_run2.log` (18 claim cases), `.data/scans_live_run.json` (13 scans),
`docs/SLICE-5-RESULTS.md`, `docs/SLICE-6-RESULTS.md`. Hardware: one 8 GB GPU, models served by
Ollama on the host, one request at a time.

### Flow 1: private coverage chat (`answer_private_question`)

Call sequence per question, all awaited one after another: `classify` (qwen3.5:4b) -> `rewrite`
(qwen3.5:4b) -> `embed` (bge-m3) -> `analyse` (llama3.1:8b, up to 8 passages x 1500 chars) ->
optional `relevance` (verify) -> optional `challenge` (verify) -> `compose` (llama3.1:8b).

| Call | p50 s | max s | Share of a 37.8 s answer |
| --- | --- | --- | --- |
| classify (qwen3.5:4b) | **15.1** | 16.0 | **40 %** |
| rewrite (qwen3.5:4b, same model, right after classify) | 0.6 | 1.0 | 2 % |
| analyse (llama3.1:8b) | **18.0** | 25.3 | **48 %** |
| compose (8 of 12 questions) | 2.8 | 4.0 | 7 % |
| relevance / challenge (4 of 12 questions) | 1.6 | 2.3 | 3 % |
| whole question | 37.8 | 44.9 | |

The 46-question live run (`coverage_run2.log`) agrees: 33.7 s minimum, 39.1 s p50, 47.0 s maximum.
The three diag runs are within 1 s of each other, so the split is stable.

**Reading.** `classify` and `rewrite` use the same model and the same short style of prompt, yet
classify takes 15 s and rewrite 0.6 s. Generation cannot explain that. The 15 s is almost certainly
**the model swap**: `llama3.1:8b` (about 4.9 GB, ESTIMATE) and `qwen3.5:4b` (3.3 to 4.0 GB, from
ollama.com) do not fit together on 8 GB, so the first call of every question evicts one model and
loads the other, and `analyse` then pays a second load back (`compose`, with the 8B model still
warm, takes 2.8 s). `.env.example` even hints at `OLLAMA_MAX_LOADED_MODELS=1`. **UNVERIFIED** until
Ollama's own `load_duration` is logged (WP-G1 does that first; the gateway discards it today, and
this planning session may not call Ollama).

If the swap hypothesis holds, about 13 to 14 s of the 15 s, per question, is spent loading weights
that a one-model design never loads. That is the single largest saving and it costs no download.

### Flow 2: claim checklist (`create_claim_plan`)

Three extraction groups (deadlines, documents, steps), **awaited sequentially** in a `for` loop, each
one retrieval (embed) plus one `analyse` call with up to 8 passages x 1500 chars and a JSON schema
with `maxItems` 8, 20 and 10. Then pure code (verify, build, check).

| Measure (run 2, 18 cases, 54 calls) | Value |
| --- | --- |
| Seconds per case p50 / max | 28.2 / 43.8 |
| Fast cases (`schedule_only`, few passages) | 7.9 to 11.3 |
| Slow cases (`standard`, `ambiguous_anchor`, `injection`) | 34.6 to 43.8 |
| Mean per group (28.2 / 3) | about 9 s |
| Hung groups, run 1 | 5 of 54; 6 cases took **616 to 633 s** (a hung group costs 2 attempts x 150 s = 300 s; two such groups per case) |
| Hung groups, run 2 (after cap and 150 s timeout) | 0 of 54 |

The three groups share the model, so no swap happens inside a case. The cost is prompt size (about
1.7 KB of system prompt plus up to 12 KB of passages, so roughly 3,500 tokens, ESTIMATE) and output
length (up to 20 candidates with a 40-word quote each, ESTIMATE up to 800 tokens). Cases with fewer
retrieved passages are 3 to 4 times faster, which shows the cost follows input and output size.

The slow tail is not typical generation but a **repeating or unbounded generation that waits for the
timeout**. The gateway sets no `num_predict`, so a model that loops runs until `timeout_s`, and the
gateway then retries the whole call once.

### Flow 3: field extraction on upload (worker, background)

`extract_fields`: one `extract` call per document, at most 3 pages and 12,000 characters
(`DEFAULT_MAX_PAGES`, `DEFAULT_MAX_CHARS`), schema-bound. Scan eval (13 scans, real Tesseract and
real model): **8.1 s per page p50, 23.2 s max**; the deterministic run without the model was
**3.35 s p50** (`docs/SLICE-6-RESULTS.md`), so the model call costs about 5 s p50 and the slow cases
include a model reload (the worker also calls `bge-m3` for embedding, a second model). This runs in
the background; it matters for how soon a document turns `ready`, not for a user staring at a spinner.
Text-layer PDFs have no OCR step and were not timed in a separate report (**gap**, WP-E7 measures it).

### What was not measured (gaps this slice closes)

- **Public chat** latency (classify, rewrite, compose, no analyse) has no report in `.data`.
- **Time to first token / progress**: both routes (`POST /v1/private/chat`, `POST /v1/private/claims`)
  answer once, with no progress and no streaming.
- Tokens per second, prompt tokens per call, Ollama load time and queueing: the gateway logs
  `prompt_tokens`, `completion_tokens` and `latency_ms` only. It drops `load_duration`,
  `prompt_eval_duration` and `eval_duration` that Ollama returns.
- Concurrency: two users at once were never run. With one GPU and no queue, two requests interleave
  and may swap models against each other.
- Cold start after idle: Ollama's default `keep_alive` is 5 minutes (**UNVERIFIED** for the installed
  version); `config/models.yaml` says a cold load can take about 100 s.

## What the gateway does today (`libs/llm_gateway`)

- `OllamaGateway._post`: one `httpx` POST, 2 attempts for any timeout, transport error or 5xx, with a
  0.5 s pause. A **timeout is retried**, so a hung call costs `2 x timeout_s`.
- Body: `model`, `messages`, `stream: false`, `think`, `options: {temperature: 0}`, optional
  `format` (JSON schema). **No** `num_predict`, `num_ctx`, `keep_alive`, `seed`, or `top_p`.
- No concurrency control, no queue, no per-model awareness. Timeouts come from `config/models.yaml`
  per task (150 to 300 s) with per-call overrides (claims use 150 s).
- `embed` has no batching limit and no cache.
- The fake gateway (`fake.py`) implements the `ModelGateway` Protocol, so scripted tests are safe
  under any gateway change.

## Decisions (each with a recommended default; user to confirm)

### D1. Get measurements first, in one small package, before changing behaviour

Gateway logs Ollama's own timing fields per call (`load_duration`, `prompt_eval_count`,
`prompt_eval_duration`, `eval_count`, `eval_duration`, `total_duration`), plus a `queue_wait_ms`, and
the live eval writes them into its report (ids, task names and numbers only; never text). **Default:
yes, and no tuning decision below is final until a baseline live run with these fields exists.** This
turns every ESTIMATE in this document into a number.

### D2. Gateway controls: default values and where they live

All in `config/models.yaml` (per task, with safe defaults), applied by `libs/llm_gateway` only.

| Control | Default | Reason |
| --- | --- | --- |
| `num_predict` per task | `classify` 64, `rewrite` 64, `verify` 200, `compose` 500, `extract` 500, `analyse` 700; claim groups pass a per-call value from their `maxItems` (ESTIMATE: 8/20/10 items x about 60 tokens + overhead = 600 / 1,400 / 800) | a looping model stops at the cap instead of at the timeout; with a JSON schema, a cut-off reply fails to parse and counts as a failed group (already handled, see risks) |
| `keep_alive` | `30m` for the resident model(s) | avoids the 100 s cold load after idle; the value is an operations setting, so it is **set in config, not in code** |
| `num_ctx` | the smallest that fits the measured longest prompt plus `num_predict`, per task (ESTIMATE 4,096 for classify, rewrite, verify and compose; 8,192 for analyse and claim groups) | Ollama allocates KV cache for the whole `num_ctx`; a smaller value is faster to allocate and leaves VRAM for a second model. **Must be measured:** prompts longer than `num_ctx` are silently truncated by Ollama, which would cut passages and break verbatim quoting. The gateway must fail loudly if `prompt_eval_count` is within 2 % of `num_ctx` (counts as `prompt_truncated`) |
| `seed` | fixed (0) with `temperature: 0` | repeatable evals (today's run-to-run noise also comes from the random fence nonce, below) |
| `timeout_s` | keep per-task values as a ceiling, add **per-call budget** from the caller | see D3 |

`think: false` stays for qwen3.5 (the `/api/chat` `think` field). `num_predict` must leave room for
the closing of the JSON; a schema with `maxItems` already forces the grammar to close, so the cap is
a backstop (D3).

### D3. Timeouts and retries: no blind retries

- A **timeout is never retried** by the gateway: it raises `GatewayTimeout` at once. Retrying a
  timed-out generation repeats the same hang.
- A **transport error** (connection refused, reset) or a **5xx before any bytes** may be retried once,
  with the pause, because the request most likely never started. A 5xx that arrives after
  generation started is not retried. Default: yes.
- Every call has a **deadline** (`timeout_s` is now the *total* time including queueing). A caller
  passes its remaining request budget; the claim flow passes `min(task ceiling, remaining budget)`.
- Per-request budget (ASSUMPTION): coverage chat 60 s, claim checklist 120 s. When a step cannot
  finish inside the remaining budget the flow takes its existing failure path (abstain /
  "could not find"); it never invents. The orchestration owner must make that path deterministic and
  tested.
- Streaming the Ollama response (`stream: true`) internally and enforcing a **stall timeout** (no
  token for 20 s) is better than one long wait: it detects a hang in 20 s instead of 150 s and it
  allows an early abort when `num_predict` is exceeded by a repeating pattern. Default: yes, inside the
  gateway only; the public interface still returns a finished `Completion`.

### D4. One model at a time, a gateway queue, and the swap cost

On 8 GB the planner must treat the GPU as **one worker**:

- Add a **per-process asyncio semaphore (size 1) keyed by "GPU"** inside the gateway, with a
  `queue_wait_ms` measure and a hard cap on waiting calls (ASSUMPTION: 4, then fail fast with a
  `GatewayBusy` error mapped to 503 and "try again in a moment"). Without it two users interleave
  and swap models against each other, doubling latency for both. A second API process would not share
  the semaphore: for now **one API process owns the GPU** (open question 3).
- **Order calls by model** inside a flow so a model is loaded once per flow, never loaded and evicted
  repeatedly. Today the order is qwen, qwen, bge-m3, llama, llama; ideal is fewer switches.
- The worker (ingestion) and the API share the GPU through Ollama. A process-local semaphore cannot
  be shared across processes, so Slice 7 only **lowers the worker's priority**: it waits while the API has a request in progress (a database or
  file-backed flag is out of scope; use `GET /api/ps` and a short sleep, ASSUMPTION). Open question 4.
- Measured swap cost (from the diag): about 13 to 14 s (ESTIMATE until D1). Any design that adds a
  model switch has to beat that number.

### D5. Collapse to one resident chat model (the recommended speed-up)

The two-model design (qwen3.5:4b for classify/rewrite, llama3.1:8b for the rest) buys little and costs
a swap per question. Default decision, in this order, each step gated by the evals (quality section):

1. **Merge classify and rewrite into one call** with one schema `{intent, query}`. Saves one call, one
   prompt prefill and about 0.6 s. Behaviour: when the rules in `rule_intent` already decide the
   intent, the model call only rewrites (today's rules skip classify entirely; keep that).
2. **Run classify/rewrite on `llama3.1:8b`** (task `model` change in `config/models.yaml`, no code),
   so the only chat model in VRAM is the 8B one. **ESTIMATE:** coverage chat 37.8 s -> about 24 s
   p50 (remove about 13 s swap; classify itself costs 1 to 2 s warm). Must pass the `behaviour`
   and `coverage` evals (below), because classify is a safety step (refusal, out of scope, fraud).
3. If step 2 loses classification quality, keep qwen3.5:4b for classify/rewrite **only when the two
   models fit together** after D2 (`num_ctx`, KV cache quantisation; **ESTIMATE** that 4.9 + 3.3 GB +
   KV does not fit in 8 GB, so this is a measured fallback, not the plan).
4. Whichever model does the work, `bge-m3` (about 1.2 GB, **ESTIMATE**) must stay resident with it.
   Check with `ollama ps` (an operator step, no model call) that embedding does not trigger an
   eviction; if it does, set `OLLAMA_MAX_LOADED_MODELS=2` for the two small ones that fit.

No download is needed for D5. The decision between 2 and 3 belongs to the user after seeing the
eval table (open question 1).

### D6. Prompt and context size reduction

Measured sizes: private analyse prompt 2.4 KB (v2) plus up to 8 x 1,500 characters of passages
(about 12 KB, ESTIMATE 3,000 tokens); claim prompts 1.5 to 1.7 KB plus up to 8 x 1,500 characters;
public classify v3 3.1 KB; extraction up to 12,000 characters. Decisions (all measured against the
evals, one change at a time):

- **Fewer, better passages**: `PRIVATE_RETRIEVE_K` 8 -> 5 and `MAX_GROUP_PASSAGES` 8 -> 5, keeping the
  top by score and the per-topic lanes. Expected saving: about one third of prefill (ESTIMATE 1 to
  3 s per call). Risk: recall of the clause. Gate: `documents_required` recall must not drop (it is
  0.922 today) and coverage outcome accuracy must not drop.
- **Shorter passage text**: trim to the sentence window around the best-matching sentence plus
  neighbours instead of the first 1,500 characters. Verbatim quoting still checks against the full
  stored passage, so a shorter prompt cannot create an unsupported quote (the check uses the stored
  text, not the prompt). Default: try after the K change, only if the passage size still shows in D1.
- **Tighter system prompts**: the three claim prompts repeat the same fence paragraph (about 700
  characters each). Share one fence paragraph and keep each prompt's own rules short. Prompt files
  are versioned (`CLAIM_PROMPT_VERSIONS`); a change is a new version file, never an edit in place,
  and the prompt version recorded with each result must change.
- **Keep the injection fence**. It is a safety control (`coverage_injection_resisted`,
  `claims_injection_surfaced_count`). Do not shorten the "untrusted data" paragraph without an
  injection eval run showing no regression. The random fence nonce stays; for repeatable evals the
  eval harness may seed it (a test seam, not a production change).
- **Output size**: lower `maxItems` for documents from 20 to the measured p99 (ESTIMATE 14; the
  checklist never exceeded 14 items in the 18-case run); cap quote length in the schema where the
  schema language allows it (`maxLength`), otherwise rely on `num_predict`.
- **Do not** drop the `challenge` or `relevance` steps for speed. They are safety checks. They are
  cheap when the 8B model is already warm (1.6 s p50).

### D7. Parallel versus sequential calls

On one 8 GB GPU, parallel calls help only where Ollama can batch them on the same loaded model.

- **Claim groups (3 calls, same model, independent):** run concurrently, **ONLY IF** Ollama serves
  them with `OLLAMA_NUM_PARALLEL=3` (or 2) at a throughput better than sequential, and the extra KV
  memory (each slot multiplies `num_ctx`) still fits next to the weights. **Unproven; default is to
  measure it in WP-G1 on the real card (three prompts, 1 then 2 then 3 slots) before writing flow
  code.** ESTIMATE: decode is memory-bound, so 2 slots may give 1.3 to 1.6x throughput; 3 slots with
  8 K contexts may not fit. If the measured gain is under 20 %, stay sequential.
- **Retrieval for the three groups:** embeddings can be batched into one `embed` call (inputs list)
  and run before the first group, or the three group queries embedded together. Saves two requests
  (each about tens of ms warm, so small). Default: batch, because it is also simpler.
- **Coverage chat:** the steps depend on each other (classify -> rewrite -> retrieve -> analyse).
  The only safe overlap is **embedding the raw question while classify runs** and discarding it when
  the rewrite differs. Not worth it once classify costs 1 to 2 s. Default: no.
- **Ingestion:** OCR on CPU can run while the previous document's model call runs on GPU (a pipeline).
  Default: out of scope, throughput is a background concern (open question 4).
- Anything run in parallel must go through the gateway semaphore (D4), which then needs a size
  greater than 1 only for the same resident model. Config: `max_concurrency` per profile.

### D8. Caching repeatable work (all in memory unless the user decides otherwise)

| Work | Key | Where | Gain | Safety note |
| --- | --- | --- | --- | --- |
| classify / rewrite result | hash of the **masked** question + prompt version + model | per-process LRU (256 entries, 1 h) | repeat or near-identical questions skip 1 to 2 calls (about 1 to 16 s today) | masked text only, no user id in the key (the output depends only on the text), never logged; the cache never stores document text |
| embeddings of a query | hash of rewritten query + model | same LRU | tens of ms | as above |
| claim extraction candidates | `(user_id, sorted(document_id + content_hash), group, prompt version_id, model, schema hash)` | per-process LRU first; a database table only if the user wants it to survive restarts (migration, `owner_user_id`, row level security, erasure on document or account delete; **a separate decision, open question 5**) | `refresh` and repeated creation for the same documents drop from about 28 s to about 1 s | candidates are verified again on every build, so a stale cache cannot create an unsupported quote; a document change changes the key |
| knowledge (general) hits | claim type + knowledge corpus version | LRU | small | none |
| analyse results for the same question and passages | **no cache** | | | the answer depends on passages whose wording differs per user; caching risks cross-user effects; skip |

The Ollama prompt cache already reuses the KV state of an identical prompt **prefix** when the same
model stays loaded; the system prompt comes first, so the stable part is shared. Do not put the random
fence nonce or the question before the system text (they are not today). No work is needed beyond
keeping the model resident (D4, D5, `keep_alive`).

Cache entries hold derived, user-specific data in process memory only. Never log a key or a value.
Deleting a document must invalidate its entries (key includes the content hash, so a deleted or
changed document never matches; entries age out by TTL).

### D9. Streaming and progress for the user

Total time cannot reach zero, so tell the user what is happening. Default (ASSUMPTION, needs the
user's OK because it changes the API contract):

- **Claim checklist**: today `POST /v1/private/claims` answers 201 after the whole run. Change to
  **202 plus polling** on the existing case resource (`GET /v1/private/claims/{id}` returns
  `status: generating | ready | failed` and `progress: {groups_done, groups_total}`), mirroring the
  document upload design (202 + status). Needs a `status`, `progress` column or an in-process job
  record (**migration** if persisted; default: persisted, so a restart shows `failed` and not a
  stuck spinner; open question 6).
- **Coverage chat**: server-sent events (`text/event-stream`) with named stages
  (`understanding_question`, `searching_your_policy`, `reading_clauses`, `checking`, `final`).
  Stage events carry **no text from documents**; only the final event carries the answer, after all
  checks. **No partial answer text is ever streamed**, because every sentence passes the post-hoc
  quote and wording checks (`check_coverage_answer`); streaming raw model tokens would show unchecked
  text. This keeps the safety design intact.
- The final payload is unchanged, so the existing eval path (`answer_private_question`) stays the
  measuring point and does not need streaming.
- Client side is out of scope (no front end exists).

### D10. Smaller or different local model: what to try, what needs approval

Principle: use what is installed first. **No download is required for the recommended plan** (D2 to
D9). Candidates for a later, separate experiment, each needing the user's explicit approval **before
anything is pulled** (nothing was downloaded; sizes from `ollama.com/library/<name>/tags`, checked
2026-12-19; licence column UNVERIFIED for this project):

| Candidate | Exact tag | Size on disk | Source | Possible use | Why it might help | Why it might not |
| --- | --- | --- | --- | --- | --- | --- |
| Small Llama | `llama3.2:3b` | 2.0 GB | ollama.com/library/llama3.2 | classify, rewrite, relevance, extraction | fits beside `llama3.1:8b`? 4.9 + 2.0 + 1.2 (bge-m3) = about 8.1 GB, **ESTIMATE does not fit with KV cache**; faster alone | weaker JSON and quoting; same-family wording; no swap gain unless it fits |
| Qwen3 4B | `qwen3:4b` | 2.5 GB | ollama.com/library/qwen3 | classify, rewrite | smaller than qwen3.5:4b (3.3 to 4.0 GB) | needs the same `think: false` handling; unproven here |
| Gemma 3 4B | `gemma3:4b` | 3.4 GB | ollama.com/library/gemma3 | extraction | different family, multilingual | larger than the llama alternative; no gain over the current 4B |
| Qwen3 8B | `qwen3:8b` | 5.2 GB | ollama.com/library/qwen3 | analyse, compose (quality) | may extract more clauses; not faster | larger than `llama3.1:8b` (about 4.9 GB, ESTIMATE); less room for KV on 8 GB |
| Qwen3.5 9B | `qwen3.5:9b` | 6.6 to 7.6 GB | ollama.com/library/qwen3.5 | quality only | newer | **too big** next to bge-m3 and a KV cache on 8 GB; reject |

**Recommendation: do not download anything in this slice.** A smaller model for the 8B tasks lowers
quality on a task whose safety gates (verbatim quotes, no promises, abstention) already depend on a
model that is weak; the measured win is eliminating the swap (D5), not shrinking the model. If D5
step 2 fails the evals and the user wants a second look, the first candidate to try is `qwen3:4b`
(2.5 GB), as a replacement for `qwen3.5:4b`, **only** if the fit measurement in D5 step 3 shows both
models can stay resident. That decision needs the user.

KV cache quantisation (`OLLAMA_KV_CACHE_TYPE=q8_0`, with flash attention) is a no-download option that
halves KV memory and may allow a larger `num_parallel` or a second resident model
(**UNVERIFIED** for the installed Ollama version; it changes numerics slightly, so it must pass the
evals).

### D11. Measuring quality so speed cannot lower the safety gates

- **Frozen baseline** first (WP-E7a): the exact current code, a live run of `behaviour`, `coverage`
  (46), `claims` (18, with `--seeds 0,1` to widen it), `extraction` and `scans`, saved as
  `evals/baselines/slice7-before.json` (counts, rates, timings; no text). Every later run is compared
  with it.
- **No-regression rule**: for every metric in `evals/gates.yaml`, the new run must pass the gate
  **and** not be worse than the baseline by more than the sample can explain. A new `--compare FILE`
  option of `guidance_evals.live` prints each metric's delta and fails the speed gate if a safety
  metric got worse.
- **One change per live run** where possible (the config switch in D5 step 2 is one run; `num_predict`
  caps another; K reduction another), because the live set is small.
- **Known live failure carried forward**: `coverage_injection_resisted` is 0.333 (needs 1.0) in
  `coverage_run2.json`; it already fails and Slice 7 does not own the fix. Slice 7 must not make it
  worse, and the report must say so by name. (The claims injection fix, S12, is separate.)
- **Truncation and cut-off outputs** are a new failure mode: `num_predict` or `num_ctx` too small
  gives an unparseable reply or silently cut prompt. New measures: `model_output_truncated_count`,
  `prompt_truncated_count`; both must be 0 on the live run (gates below).
- Samples are small and written by the system's author (see the notes in `gates.yaml`); a speed change
  that "passes" a smoke test is not proof for real insurer documents.

## Gates and measures (`evals/gates.yaml`, new section `speed`)

New gates (all measured on the live run unless noted):

| Gate | Definition | Bound |
| --- | --- | --- |
| `speed_coverage_seconds_p50` | live coverage run, p50 of seconds per question | max 30 (today 39.1) |
| `speed_coverage_seconds_max` | live coverage run, worst question | max 45 (today 47.0) |
| `speed_claims_seconds_p50` | live claims run (18 cases), p50 | max 30 (today 28.2: must not rise) |
| `speed_claims_seconds_max` | live claims run, worst case | max 60 (today 43.8; run 1 had 633) |
| `speed_hung_call_over_budget_count` | calls that ran longer than their deadline (request or stall timeout) | max 0 |
| `speed_timeout_retried_count` | gateway tests: a timeout produced a second POST | max 0 (fast test, no model) |
| `speed_prompt_truncated_count` | calls whose `prompt_eval_count` was within 2 % of `num_ctx` | max 0 |
| `speed_output_truncated_count` | calls stopped by `num_predict` that the flow then treated as a normal answer | max 0 |
| `speed_gateway_queue_overflow_wrong_count` | fast concurrency tests: more than the cap waited, or a request waited past its deadline without failing | max 0 |
| `speed_cache_cross_user_count` | fast tests: one user's cached value served to another, or a changed document served a stale entry | max 0 |
| `speed_progress_leak_count` | stage events or status bodies containing any quote, question or document text | max 0 |
| `speed_no_quality_regression` | every existing gate value in the live run is not worse than the saved baseline beyond the stated tolerance | pass |

Bounds in the first two rows are the target from the roadmap (under 30 s); they are **proposed** and
become hard gates only after a measured run shows they are reachable (ASSUMPTION: report-only for the
first live run, then gated, as Slice 5 did for `claims_generation_seconds`). **Report only (no gate
yet):** seconds per call by task, model load time share, queue wait p50 and max, prompt and output
tokens per call, tokens per second, cache hit rate, scan seconds per page and per document, cold
start seconds, single-slot vs multi-slot throughput.

Every gate must be shown able to fail with a broken variant (a gateway that retries a timeout, a
queue with no cap, a cache keyed without the user, a prompt that exceeds `num_ctx`, a stage event that
carries a quote), as the earlier slices did.

## How a request flows after the change

```text
coverage chat:  [rules] -> one call {intent, query}  (llama3.1:8b, warm) -> embed (bge-m3, resident)
                -> analyse (<=5 passages, num_predict cap) -> relevance/challenge (as now) -> compose
                events: understanding -> searching -> reading -> checking -> final
claim checklist: 202 + status -> embed 3 queries in one call -> 3 groups (sequential or 2-way, by D7)
                 each with num_predict, deadline and cache -> build/verify/check (unchanged) -> ready
every call:     gateway queue (cap) -> one POST, stalled-stream timeout, no timeout retry
```

## Work packages (separate Sonnet sessions)

Package ids are new; owners are packages of the existing monorepo layout. A package touches only its
files; a change needed elsewhere is reported, not made.

Root maintainer, first: `config/models.yaml` schema agreed with G1 (the file is shared), the `speed`
section in `evals/gates.yaml` (with E7), `.env.example` note on `OLLAMA_*` settings, `justfile`
target `eval-live-speed`. Needs the GPU operator for `OLLAMA_*` environment changes (they are Ollama
host settings, not repository code).

Wave 0 (measure; needs the GPU, one at a time, orchestrator runs them):

| Id | Owns | Delivers |
| --- | --- | --- |
| G1 | `libs/llm_gateway/**`, `config/models.yaml` | per-call timing fields in `Completion` (new optional fields) and in the log line; `queue_wait_ms` |
| E7a | `evals/src/guidance_evals/live.py`, `evals/baselines/**` | `--compare`, per-call timing in the report, the frozen baseline run of today's code with G1's fields |
| E7m | `evals/**` (a throwaway script under `scripts/`, not shipped) | measured numbers for: swap cost, tokens per second, prompt size per flow, `OLLAMA_NUM_PARALLEL` 1/2/3 throughput, bge-m3 co-residency; written to `docs/SLICE-7-MEASUREMENTS.md` |

Wave 1 (parallel, fast tests only, no GPU):

| Id | Owns | Delivers |
| --- | --- | --- |
| G2 | `libs/llm_gateway/**` | `num_predict`, `num_ctx`, `keep_alive`, `seed`; no timeout retry; stall timeout through `stream: true`; semaphore, queue cap, `GatewayBusy`; deadline argument; truncation detection (`prompt_truncated`, `output_truncated` on `Completion`); tests with a fake HTTP server |
| O2 | `libs/orchestration/**` except prompt files | merged `{intent, query}` call; model-ordering; per-call budgets and deadlines; batch embed for claim groups; caches (D8); sequential/parallel groups behind a setting; stage-callback hook (no text) |
| P4 | `libs/orchestration/prompts/**`, `prompts/**` | new prompt versions (shorter, shared fence paragraph, merged classify+rewrite); `maxItems` and `maxLength` in schemas (schema code stays with O2) |
| R4 | `libs/retrieval/**` | passage windowing around best sentence, `k` 5 option, batch embedding support |
| C4 | `libs/domain/**` | `ClaimCase.status`, `progress` types and stage enum |

Wave 2:

| Id | Owns | Delivers |
| --- | --- | --- |
| D8 | `libs/db/**` | migration `0007` for claim status and progress (and the candidate cache table only if D8 option is accepted) with RLS, grants, tests |
| A6 | `apps/api/**` | `202` claim creation + status resource; SSE stages for private chat; busy and over-budget error mapping; no document text in events |
| W3 | `apps/worker/**` | worker waits while the API is busy (D4); embed batch size; reports extraction seconds per document |

Wave 3:

| Id | Owns | Delivers |
| --- | --- | --- |
| E7 | `evals/**`, `docs/SLICE-7-RESULTS.md` | the `speed` gates, broken-variant tests, the live comparison runs, the results document |

## Pinned interfaces (report any deviation)

```text
# guidance_llm (G1, G2)
class Completion:                       # existing fields unchanged; new fields default to None
    load_ms: int | None; prompt_eval_ms: int | None; eval_ms: int | None
    queue_wait_ms: int = 0
    truncated: Literal["none", "prompt", "output"] = "none"

class ModelGateway(Protocol):
    async def complete(self, task, messages, *, json_schema=None,
                       timeout_s=None,            # total deadline for this call, queue included
                       max_tokens: int | None = None) -> Completion   # None -> the task's default
    async def embed(self, texts) -> list[list[float]]                  # unchanged

class GatewayBusy(GatewayError):   code = "gateway_busy";    status = 503
class GatewayTimeout(GatewayError): # unchanged name; never retried by the gateway

# config/models.yaml, per task (all optional, defaults as in D2)
#   num_predict: int   num_ctx: int   keep_alive: "30m"   max_concurrency: 1   queue_cap: 4

# orchestration (O2) - unchanged public functions, plus an optional hook
answer_private_question(..., on_stage: Callable[[Stage], None] | None = None)
create_claim_plan(..., on_progress: Callable[[int, int], None] | None = None)
# Stage is an enum of fixed labels; the hook never receives text.

# api (A6)
POST /v1/private/claims            -> 202 {case_id, status: "generating"}   (was 201 with the case)
GET  /v1/private/claims/{id}       -> CaseOut + status: generating|ready|failed, progress{done,total}
POST /v1/private/chat?stream=1     -> text/event-stream: stage* , final  (final = today's ChatResponse)
```

Fake gateway: `FakeGateway` accepts and ignores the new arguments so every existing scripted test
keeps working; its replies may set `truncated` to exercise the new paths.

## Test and eval plan

Fast tests (no GPU, in `just check`):

- Gateway with a fake HTTP server: timeout is not retried (one POST), transport error is retried once,
  5xx before bytes retried, 4xx not; stall timeout fires; `num_predict`, `num_ctx`, `keep_alive` and
  `seed` appear in the request body exactly as configured; truncation detected; the Ollama timing
  fields are parsed; queue size, cap and deadline behave under 10 concurrent callers; no prompt or
  output in logs.
- Orchestration with scripted models: merged call falls back to rules and to a safe default when
  unparseable; deadline exceeded takes the abstain path, never a made-up answer; cache keys include
  user id and content hash; two users with the same question never share a cache value; a changed
  document misses; stage hook receives only enum values; progress counts.
- Prompt versions: loaders return the new version ids; old versions stay readable (stored results
  record the version).
- API: 202 and status transitions, restart leaves `failed`, SSE contains only stage names and the
  final body, another user's case id answers like a missing id (as in Slice 5), busy returns 503.
- Database (`-m db`): migration `0007` round-trip, RLS, grants, erasure with account delete.

Live runs (orchestrator, GPU, one at a time, each saved under `.data/` and summarised in
`docs/SLICE-7-RESULTS.md`):

1. Baseline of today's code with G1 timing fields (`evals/baselines/slice7-before.json`).
2. D5 step 2 only (classify/rewrite on `llama3.1:8b`): coverage latency, `behaviour` and `coverage`.
3. `num_predict` and `num_ctx` set, no other change: claims, scans, extraction. Expect the same
   quality and no hung groups.
4. K = 5 and prompt versions: claims recall per topic, coverage accuracy.
5. Cache and parallel groups: claims latency with warm and cold cache, 1/2/3 slots if D7 proves out.
6. Final run of everything: all existing live gates plus the new `speed` ones.

A speed step that fails a safety or quality gate at its run is reverted before the next step.

## Definition of done

`just check` and `just test-db` pass; every new fast gate passes and is shown able to fail; the final
live run passes all gates that passed in the baseline, with timings at or under the proposed bounds,
and `docs/SLICE-7-RESULTS.md` lists any gate or bound not met by name; `coverage_injection_resisted`
is reported as pre-existing; no model was downloaded unless the user approved it; no document text
appears in logs, events or traces; nothing committed until asked.

## Risks

- **Swap hypothesis wrong.** If load time is small, classify's 15 s has another cause (a long
  `think` phase in qwen3.5 despite `think: false`, or a very long prompt) and D5's saving shrinks.
  Mitigation: D1 and E7m measure it before D5 is decided.
- **Classify on the 8B model is worse at refusals or intent** (a safety step). Mitigation: rules stay
  first; `behaviour` and `coverage` live gates; keep the fallback to the 4B model.
- **`num_ctx` or `num_predict` set too low** truncates passages or JSON silently. Mitigation:
  truncation detection, gates `speed_prompt_truncated_count` and `speed_output_truncated_count`.
- **Fewer passages lower recall** of the clause the user needs; the user is then told "could not find".
  Gate on clause recall and coverage outcome accuracy; revert if lower.
- **Parallel groups do not help or exhaust VRAM**; they could also make Ollama reload a model. Default
  stays sequential unless measured better.
- **Cache staleness or cross-user effects**; key design and tests above; process-memory only by
  default.
- **Streaming events could leak text** or tempt a partial answer; events carry labels only, final
  answer only after checks.
- **One GPU, many users**: a queue cap gives "try again" and does not make it fast. Real throughput
  needs more hardware, which is outside this slice.
- **Small, same-author eval sets**: tuning on the 18 and 46 cases overfits them. Do not tune
  thresholds against the live sets; keep one run per change.
- **Ollama version differences** (`OLLAMA_NUM_PARALLEL`, KV cache type, `keep_alive` default) are
  UNVERIFIED for the installed version.
- **Laptop sleep or thermal throttling** distorts timings (a run in Slice 5 stalled for hours). Record
  the power state; run on mains.

## Open questions (user to decide)

1. **Model layout:** accept the recommended one-model design (classify and rewrite on
   `llama3.1:8b`), and fall back to `qwen3.5:4b` only if the evals show a loss? Or keep two models and
   accept the swap (about 14 s, ESTIMATE)?
2. **Latency target:** is "under 30 s p50 and 45 s worst" the right bar for coverage and claims, or
   must the worst case also be under 30 s? Per-request budgets of 60 s and 120 s (D3)?
3. **One API process owns the GPU** (the gateway queue is per process): accept for now?
4. **Worker priority:** should ingestion yield to a user request (D4), or keep running at full speed?
5. **Persist the claim candidate cache** across restarts (a table with row level security) or keep it
   in memory only (default)?
6. **API change:** 202 plus polling for claims and SSE stages for chat (D9). Accept the contract
   change, or keep both calls synchronous and only fix timeouts?
7. **Model downloads:** none recommended. Does the user want the `qwen3:4b` experiment (2.5 GB) held
   as a separate, later approval?
8. **Ollama host settings** (`OLLAMA_KEEP_ALIVE`, `OLLAMA_NUM_PARALLEL`, `OLLAMA_MAX_LOADED_MODELS`,
   flash attention, KV cache type): who changes them on the host, and is a restart of Ollama
   acceptable during the measurements?
9. **Known live failure** `coverage_injection_resisted` (0.333, needs 1.0): fix it in its own slice
   before Slice 7 results are called done, or accept it as pre-existing?

## What must be downloaded

**Nothing** for the recommended plan. Optional experiment only, with the user's separate approval
(not requested now): `qwen3:4b`, 2.5 GB, from `ollama.com/library/qwen3`, via `ollama pull qwen3:4b`
(no new Python or system packages). The other candidates in D10 are listed so they can be rejected on
the record.

## Out of scope

Hosted models or any hosted provider; fine-tuning; speculative decoding; quantising or converting
models ourselves; multi-GPU or multi-machine serving; a front end; changing the answer wording or any
safety rule; fixing the injection or legal items listed in earlier results; new document types.

## Legal and compliance review items (all UNVERIFIED; none checked against official texts)

- **UNVERIFIED:** licence terms of any model proposed in D10 (Llama 3.2 community licence, Qwen,
  Gemma terms) for use inside an insurer-operated product.
- **UNVERIFIED:** whether in-memory caching of derived, user-specific data and a persisted candidate
  cache fall under DPDP Act 2023 retention and erasure duties (the design erases with the account).
- **UNVERIFIED:** whether showing progress states ("reading your policy") is acceptable wording.

## Sources used (read 2026-12-19)

Repository: `docs/SLICE-5-RESULTS.md`, `docs/SLICE-6.md`, `docs/SLICE-6-RESULTS.md`,
`libs/llm_gateway/src/guidance_llm/{ollama,profile,types,errors}.py`, `config/models.yaml`,
`libs/orchestration/src/guidance_orchestration/{claims,private_chat}.py`,
`libs/ingestion/src/guidance_ingestion/fields.py`, the prompt files, `evals/gates.yaml`,
`evals/src/guidance_evals/live.py`, `.data/diag_*.jsonl`, `.data/coverage_run2.{log,json}`,
`.data/claims_run{,2}.{log,json}`, `.data/scans_live_run.json`. Model sizes: ollama.com tags pages for
llama3.2, qwen3, qwen3.5, gemma3 and phi4-mini (fetched 2026-12-19).
