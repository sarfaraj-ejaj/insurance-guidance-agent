# Development image: Python 3.12 + uv. Used because this Windows machine's Application Control
# policy blocks unsigned native Python extensions (psycopg, SQLAlchemy C code, ...) on the host.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

# pyright (bundled node) needs libatomic on slim images
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# libatomic1 (above) is also a dependency of these packages, so this step must come after it.
# OCR (Slice 6): packages downloaded on the host by `just wheelhouse` (the container network is slow).
RUN --mount=type=bind,source=.wheelhouse/debs,target=/tmp/debs \
    dpkg -i /tmp/debs/*.deb \
    && tesseract --version

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}"

WORKDIR /workspace
