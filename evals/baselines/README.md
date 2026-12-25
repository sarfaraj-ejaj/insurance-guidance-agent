# Frozen baselines

A baseline is the numbers of one live eval run, saved so a later run can be compared with it
(`docs/SLICE-7.md`, D11). It holds counts, rates and timings only: no question, answer, quote or
document text (rule 7 of `AGENTS.md`).

The real baseline (`slice7-before.json`, today's code on the 8 GB GPU) is produced by the
orchestrator, not committed from a fake run.

## Make one

Run the live mode (one at a time on the GPU), then freeze the saved report. Several modes go into
the same file; freezing a mode again replaces that mode.

```powershell
just sh uv run python -m guidance_evals.live coverage > .data/coverage_before.json
just sh uv run python -m guidance_evals.live claims --out .data/claims_before.json
just sh uv run python -m guidance_evals.live coverage --freeze .data/coverage_before.json --baseline evals/baselines/slice7-before.json --label slice7-before
just sh uv run python -m guidance_evals.live claims --freeze .data/claims_before.json --baseline evals/baselines/slice7-before.json --label slice7-before
```

(`coverage` prints the JSON report then PASS/FAIL lines; `--freeze` reads the JSON and ignores what
follows it.)

## Compare a new run with it

```powershell
just sh uv run python -m guidance_evals.live claims --out .data/claims_after.json --compare evals/baselines/slice7-before.json
just sh uv run python -m guidance_evals.live claims --rescore .data/claims_after.json --compare evals/baselines/slice7-before.json
```

The second form compares a saved full report with no model call. `--tolerance 0.02` lets a gated
metric worsen by that much (absolute) before it counts; the default is 0.

`--compare` exits 1 when, for any metric in `evals/gates.yaml` that the baseline measured, the new
run

- did not measure it, or
- is worse than the baseline by more than the tolerance, or
- fails a gate that the baseline passed, or

when the new run has any truncated prompt or output (`prompt_truncated_count`,
`output_truncated_count` must be 0). A gate that already fails in the baseline and is not worse
(for example `coverage_injection_resisted`, 0.333) is printed as "already failing", not as a
regression. Speed deltas (seconds p50 and max per case, wall ms p50 and max per task, total load
ms, tokens) are printed and never fail the run.

## File format (`schema` 1)

```json
{
  "schema": 1,
  "label": "slice7-before",
  "modes": {
    "coverage": {
      "metrics": { "<gate metric name>": 0.0 },
      "counts": { "cases": 46 },
      "seconds": { "n": 46, "p50": 39.1, "max": 47.0 },
      "timing": {
        "by_task": {
          "analyse": {
            "n": 46,
            "wall_ms": { "p50": 0, "max": 0 },
            "load_ms": { "p50": 0, "max": 0 },
            "prompt_eval_ms": { "p50": 0, "max": 0 },
            "eval_ms": { "p50": 0, "max": 0 },
            "queue_wait_ms": { "p50": 0, "max": 0 },
            "prompt_tokens_total": 0,
            "completion_tokens_total": 0
          }
        },
        "totals": {
          "calls": 0, "failed_calls": 0, "wall_ms": 0, "load_ms": 0,
          "prompt_tokens": 0, "completion_tokens": 0, "tokens_per_second": 0.0,
          "queue_wait_ms": { "p50": 0, "max": 0 },
          "prompt_truncated_count": 0, "output_truncated_count": 0
        }
      }
    },
    "claims": { "...": "same shape" }
  }
}
```

- `metrics`: the report's `metrics` (`null` = not measured). Only names in `evals/gates.yaml` are
  compared.
- `seconds`: p50 and max of seconds per case, over the cases that ran.
- `timing`: per task (`embed` is the embedding model); a timing the server did not report is
  `null` and left out of p50/max.

## Live report additions (coverage and claims)

The live report gains `timing.calls` (one row per call: `task`, `model`, `case`, `wall_ms`,
`load_ms`, `prompt_eval_ms`, `eval_ms`, `prompt_tokens`, `completion_tokens`, `queue_wait_ms`,
`max_tokens` (the cap the flow asked for), `truncated`, `ok`, and `error` = exception class name on failure) and `timing.summary` (the
`by_task` and `totals` shown above). Calls made while a case runs are labelled with that case's id;
the policy embedding that happens before the first case is labelled with the first case.
