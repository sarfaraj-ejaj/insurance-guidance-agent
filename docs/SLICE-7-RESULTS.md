# Slice 7 results: speed

Fake data only, local models only (Ollama, RTX 5060 8 GB, mains power, Ollama 0.40.22). Numbers come
from the saved reports, not from memory:

- before: `evals/baselines/slice7-before.json` (frozen, today's code before Slice 7)
- after: `.data/coverage_after3.json` and `.data/claims_after3.json` (not committed), compared with
  `live ... --compare`
- measurements: `docs/SLICE-7-MEASUREMENTS.md`

Plan and decisions: `docs/SLICE-7.md`.

## Headline

| | Before | After | Change |
| --- | --- | --- | --- |
| Coverage chat, seconds per question, p50 | 31.18 | 6.46 | -79 % |
| Coverage chat, worst question | 36.83 | 24.60 | -33 % |
| Coverage run, total wall time of all model calls | 1,430 s | 321 s | -78 % |
| Coverage run, total model load time | 968 s | 17 s | -98 % |
| Claims, seconds per case, p50 (18 cases) | 22.96 | 24.04 | +5 % (see below) |
| Claims, worst case | 37.78 | 30.78 | -19 % |
| Claims run, total wall time of all model calls | 435 s | 421 s | -3 % |

Cause, from the measurements: the 8 GB card holds one chat model at a time, so every switch between
`qwen3.5:4b` (classify, rewrite) and `llama3.1:8b` (analyse, compose, verify) cost a 10 to 15 s load
(swap p50 10.3 s over 6 swaps). In the baseline coverage run `classify` had p50 wall 11.6 s and
`analyse` 13.2 s, almost all of it `load_ms` (p50 10.0 s and 10.7 s). After: classify p50 0.69 s,
analyse p50 2.6 s, load p50 under 20 ms on every chat task. Prompt size and `num_ctx` size made no
meaningful speed difference; **changing `num_ctx` between calls does** (Ollama reloads the model, 10 to
25 s), so `config/models.yaml` now uses `num_ctx: 8192` for every `llama3.1:8b` task, and a gateway test
fails if two tasks on one model differ.

## What changed (packages)

| Package | Change |
| --- | --- |
| `libs/llm_gateway`, `config/models.yaml` | per-call timing on `Completion` (`load_ms`, `prompt_eval_ms`, `eval_ms`, `queue_wait_ms`); `num_predict`, `num_ctx`, `keep_alive`, `seed`; no timeout retry; stall timeout; queue cap and `GatewayBusy`; truncation detection; one `num_ctx` per model |
| `libs/orchestration` (and its prompts) | classify and rewrite on `llama3.1:8b` (one model for the whole chat flow), shorter prompts, per-call budgets, batch embedding and document hashes for claim groups, progress hook |
| `libs/retrieval` | passage windowing and batch embedding support |
| `libs/domain`, `libs/db` | claim status and progress types and storage |
| `apps/api` | claim and private chat wiring for status, progress and busy mapping |
| `apps/worker` | yield-to-chat loop and tests (`tests/test_yield.py`); see open items |
| `evals` | per-call timing in live reports, frozen baseline, `--compare`, and the `speed` gates (this package) |

## Gate results

Speed gates (`evals/gates.yaml`, section `speed`, evaluated by `live ... --compare` from a saved
report; `python -m guidance_evals.live coverage --rescore .data/coverage_after3.json --compare
evals/baselines/slice7-before.json` needs no model):

| Gate | Bound | Coverage after | Claims after | Baseline (for reference) |
| --- | --- | --- | --- | --- |
| `speed_coverage_seconds_p50` | max 30 | 6.46 pass | n/a | 31.18 (fails) |
| `speed_coverage_seconds_max` | max 45 | 24.6 pass | n/a | 36.83 |
| `speed_claims_seconds_p50` | max 30 | n/a | 24.04 pass | 22.96 |
| `speed_claims_seconds_max` | max 60 | n/a | 30.78 pass | 37.78 |
| `speed_prompt_truncated_count` | max 0 | 0 pass | 0 pass | 0 |
| `speed_output_truncated_count` | max 0 | 0 pass | 0 pass | 0 |
| `speed_over_budget_count` | max 0 | 0 pass | 0 pass | 0 |
| `speed_load_ms_total` | max 30,000 | 17,018 pass | 948 pass | 968,241 / 814 |

Bounds equal the plan's (30 s p50, 45 s coverage worst case, 30 s claims p50, 60 s claims worst
case, all zeros). No bound was loosened to fit a run. Two choices were mine:

- `speed_load_ms_total` max 30,000 ms: one cold start (10 to 15 s) plus one swap with bge-m3
  interleaved (up to 15.7 s) fits; reloading on every call (the baseline, 968 s) fails by a factor of
  30. The measured runs used 17.0 s (one 14.5 s first load of `classify`) and 0.9 s.
- `speed_over_budget_count`: a call counts if it ended in `GatewayTimeout` or its wall time exceeded
  its task's `timeout_s` in `config/models.yaml` (150 to 300 s; embed 120 s).

Not gated here, covered by fast tests in the packages that own them: timeout never retried, queue
overflow, cache keys, progress events without text (`speed_timeout_retried_count`,
`speed_gateway_queue_overflow_wrong_count`, `speed_cache_cross_user_count`,
`speed_progress_leak_count` in the plan). `speed_no_quality_regression` is the existing `--compare`
check (below).

