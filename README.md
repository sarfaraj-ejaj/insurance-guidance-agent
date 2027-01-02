# Insurance Claim Guidance Agent (India)

Guidance assistant that explains insurance cover from a user's own documents and from reviewed IRDAI material, with a citation for every statement. It never approves or rejects a claim; it says "cannot determine" when evidence is missing.

Status: **Slice 0** (foundations). Design: `docs/architecture/` (exported from the architecture document) and `docs/adr/`.

## Prerequisites (Windows)

| Tool | Why | Check |
| --- | --- | --- |
| `just` | one-command tasks | `just --version` |
| Docker Desktop | Python 3.12 + uv dev container, Postgres + pgvector | `docker --version` |
| Ollama | local models | `ollama list` |
| Node 22+ | website (Slice 5) | `node --version` |

Python tooling runs **inside a Docker dev container** (`infra/docker/dev.Dockerfile`) because this Windows machine's Application Control policy blocks unsigned native Python packages on the host. Ollama stays on the host; the container reaches it at `host.docker.internal:11434`.

## Quick start

```powershell
just build      # build the dev image once
just up         # Postgres+pgvector on port 5433
just setup      # uv sync inside the container (Python 3.12)
just check      # lint, types, layer rules, tests
just sh uv run pytest libs/core    # run any command in the container
```

## Bill check (Slice 10)

A signed-in user picks their health policy and types up to 30 hospital bill lines (`#/expenses` in the website, `POST /v1/private/expense-check`). For each kind of expense the reply quotes what the policy text appears to say and computes only what follows from a figure written there. It checks kinds of expense, not whether a treatment is covered, and never says what will be paid. Nothing is stored. See `docs/SLICE-10.md` (plan) and `docs/SLICE-10-RESULTS.md` (measured results and open risks).

```powershell
just eval-expense           # scripted gates (needs `just up`)
```

```powershell
just eval-expense --live    # the same with the local model (also needs Ollama)
```

## Layout

See `docs/adr/0001-project-structure.md`. Rule of thumb: `apps/` are thin entry points, all logic lives in `libs/`, dependencies point downward only (enforced by `import-linter`).

Fake data only. Never commit real documents, personal data or secrets (`.env` is ignored; copy `.env.example`).
