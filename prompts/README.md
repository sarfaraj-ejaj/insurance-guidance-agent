# Prompt files (Slice 7, P4)

Prompt files are versioned: add a new version, never edit one in place. Old versions stay readable
because stored results record the version id.

New in Slice 7:

| File | Replaces | Notes |
| --- | --- | --- |
| `public_chat/classify_rewrite.v1.{md,schema.json}` | `classify.v3` + `rewrite.v1` | one call returning `{intent, query}` |
| `libs/orchestration/prompts/claims/claim_extract_*.v2.md` + `claim_fence.v2.md` | `claim_extract_*.v1` | rules only; shared fence paragraph |
| `libs/orchestration/prompts/private_chat/analyse.v3.md` | `analyse.v2` | same rules, tighter wording |

## What O2 must wire (no loader change was made here)

- `load_prompt("classify_rewrite", "v1")` works today (explicit version). Add `"classify_rewrite": "v1"`
  to `CURRENT_VERSIONS` once the merged call is live. Clarifying questions are dropped (O2 uses a fixed question).
- Claim prompts: each `claim_extract_*.v2.md` contains the literal line `{{CLAIM_FENCE}}`. The loader
  must replace it with the text of `claim_fence.v2.md` (`.strip()`), then set `CLAIM_PROMPT_VERSIONS`
  to `v2`. Never send a v2 file with the placeholder left in: it would drop the injection fence.
  Bump the version id recorded with each result (`claim_extract_*.v2`).
- `analyse.v3`: set `PRIVATE_VERSIONS["analyse"] = "v3"`. The schema still comes from
  `analysis_json_schema()`.

## Proposed schema limits (schema code stays with O2)

| Schema | Field | Proposed |
| --- | --- | --- |
| classify_rewrite | `query` | `maxLength` 200 (already in the file) |
| claim candidates | `maxItems`: deadlines 6, documents 14, steps 8 | documents 20 -> 14 (measured max 14 in the 18-case run); deadlines 8 -> 6 and steps 10 -> 8 are ESTIMATES, check recall in the live claims run |
| claim candidates | `quote` | `maxLength` 400 characters (60 words of about 6 characters; the prompts say at most 60 and 40 words) |
| claim candidates | `passage_id` | `maxLength` 64 |
| analysis | `quote` | `maxLength` 400; `note` 300; `missing` and `assumptions` items 200 |

A `maxLength` below a legitimate verbatim quote truncates it and fails verification (the quote is then
dropped, which is safe but loses a finding), so keep the limits generous.

## Since Slice 9: classify.v4

`classify.v4` replaces `classify.v3` in the public flow (dated regulatory questions were labelled
`out_of_scope`). `classify_rewrite.v1` is unchanged: rewording it also changed the search query and
made coverage answers worse, so the private flow asks `classify.v4` for a second opinion before it
refuses a question as out of scope. Measure changes with `python -m guidance_evals.scope_eval`.
