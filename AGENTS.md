# Rules for AI coding agents in this repository

Read `docs/SLICE-0.md` (current contract) and `docs/adr/0001-project-structure.md` before changing anything.

## Hard rules

1. **Layering (downward only):** `apps` -> `orchestration` -> `retrieval`, `reasoning`, `safety`, `llm_gateway` -> `db`, `domain`, `core`. No `libs/*` package imports from `apps/*`. `import-linter` enforces this.
2. **Only `libs/llm_gateway` talks to models.** No other package imports a model SDK or calls Ollama/HTTP model endpoints.
3. **Only `libs/db` talks to the database.** Private tables carry `owner_user_id` and use row level security.
4. **Apps are thin:** validate input, call one lib function, return the result.
5. **Fake data only.** No personal data, real user documents, API keys or secrets anywhere. Published regulatory documents may be loaded into the library of a running system from a folder outside the repository (`GUIDANCE_LIBRARY_DIR`); they are never committed, and never copied into tests, fixtures, logs or eval datasets.
6. **Never guess in code that touches coverage:** unknown -> `None` / "cannot determine", never an invented value.
7. **No document text in logs or traces.** Log IDs and versions only.
8. **Local models only for now.** Hosted models are undecided; do not add a hosted provider.

## Working style

- Small, tested changes. Write the test first, then the code, then run `just check`.
- Touch only the files your task owns. If you need a change elsewhere, say so in your report instead of editing it.
- Do not commit unless asked. Do not push.
- Python 3.12, type hints everywhere, `ruff` format, `pyright` clean.
- **Run all Python in the dev container, never on the Windows host.** The host's Application Control policy blocks unsigned native Python extensions (psycopg, SQLAlchemy C code, ...). Use `just` (shell: PowerShell). Add `$env:PATH = "$env:LOCALAPPDATA\Microsoft\WinGet\Links;" + $env:PATH` if `just` is not found. Set `$env:TASK = "<your task id>"` first so you get your own virtualenv, then: `just setup`, `just sh uv run pytest libs/core`, `just check`.
- Do not try to disable or work around the Windows security policy.
- Do not hand-edit `uv.lock`; `uv sync` maintains it.
- Standard library first; add a dependency only if it clearly earns its place, and list it in your report.

## Web (`apps/web`)

- Plain TypeScript: no framework, no bundler, no runtime dependency. It talks only to the HTTP API, on the same origin.
- Build DOM only through `ui/h.ts`: no `innerHTML`, no browser storage, no third-party scripts, fonts or analytics.
- All wording lives in `src/strings/`. Never say or imply that a claim will be approved or paid.
- No new or updated npm package without the user's approval. `just web-wheelhouse` (host) is the only step that uses the network.
- Commands: `just web-setup`, `just web-check`, `just web-test`, `just web-gates`, `just web-build`, `just web-dev`. The browser smoke test is host-only; see `apps/web/README.md`.
