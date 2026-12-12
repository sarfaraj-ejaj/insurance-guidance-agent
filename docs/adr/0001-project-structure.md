# ADR 0001: Project structure

Status: accepted (2026-12-12). Context: architecture document https://claude.ai/artifact/7YgkjvUCXdRXPHSJMrvTTj, section 3 (modular monolith plus workers).

## Decision

One monorepo. `apps/` hold thin entry points; `libs/` hold all logic as small Python packages; dependencies point downward only and are enforced by `import-linter`.

```text
apps/      api (public + private), worker, web (later slices)
libs/      core, domain, db, identity, documents, ingestion, knowledge, retrieval,
           reasoning, safety, llm_gateway, orchestration, escalation, deletion, audit
prompts/   versioned prompts and output schemas
rules/     versioned coverage checklists per insurance line
knowledge/ regulatory source list and review records
evals/     fake datasets, runners, gates.yaml
tests/     e2e, security (isolation canaries), contract
infra/     docker, terraform, observability
docs/      architecture, adr, runbooks, compliance, api
```

Layering: `apps` -> `orchestration` -> (`retrieval`, `reasoning`, `safety`, `llm_gateway`) -> (`db`, `domain`, `core`).

## Why

Small team and one deployable keep the system simple; clear package boundaries keep it testable and splittable later. Trade-off: boundaries rely on discipline, hence the lint rule.

## Created per slice

| Slice | Adds |
| --- | --- |
| 0 | core, domain, db, llm_gateway, api, evals, compose, CI |
| 1 | knowledge, retrieval, safety, orchestration, prompts |
| 2 | documents, ingestion, worker |
| 3 | reasoning, rules |
| 4 | identity, audit, deletion, tests/security |
| 5 | web |
| 6 | infra/terraform, observability, runbooks |

Not using Genesis in this repository for now (the CLI is not installed); the written contract in `docs/SLICE-0.md` plays the role of the specification.
