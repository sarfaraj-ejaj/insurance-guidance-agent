import subprocess
import sys

import httpx
import pytest
from fastapi import FastAPI
from guidance_api.private_app import create_private_app
from guidance_api.public_app import create_public_app
from guidance_core import NotFoundError, request_id_var
from pydantic import BaseModel


class Body(BaseModel):
    n: int


def with_test_routes(app: FastAPI) -> FastAPI:
    @app.get("/_t/missing")
    async def missing() -> None:
        raise NotFoundError("Thing not found")

    @app.get("/_t/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail /srv/x.py")

    @app.post("/_t/body")
    async def body(b: Body) -> None:
        return None

    return app


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.parametrize(
    ("factory", "service"),
    [(create_public_app, "public"), (create_private_app, "private")],
)
async def test_health(factory, service) -> None:
    async with client(factory()) as c:
        r = await c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": service}


async def test_request_id_echo_and_generate() -> None:
    async with client(create_public_app()) as c:
        r = await c.get("/healthz", headers={"X-Request-ID": "abc-123"})
        assert r.headers["x-request-id"] == "abc-123"
        r2 = await c.get("/healthz")
        assert r2.headers["x-request-id"].startswith("req_")
        r3 = await c.get("/healthz", headers={"X-Request-ID": "bad id\twith space"})
        assert r3.headers["x-request-id"].startswith("req_")
    assert request_id_var.get() is None


async def test_not_found_problem_json() -> None:
    async with client(with_test_routes(create_private_app())) as c:
        r = await c.get("/_t/missing", headers={"X-Request-ID": "rid-1"})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["status"] == 404
    assert body["type"] == "urn:guidance:error:not_found"
    assert body["detail"] == "Thing not found"
    assert body["instance"] == "/_t/missing"
    assert body["request_id"] == "rid-1"
    assert body["title"]


async def test_unknown_route_is_404_problem() -> None:
    async with client(create_public_app()) as c:
        r = await c.get("/nope")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_generic_exception_no_leak() -> None:
    async with client(with_test_routes(create_public_app())) as c:
        r = await c.get("/_t/boom")
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "x-request-id" in r.headers
    assert r.json()["request_id"] == r.headers["x-request-id"]
    for needle in ("secret", "Traceback", "RuntimeError", "x.py"):
        assert needle not in r.text
    assert r.json()["status"] == 500


async def test_validation_error_has_no_values() -> None:
    async with client(with_test_routes(create_public_app())) as c:
        r = await c.post("/_t/body", json={"n": "SENSITIVE-VALUE"})
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "SENSITIVE-VALUE" not in r.text
    assert r.json()["errors"][0]["field"] == "body.n"


def test_public_app_does_not_import_private_code() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('guidance_db', 'guidance_llm', 'sqlalchemy', 'psycopg')]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr
