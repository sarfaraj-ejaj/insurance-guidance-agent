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

# Run the document ingestion worker (needs `just up`, `just migrate`, Ollama with bge-m3 and llama3.1:8b)
worker:
    {{run}} uv run python -m guidance_worker

models:
    ollama pull bge-m3
    ollama list