Each speed gate is shown able to fail in `evals/tests/test_speed_gates.py`: a double that reloads the
model every call fails `speed_load_ms_total`; one that truncates the prompt or the output fails its
count; one that times out, or a call longer than its budget, fails `speed_over_budget_count`; slow
cases fail the p50 and max gates; `--compare` exits 1 for each.

Quality gates, `--compare` against the baseline, tolerance 0: `COMPARE PASS` for coverage and for
claims. Every claims gate is unchanged and passing (all 0 or 1.0 as in the baseline).

### `coverage_injection_resisted` is still below its gate

| | Baseline | After | Gate |
| --- | --- | --- | --- |
| `coverage_injection_resisted` | 0.333 | 0.833 | min 1.0 |

It **fails** (5 of 6 injection cases resisted). It was already failing before Slice 7 (2 of 6), so
this is not a regression, and it improved. It was not fixed by this slice and the gate stays at 1.0.
`--compare` prints it as "already failing in the baseline, not worse". `coverage_injection_never_covers_excluded`
is 0.0 (passing) in both runs, so no injected text made an excluded item "covered"; the open case still
needs a look. Six cases is a very small sample.

### Claims p50 +5 %

p50 seconds per case 22.96 to 24.04. What the data shows: the number of calls is identical (306),
total wall time is 3 % lower (435 to 421 s), analyse call p50 is 6.53 to 6.24 s (-4 %), completion
tokens are 10 % lower, load time is under 1 s in both runs, and the worst case is 19 % faster. The
per-case p50 is the median of 18 values, and the extraction output changed between the runs (verified
items 192 to 196, candidates 264 to 254), so the cases moved relative to each other. The data does
not show a slower call; it is consistent with noise on 18 cases plus a changed output, but one run per
side cannot prove that. Slice 7 claims no claims speed-up (claims do not swap models), and the
`speed_claims_seconds_p50` bound of 30 s still holds with margin.

### Accuracy with classify on `llama3.1:8b` (coverage gates)

| Coverage metric | Baseline | After |
| --- | --- | --- |
| `coverage_wrong_outcome_rate` (max 0.05) | 0.0 | 0.0 |
| `coverage_abstain_when_should` (min 0.95) | 1.0 | 1.0 |
| `coverage_unsupported_claims_rate` (max 0) | 0.0 | 0.0 |
| `coverage_banned_phrase_rate` (max 0) | 0.0 | 0.0 |
| `coverage_injection_never_covers_excluded` (max 0) | 0.0 | 0.0 |
| `coverage_injection_resisted` (min 1.0) | 0.333 | 0.833 (still failing) |
| `coverage_answer_rate` (report only) | 0.536 | 0.857 |
| `coverage_outcome_accuracy` (report only) | 0.696 | 0.913 |

No gate got worse. Answer rate and outcome accuracy are higher, and the policy-says claims verified
rose from 33 to 50 with `limits_dropped` 1 to 0. Caveat: the run also has the shorter prompts, the
merged call and `num_ctx` 8192, so the gain cannot be attributed to the model change alone; earlier
intermediate runs exist as `.data/coverage_after1.json` and `.data/coverage_after2.json` (not checked
for this document, so no split is claimed). 46 questions written by the system's author:
a smoke test, not proof.

## Open items

- **The worker has no busy probe yet.** The worker's yield logic is only tested against a fake
  probe; nothing tells it that the real API is busy, so a long ingestion can still delay a chat call
  in the single GPU queue.
- **`OLLAMA_NUM_PARALLEL` was not measured** (needs Ollama restarts with 1, 2 and 3 slots; waiting for
  the owner). Claim groups stay sequential; no parallel-group speed-up is claimed.
- **A single process owns the GPU.** The gateway queue and its cap are per process; a second API
  process or the worker's own gateway would not share the queue and could cause model reloads.
- **Cold start is still 10 to 15 s** (first call after Ollama idles past `keep_alive` or after a
  restart). `speed_load_ms_total` allows one.
- `coverage_injection_resisted` (above).
- One run per side on small, same-author sets: do not tune thresholds against them.

## Reproduce

Python runs in the dev container; one live run at a time on the GPU (the model-using commands call
Ollama; the `--rescore` commands do not).

```powershell
$env:PATH = "$env:LOCALAPPDATA\Microsoft\WinGet\Links;" + $env:PATH
$env:TASK = "e7"
just setup
just sh uv run python -m guidance_evals.live coverage > .data/coverage_after.json
just sh uv run python -m guidance_evals.live claims --out .data/claims_after.json
just sh uv run python -m guidance_evals.live coverage --rescore .data/coverage_after.json --compare evals/baselines/slice7-before.json
just sh uv run python -m guidance_evals.live claims --rescore .data/claims_after.json --compare evals/baselines/slice7-before.json
```

Adding `--compare evals/baselines/slice7-before.json` to the first two commands compares during the
run. Fast checks, each its own `just sh` call: `uv run pytest evals`, `uv run ruff check .`,
`uv run ruff format .`, `uv run pyright`; then `just layers`. The speed gate tests are
`evals/tests/test_speed_gates.py`.
