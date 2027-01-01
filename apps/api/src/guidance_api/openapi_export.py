"""Offline OpenAPI export (Slice 8, R1). The apps never serve it (``openapi_url=None``).

``python -m guidance_api openapi --service private|public [--out PATH]`` prints the document, or
writes it as UTF-8 with ``\\n`` newlines. A snapshot of each is committed under ``docs/api/`` and a
test fails when it goes stale. The document describes routes and fields only: no secrets, no data.
"""

import json
from pathlib import Path
from typing import Literal

from fastapi import FastAPI
from guidance_core import Settings

Service = Literal["public", "private", "library"]
SERVICES: tuple[Service, ...] = ("public", "private", "library")


def _build(service: Service) -> FastAPI:
    if service == "public":
        from guidance_api.public_app import create_public_app

        return create_public_app()
    if service == "library":
        from guidance_api.library_app import create_library_app

        return create_library_app(settings=Settings(_env_file=None, env="test"))  # type: ignore[call-arg]
    from guidance_auth import InMemoryOtpSender

    from guidance_api.private_app import create_private_app

    settings = Settings(_env_file=None, env="test", otp_sender="memory")  # type: ignore[call-arg]
    return create_private_app(settings=settings, sender=InMemoryOtpSender())


def export_json(service: Service) -> str:
    """The OpenAPI document as stable text (sorted keys, two-space indent, trailing newline)."""
    schema = _build(service).openapi()
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def snapshot_path(service: Service) -> Path:
    """``docs/api/<service>.openapi.json`` in the repository (source checkout only)."""
    return Path(__file__).resolve().parents[4] / "docs" / "api" / f"{service}.openapi.json"


def write(service: Service, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(export_json(service))
