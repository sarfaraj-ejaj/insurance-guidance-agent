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

setup:
    {{run}} uv sync --all-packages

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
    {{run}} uv run pytest -m db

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

models:
    ollama pull bge-m3
    ollama list
