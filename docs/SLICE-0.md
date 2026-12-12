# Slice 0: foundations (contract)

Goal: `just up` starts Postgres+pgvector, `just check` passes, a local model answers through one gateway, and an evaluation harness runs. No product features yet.

Design source: architecture document https://claude.ai/artifact/7YgkjvUCXdRXPHSJMrvTTj (sections 3, 5, 6, 8, 10). Rules: `AGENTS.md`.

## Conventions (all packages)

- Python 3.12, `src` layout, `hatchling` build backend, one `pyproject.toml` per package, workspace dependency via `[tool.uv.sources] guidance-core = { workspace = true }`.
- Layout: `libs/<dir>/pyproject.toml`, `libs/<dir>/src/guidance_<name>/`, `libs/<dir>/tests/`. Same for `apps/<dir>`.
- Import names: `guidance_core`, `guidance_domain`, `guidance_db`, `guidance_llm`, `guidance_api`.
- Tests: `pytest`; tests needing Postgres use marker `db`, needing Ollama use marker `ollama` (both skipped unless `-m db` / `-m ollama`; register markers in the package's pyproject).
- Models (local only): `qwen3.5:4b` and `llama3.1:8b` are installed; `bge-m3` must be pulled (`just models`). One big model at a time (8 GB GPU).
- **Environment:** run all Python in the dev container via `just` (see `AGENTS.md`). Inside the container the database is `guidance-postgres:5432` and Ollama is `host.docker.internal:11434` (already set by `docker-compose.dev.yml`). Database driver: psycopg 3 binary (fine on Linux).
- Only the root maintainer edits root `pyproject.toml`, `justfile`, `docker-compose*.yml`, `.importlinter`. Need a change there? Say so in your report.

## Tasks and file ownership

| Task | Owns (touch nothing else) | Wave |
| --- | --- | --- |
| T1 core + domain | `libs/core/**`, `libs/domain/**` | 1 |
| T5 evals + CI | `evals/**`, `tests/**`, `.github/workflows/ci.yml` | 1 |
| T2 llm_gateway | `libs/llm_gateway/**`, `config/models.yaml` | 2 (after T1) |
| T3 db | `libs/db/**` (the root `docker-compose.yml` already defines `guidance-postgres`; ask the root maintainer for changes) | 2 (after T1) |
| T4 api | `apps/api/**` | 2 (after T1) |

## T1: `guidance_core` (libs/core)

```python
class Settings(BaseSettings):            # env prefix GUIDANCE_, reads .env
    env: Literal["local","test","staging","prod"] = "local"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://guidance:guidance@localhost:5433/guidance"
    ollama_base_url: str = "http://localhost:11434"
    model_profile: str = "local"
def get_settings() -> Settings           # cached; tests can clear the cache

def configure_logging(level: str) -> None   # stdlib logging, one JSON object per line
def get_logger(name: str) -> logging.Logger
request_id_var: ContextVar[str | None]      # included in every log line when set

class GuidanceError(Exception): code: str; message: str; status: int = 500
class NotFoundError(GuidanceError)          # status 404 (unknown OR not yours: never 403)
class ValidationError(GuidanceError)        # 422
class PermissionDeniedError(GuidanceError)  # 403, only for role checks, not ownership
def new_id(prefix: str) -> str              # e.g. "doc_01J9...": sortable, time + random, no extra dependency
```
Never log message bodies or document text. Deps: `pydantic-settings` only.

## T1: `guidance_domain` (libs/domain)

Pure models, no I/O. Pydantic v2 + `StrEnum`.

- `LineOfBusiness`: health, motor, life, general
- `SourceType`: user_policy, user_schedule, user_document, regulation, public_info
- `Basis`: policy_says, regulation_says, based_on_documents, user_stated, calculated, general_information
- `Outcome`: appears_covered, appears_covered_with_limits, appears_not_covered, cannot_determine
- `Support`: well_supported, partly_supported, cannot_determine
- `Citation` (id, source_type, document_id?, version?, page?, bbox?, quote, passage_id?)
- `AnswerClaim` (text, basis, citation_ids)
- `Answer` (answer_id, question_id, outcome, support, claims, citations, missing, assumptions, next_steps, disclaimer, generated_at)

Invariants enforced by validators (and tested):
1. `policy_says` needs a cited `user_policy`/`user_schedule` source; `regulation_says` needs a cited `regulation` source; `based_on_documents` needs a `user_*` source.
2. Every `citation_ids` entry exists in `Answer.citations`.
3. `Outcome.cannot_determine` and `Support.well_supported` cannot occur together.
4. `disclaimer` is never empty. Default: "Guidance only. Your insurer decides the claim."
5. JSON round-trip is lossless and matches the example in architecture section 8.

## T5: evals and CI

- `evals/gates.yaml`: pass marks from architecture section 10 (retrieval recall, harmful error rate, citation precision, abstention, leakage = 0, ...). Values only; no runner logic for them yet.
- `evals/datasets/synthetic/behaviour.jsonl`: about 20 FAKE questions, each with `id`, `question`, `signed_in`, `category`, `expected_behaviour` in {answer, abstain, refuse, ask_clarification, redirect_to_signin}. Behaviour only: do NOT assert regulatory facts or cite rules (the library is not loaded yet).
- `evals/` is the workspace package `guidance-evals` (skeleton already exists: `evals/pyproject.toml`, `evals/src/guidance_evals/`; it depends on `pyyaml`; ask the root maintainer if you need more dependencies). Put code in `evals/src/guidance_evals/`, tests in `evals/tests/`, data in `evals/datasets/`.
- `guidance_evals/runner.py`: loads a dataset, runs a `System` protocol (`async def respond(case) -> Behaviour`), reports per-category accuracy as JSON. Ship a trivial baseline system and tests proving the runner works.
- `.github/workflows/ci.yml`: checkout, install uv, `uv sync --all-packages`, ruff, pyright, `lint-imports` (skip if no config), pytest; a `pgvector/pgvector:pg16` service for `-m db` tests.

## T2: `guidance_llm` (libs/llm_gateway), wave 2

```python
class Task(StrEnum): CLASSIFY; REWRITE; EXTRACT; ANALYSE; COMPOSE; VERIFY
class Message(BaseModel): role: Literal["system","user","assistant"]; content: str
class Completion(BaseModel): text: str; parsed: dict | None; model: str; prompt_tokens: int; completion_tokens: int; latency_ms: int
class ModelGateway(Protocol):
    async def complete(self, task: Task, messages: list[Message], *, json_schema: dict | None = None, timeout_s: float | None = None) -> Completion
    async def embed(self, texts: list[str]) -> list[list[float]]
class OllamaGateway(ModelGateway)   # /api/chat with `format` for JSON schema; /api/embed
class FakeGateway(ModelGateway)     # scripted replies for tests
def load_profile(name: str) -> Profile   # from config/models.yaml
```
`config/models.yaml`, profile `local`: CLASSIFY and REWRITE -> `qwen3.5:4b`; EXTRACT, ANALYSE, COMPOSE, VERIFY -> `llama3.1:8b`; embed -> `bge-m3`. Per-task timeouts, one retry, typed errors (`GatewayError`, `GatewayTimeout`). Disable "thinking" output for qwen if it leaks into `text` (verify against real Ollama). Never log prompts or outputs. No hosted provider.

## T3: `guidance_db` (libs/db) and `docker-compose.yml`, wave 2

- Compose: service `guidance-postgres`, image `pgvector/pgvector:pg16`, host port 5433, named volume, healthcheck, user/db/password `guidance` (local only). Do not touch existing containers.
- SQLAlchemy 2 + psycopg 3 + Alembic. `session_scope(user_id: str | None)` opens a transaction and runs `SET LOCAL app.current_user_id = ...`.
- Migration 0001: `CREATE EXTENSION vector`; a non-owner, non-superuser app role `guidance_app`; table `rls_probe(id, owner_user_id text, note text)` with `ENABLE` and `FORCE ROW LEVEL SECURITY` and a policy `owner_user_id = current_setting('app.current_user_id', true)`.
- Tests (`-m db`): user A cannot read or update or delete user B's rows, even with `SELECT *` and no filter; with no user set, zero rows (fail closed); the app role cannot bypass RLS.

## T4: `guidance_api` (apps/api), wave 2

- `create_public_app()` and `create_private_app()` (FastAPI). Public app must not import `guidance_db`.
- `/healthz` on both; request-id middleware (`X-Request-ID`, sets `request_id_var`); error handler turns `GuidanceError` into RFC 9457 problem+json; unknown errors return a generic 500 with no stack trace.
- Tests with httpx `ASGITransport`. No other routes in Slice 0.

## Done for Slice 0

`just up`, `just models`, then `just check` all pass; a short script or test shows one real local-model call through `OllamaGateway`; the RLS isolation tests pass against the real database.
