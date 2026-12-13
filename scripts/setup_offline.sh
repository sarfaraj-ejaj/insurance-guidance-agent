#!/bin/sh
# Install the whole workspace into the task's virtualenv from the local wheelhouse, with no
# network. Used because Docker's network on this machine is very slow (see docker-compose.dev.yml).
# Refresh the wheelhouse on the host with: just wheelhouse
set -eu

VENV="${UV_PROJECT_ENVIRONMENT:-/opt/venv/main}"
WH=/workspace/.wheelhouse

[ -f /workspace/.wheelhouse/requirements.txt ] || { echo "run 'just wheelhouse' first"; exit 1; }

[ -x "$VENV/bin/python" ] || uv venv "$VENV" --python 3.12
export VIRTUAL_ENV="$VENV"

uv pip install --no-index --find-links "$WH" -r "$WH/requirements.txt" hatchling editables

# Workspace members as editable installs (no isolated build env: that would download hatchling).
args=""
for d in /workspace/libs/* /workspace/apps/* /workspace/evals; do
  [ -f "$d/pyproject.toml" ] && args="$args -e $d"
done
# shellcheck disable=SC2086
uv pip install --no-index --find-links "$WH" --no-build-isolation --no-deps $args
echo "workspace installed into $VENV"
