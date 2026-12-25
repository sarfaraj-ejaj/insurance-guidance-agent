# Slice 7: measurements (template; the orchestrator fills the tables after the runs)

Tool: `scripts/measure_speed.py` (throwaway, not shipped, fake data only, numbers only). Report:
`.data/speed_measurements.json`. Every number below replaces an ESTIMATE in `docs/SLICE-7.md`.

Run conditions (fill in): date ____; mains power yes/no ____; Ollama version ____; server
`OLLAMA_NUM_PARALLEL` ____, `OLLAMA_MAX_LOADED_MODELS` ____, flash attention / KV cache type ____;
nothing else on the GPU yes/no ____.

## How to run

One experiment at a time, one run at a time on the shared GPU (see the commands in the hand-over).
Each online experiment unloads all models first, so it starts cold and evicts whatever was loaded.

## 1. Prompt sizes (`prompts`, offline) and real token counts (`prompt_tokens`)

Fake policies are small, so these are typical-case sizes. The worst case in production is 8 passages
x 1,500 characters (about 12 KB of passages): add that to the system prompt to bound `num_ctx`.

| Prompt | Model | System chars | User chars | Est. tokens | **Real tokens** | Prefill tok/s |
| --- | --- | --- | --- | --- | --- | --- |
| coverage.classify.v3 | small | | | | | |
| coverage.rewrite.v1 | small | | | | | |
| coverage.analyse.v2 | big | | | | | |
| claims deadlines (standard) | big | | | | | |
| claims documents (standard) | big | | | | | |
| claims routes (standard) | big | | | | | |
| extraction.fields | big | | | | | |

Read: the real token count is the input to D2 (`num_ctx` = longest real prompt + `num_predict`,
rounded up). "Est. tokens" is chars / 3.5, only a guide. A real count is a lower bound if Ollama
reused a cached prefix (a random marker in front of each prompt prevents most of that).

## 2. Swap cost (`swap`): decides D5

| Step | Model | `load_ms` | Resident after | Note |
| --- | --- | --- | --- | --- |
| cold start | small | | | first load after unload |
| then big | big | | | swap if `load_ms` is large |
| then small | small | | | |
| (repeat rounds) | | | | |

Second table, with `bge-m3` interleaved (`alternating_with_embed`): same columns. Summary
`alternating_load_ms` p50 / max: ____.

Read:
- `load_ms` of about 10 s or more on a model that was resident a step ago means the models do not
  fit together and each switch is a swap: this is the 13 to 14 s of SLICE-7 (hypothesis confirmed,
  D5 step 2 is worth doing).
- `load_ms` of a few hundred ms and both models still in "Resident after": they co-reside; the 15 s
  in classify has another cause (look at `eval_ms` and `eval_count` in `tps`, and a long think phase).
- Does the embed step evict a chat model? If "Resident after" loses a chat model after an embed,
  `OLLAMA_MAX_LOADED_MODELS` or sizes are the problem (D5 step 4).

## 3. Tokens per second (`tps`)

| Role | Model | Cold call `load_ms` | Decode tok/s p50 (min / max) | Prefill tok/s p50 (min / max) |
| --- | --- | --- | --- | --- |
| small | | | | |
| big | | | | |

Read: decode tok/s x expected output tokens gives the generation time per call; prefill tok/s x
prompt tokens gives the prompt time. Compare with the 18 s `analyse` in SLICE-7: if prefill plus
decode explain it, the swap is not the whole story for `analyse`.

## 4. `num_ctx` (`ctx`)

| Role / prompt | `num_ctx` | Cold wall ms | Cold `load_ms` | Warm wall ms | Warm prefill ms | Prompt tokens | Truncated? | VRAM MB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| small / classify | 2048 | | | | | | | |
| small / classify | 4096 | | | | | | | |
| small / classify | 8192 | | | | | | | |
| big / claims documents | 2048 | | | | | | | |
| big / claims documents | 4096 | | | | | | | |
| big / claims documents | 8192 | | | | | | | |

