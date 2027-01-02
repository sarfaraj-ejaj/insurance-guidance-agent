set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# Python tooling runs in a container (see infra/docker/dev.Dockerfile).
dc := "docker compose -f docker-compose.yml -f docker-compose.dev.yml"
# Parallel sessions must not share a virtualenv: set $env:TASK (e.g. "t1") to get your own.
venv := env("TASK", "main")
run := dc + " run --rm -e UV_PROJECT_ENVIRONMENT=/opt/venv/" + venv + " dev"

default:
    @just --list

build:
    {{dc}} build dev

# Installs the workspace from .wheelhouse with no network (Docker's network is very slow here).
setup:
    {{run}} sh scripts/setup_offline.sh

# Refresh .wheelhouse on the host after dependencies change (uses the host's fast network).
wheelhouse:
    powershell -NoProfile -File scripts/wheelhouse.ps1

# Original online sync (slow here): lock-aware, updates uv.lock.
setup-online:
    {{dc}} run --rm -e UV_PROJECT_ENVIRONMENT=/opt/venv/{{venv}} -e UV_NO_INDEX=0 dev uv sync --all-packages

up:
    docker compose up -d

down:
    docker compose down

# Run any command in the dev container, e.g. just sh uv run pytest libs/core
sh +cmd:
    {{run}} {{cmd}}

test:
    {{run}} uv run pytest

# Needs `just up` (Postgres) running
test-db:
    {{run}} uv run pytest -m 'db and not ollama'

# Needs Ollama running on the host with the local models
test-ollama:
    {{run}} uv run pytest -m ollama

lint:
    {{run}} uv run ruff check .
    {{run}} uv run ruff format --check .

types:
    {{run}} uv run pyright

layers:
    {{run}} uv run lint-imports

check: lint types layers test

# Apply database migrations (owner role)
migrate:
    {{run}} uv run python -m guidance_db.migrate upgrade head

# Load the synthetic knowledge corpus (needs `just up`, `just migrate`, Ollama with bge-m3)
ingest:
    {{run}} uv run python scripts/ingest_knowledge.py

# The worker, private app and library app share uploaded files in a Docker volume outside the repository.
blobrun := dc + " run --rm -v guidance-blobs:/data/blobs -e GUIDANCE_BLOB_DIR=/data/blobs -e UV_PROJECT_ENVIRONMENT=/opt/venv/" + venv

# Run the document ingestion worker (needs `just up`, `just migrate`, Ollama with bge-m3 and llama3.1:8b)
worker:
    {{blobrun}} dev uv run python -m guidance_worker

# Private (signed-in user) API on http://localhost:8001
private-api:
    {{blobrun}} -p 127.0.0.1:8001:8001 dev uv run python -m guidance_api private --host 0.0.0.0

# Staff library app and its screens on http://localhost:8002 (needs `just up`, `just migrate`, `just web-setup`).
# Create accounts with: python -m guidance_api staff create --username ... --display-name ... --role preparer|approver
library: web-build
    {{blobrun}} -p 127.0.0.1:8002:8002 -e GUIDANCE_LIBRARY_WEB_DIR=apps/web/dist-admin dev uv run python -m guidance_api library --host 0.0.0.0

models:
    ollama pull bge-m3
    ollama list

# ---- apps/web (plain TypeScript; Node comes from .wheelhouse/node, offline like Python) ----
# Each task gets its own node_modules volume (like the per-task virtualenvs), mounted over apps/web/node_modules.
webrun := dc + " run --rm -v guidance-web-nm-" + venv + ":/workspace/apps/web/node_modules -w /workspace/apps/web -e npm_config_cache=/workspace/.wheelhouse/npm-cache -e npm_config_offline=true dev"

# HOST, the ONLY web recipe allowed network access: fills .wheelhouse/npm-cache from apps/web/package-lock.json (ignore-scripts).
web-wheelhouse:
    powershell -NoProfile -File scripts/web-wheelhouse.ps1

# Container, offline: installs from the npm cache into this task's node_modules volume. Fails with ENOTCACHED, never uses the network.
web-setup:
    {{webrun}} npm ci --offline --ignore-scripts --no-audit --no-fund

web-check:
    {{webrun}} npm run typecheck

web-build:
    {{webrun}} npm run build

web-test:
    {{webrun}} npm test

# Static, accessibility and contract gates. The browser smoke test is host-only: see apps/web/README.md.
web-gates:
    {{webrun}} npm run check:static
    {{webrun}} npm run check:a11y
    {{webrun}} npm run check:contract

# Dev server on http://localhost:3000. Start fixture API servers separately (they listen on the host: ports 8000 public, 8001 private).
web-dev:
    {{dc}} run --rm -p 3000:3000 -v guidance-web-nm-{{venv}}:/workspace/apps/web/node_modules -w /workspace/apps/web -e HOST=0.0.0.0 -e PUBLIC_API=http://host.docker.internal:8000 -e PRIVATE_API=http://host.docker.internal:8001 dev npm run dev

# Bill check (Slice 10) gates; `just eval-expense --live` uses the local model. Needs `just up`.
eval-expense *args:
    {{run}} uv run python -m guidance_evals.expense_eval {{args}}
