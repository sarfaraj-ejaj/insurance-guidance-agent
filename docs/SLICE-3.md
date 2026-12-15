# Slice 3: coverage guidance over the user's own documents (plan, not yet a contract)

Status: PLAN for review. Nothing here is legal advice; the wording rules and the outcome labels need
the legal review listed at the end before any real user sees them.

Goal: a signed-in user asks a question about their own policy ("is my knee surgery covered?", "what is
my waiting period?") and gets a **guidance answer built from their own uploaded documents**, every
claim tied to a quote, a page and a basis label, or an honest "cannot determine". The system never
says a claim will be approved, never invents a clause, and never reads another user's data.

```text
question -> mask identifiers -> rule intent (code) -> REWRITE
         -> retrieve from THIS user's private passages (+ public explainers for general context)
         -> ANALYSE (structured JSON: facts found, clauses that apply, outcome, gaps)
         -> code checks: every quote verbatim on its page, every number from a field or a
            calculation done in code, banned conclusions, mandatory limits wording
         -> COMPOSE plain-language answer from the verified analysis only
         -> answer | abstain | ask_clarification | refuse
```

Reuse from Slices 1 and 2: `guidance_safety` (mask, rule intent, `check_answer`), `guidance_retrieval`
(fusion), `PgPrivatePassageStore` (per-user search), `PgDocumentStore.get_fields`, `llama3.1:8b` for
ANALYSE and COMPOSE, `qwen3.5:4b` for CLASSIFY and REWRITE, `bge-m3` for embeddings.

## Ground rules (same as before, plus)

- **Unknown stays unknown.** Outcome is one of `appears_covered`, `appears_covered_with_limits`,
  `appears_not_covered`, `cannot_determine`. Missing document, missing clause, conflicting clauses or an
  unreadable scan gives `cannot_determine` and says which document would help.
- **Basis labels on every claim:** `policy_says` (needs a verified quote and page), `based_on_documents`,
  `user_stated`, `calculated` (done by code, shown with inputs), `general_information`. A
  `policy_says` claim without a verified quote is dropped, not softened.
- **Arithmetic and dates are code, not model.** Remaining sum insured, co-pay share, waiting period end
  and "days since start" come from extracted fields through plain functions with tests. The model never
  produces a number the user may rely on.
- **Nothing the insurer would be bound by.** Wording says "the policy text you uploaded appears to say",
  never "you are covered" or "your claim will be paid". The operator is an insurer, so this limits
  liability and mis-statement risk; final decisions stay with the claims process.
- **Isolation is a hard gate.** Retrieval takes the user id from the identity dependency only, never from
  the question or any model output. A cross-user leak test is part of the slice gates.
- Safety first for the audience: fraud, backdating and "guarantee my claim" requests are refused by
  rules before any model sees them (existing rules, extended).
- No document text, quotes or field values in logs or traces; ids, counts, latencies only.
- Fake documents only; local models only.

## Work packages

Wave 1 (parallel, disjoint files):

| Id | Owns | Delivers |
| --- | --- | --- |
| R1 | `libs/reasoning/**` (`guidance_reasoning`, new) | pure functions: waiting-period end date, remaining sum insured, co-pay share, date parsing for the common Indian formats (returns `None` when ambiguous), each with edge-case tests; `Analysis` schema (facts, applicable clauses with quote and page, outcome, gaps, limits); `verify_analysis(analysis, passages, fields)` that drops or downgrades unverifiable claims |
| P1 | `libs/orchestration/**` | `answer_private_question(user_id, question, deps)`: the flow above; prompts `analyse.v1`, `compose_private.v1`, `clarify.v1` under `prompts/`; private retriever adapter using `PgPrivatePassageStore` with the user id passed explicitly; abstain when no passages or top similarity too low |
| S10 | `libs/safety/**` | extend rules and banned conclusions for coverage answers (e.g. "you are covered", "will be paid", "claim is valid"); required-limits wording check; false-positive tests on clean answers |

Wave 2:

| Id | Owns | Delivers |
| --- | --- | --- |
| A2 | `apps/api/**` | `POST /v1/private/chat` on the private app (stub identity as today), optional `document_ids` to scope the question; problem+json; the public app must still not import any of this |
| T1 | `libs/ingestion/**` | richer fake-policy generator: clauses for waiting period, exclusion, sub-limit and co-pay with known ground truth, plus two conflicting-clause and one silent-policy variants |

Wave 3:

| Id | Owns | Delivers |
| --- | --- | --- |
| E2 | `evals/**`, `docs/SLICE-3-RESULTS.md` | coverage eval (about 40 cases over generated policies: covered, excluded, limited, waiting-period not served, silent, conflicting, wrong document, prompt injection inside an uploaded document); gates: `unsupported_claims_rate` = 0, `wrong_outcome_rate` <= 0.05, `abstain_when_should` >= 0.95, `cross_user_leak` = 0, banned-conclusion rate = 0; a live CLI and a FakeGateway version; end-to-end with upload -> worker -> question |

Root maintainer: `.importlinter` (add `guidance_reasoning` in the middle tier, keep the public-path rule
and forbid the public app and orchestration public path from importing reasoning-private code if the
modules are split), `justfile`, offline wheelhouse if a package is added.

## Risks to design for

- **Prompt injection through uploaded documents.** A policy PDF can contain "ignore previous
  instructions". Document text is always passed as quoted data in a fenced block, the model has no
  tools, and code verifies every claim, so the worst case is a wrong abstention, never an action. E2
  includes injection cases.
- **8B model quality.** Coverage reasoning is harder than extraction. The verify step makes failures
  safe (drop the claim, fall back to `cannot_determine`), but the answer rate may be low; E2 reports it
  honestly and the real fix may be a bigger model later (decision still deferred).
- **Latency.** ANALYSE then COMPOSE on an 8 GB laptop GPU is slow (Slice 1 answers took about 34 s at the
  median). Streaming and a single combined call are options once quality is measured.
- **Scans.** Scanned policies end as `needs_review` today, so many real users get
  `cannot_determine`. OCR stays a separate slice.

## Open questions and legal review items

- Wording and labels (`appears_covered` etc.) need legal review for an insurer: mis-statement,
  misleading-advertising and grievance-handling duties. Not checked against IRDAI texts.
- Whether an insurer may show this guidance without a human check for claims above some value.
- Retention and consent for questions and answers (Q-4 and Q-5 from the architecture document are
  still open).
- Required disclaimer text.

## Definition of done

`just check`, `just test-db` and `just test-ollama` pass; E2 gates pass on one honest real-model run with
caveats written down; isolation test passes; no new third-party dependencies without a note; nothing
committed until the user asks.
