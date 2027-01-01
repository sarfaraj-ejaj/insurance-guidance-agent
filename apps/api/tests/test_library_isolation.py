"""The library app is separate: its routes are nowhere else and the other apps cannot write it."""

import json
import subprocess
import sys

import httpx
import pytest
from auth_helpers import stub_app
from guidance_api.openapi_export import export_json
from guidance_api.public_app import create_public_app


@pytest.mark.parametrize("module", ["guidance_api.public_app"])
def test_public_app_imports_no_library_write_store_or_auth(module: str) -> None:
    code = (
        f"import sys, {module}; "
        "bad = [m for m in sys.modules if m in ('guidance_db.library_store', "
        "'guidance_api.library', 'guidance_api.library_app', "
        "'guidance_orchestration.staff_flow') or m.split('.')[0] == 'guidance_auth']; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


def test_private_app_imports_no_library_write_store() -> None:
    code = (
        "import sys, guidance_api.private_app; "
        "bad = [m for m in sys.modules if m in ('guidance_db.library_store', "
        "'guidance_api.library', 'guidance_orchestration.staff_flow')]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


async def test_library_routes_are_absent_from_the_other_apps() -> None:
    for app in (create_public_app(), stub_app()):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.post("/library/auth/login", json={})).status_code == 404
            assert (await c.get("/library/documents")).status_code == 404


def test_library_openapi_has_only_library_routes() -> None:
    paths = json.loads(export_json("library"))["paths"]
    assert "/library/auth/login" in paths
    assert all(p == "/healthz" or p.startswith("/library/") for p in paths)
    for service in ("public", "private"):
        assert not any(p.startswith("/library") for p in json.loads(export_json(service))["paths"])