Read: "Truncated?" true means the prompt filled the context (within 2 %), so Ollama would have cut
text: that `num_ctx` is too small for that prompt. Compare `vram_mb` across rows: the saving per step
is what a second resident model could use. If cold `load_ms` or warm time barely changes with
`num_ctx`, do not bother lowering it; only the truncation row matters.

## 5. `keep_alive` (`keepalive`)

| keep_alive | Resident after 8 s? | First call `load_ms` | Second call `load_ms` |
| --- | --- | --- | --- |
| 3s | | | |
| 30m | | | |
| default (unset) | | | |

Read: a "no" for 3s and "yes" for 30m shows the setting is honoured; the second call's `load_ms`
is the cost of idling past it (the cold start). The default row shows Ollama's own default
(UNVERIFIED in SLICE-7: 5 minutes); this experiment only waits 8 s, so it cannot show a 5-minute
expiry.

## 6. Concurrency (`parallel`)

Server `OLLAMA_NUM_PARALLEL` as declared with `--num-parallel`: ____ (the script cannot change it;
to measure 1, 2 and 3 slots, restart Ollama with each value and run the experiment three times).

| Server slots | Concurrent requests | Sequential s | Concurrent s | Speedup | Aggregate tok/s | Per-request wall ms |
| --- | --- | --- | --- | --- | --- | --- |
| | 1 | | | | | |
| | 2 | | | | | |
| | 3 | | | | | |

Read (D7): speedup is sequential time over concurrent time for the same requests. Under 1.2 means
no gain: keep claim groups sequential. With one slot the requests queue inside Ollama, so a speedup
near 1.0 is expected; a speedup above 1.3 with 2 or 3 slots, and `resident` still showing the big
model fully in VRAM, supports running groups concurrently. If `resident` shows a lower `vram_mb`
than `size_mb`, part of the model spilled to CPU: reject that setting.

## Conclusions (orchestrator)

- Swap hypothesis: confirmed / not confirmed. Per-switch cost: ____ s.
- Smallest safe `num_ctx` per task: ____.
- `keep_alive` honoured: yes/no.
- Parallel groups worth doing: yes/no (speedup ____ at ____ slots).
- Both models plus bge-m3 co-resident: yes/no.

## Results (run 2026-12-19 on the RTX 5060 8 GB, mains power, Ollama 0.40.22, fake data only)

Raw numbers: `.data/speed_measurements.json` (not committed). Baseline evals frozen in
`evals/baselines/slice7-before.json`.

| Measure | Result |
| --- | --- |
| Model swap qwen3.5:4b <-> llama3.1:8b | 10.2 to 10.6 s load every time (p50 10.3 s, 6 swaps). With bge-m3 interleaved: up to 15.7 s for the 8b |
| Both chat models resident | no: the 8 GB card holds one chat model at a time (3.1 GB + 5.3 GB + 0.7 GB does not fit) |
| Decode speed | qwen3.5:4b 75 tokens/s, llama3.1:8b 60 tokens/s |
| Prefill speed | 1,200 to 2,400 tokens/s; prompts are small (about 550 to 1,160 tokens), so prefill is 0.25 to 0.7 s |
| Warm call, small prompt | 0.4 to 0.5 s; classify warm 1.3 s total |
| `keep_alive` | 30 min and Ollama's default both keep the model through an 8 s gap (second call 0.4 to 0.5 s); 3 s unloads it (second call 8 s) |
| `num_ctx` 2048/4096/8192 | no meaningful speed difference; memory 3.1 to 3.4 GB (4b) and 5.0 to 5.8 GB (8b); no truncation at any size |
| Claims baseline (18 cases) | p50 22.96 s, max 37.78 s, 54 groups, 0 failed, 0 truncated; analyse call p50 6.5 s |

Conclusion: the 15 s `classify` cost in coverage chat is the model swap (10 to 15 s), confirmed. A
warm classify takes 1.3 s. Time is dominated by loading and by generation, not by prompt size or
`num_ctx`. Not measured: `OLLAMA_NUM_PARALLEL` 1/2/3 (needs Ollama restarts; waiting for the
owner's go-ahead).
