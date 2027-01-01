"""Library app against a throwaway database: staff CLI, real login and the two-person rule."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from auth_helpers import make_settings, tiny_pdf
from guidance_api.library_app import create_library_app
from guidance_api.library_staff import create_staff, disable_staff
from guidance_auth import totp_code
from guidance_db.library_store import PgLibraryStore, PgStaffStore
from guidance_db.session import make_engine
from guidance_db.urls import derive_library_url
from guidance_documents import LocalBlobStore
from guidance_llm import FakeGateway
from test_documents_db import migrated_db  # noqa: F401  (fixture)

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple 42"  # noqa: S105
CSRF = {"X-Requested-With": "guidance", "Origin": "http://localhost:8002"}


def secret_of(printed: list[str]) -> bytes:
    import base64
    from urllib.parse import parse_qs, urlparse

    uri = next(line for line in printed if line.startswith("otpauth://"))
    text = parse_qs(urlparse(uri).query)["secret"][0]
    return base64.b32decode(text + "=" * (-len(text) % 8))


async def test_created_staff_sign_in_and_cannot_approve_their_own_work(
    migrated_db: tuple[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    owner_url, _ = migrated_db
    owner = make_engine(owner_url)
    library = make_engine(derive_library_url(owner_url))
    secrets: dict[str, bytes] = {}
    for name, role in (("asha", "preparer"), ("ravi", "approver")):
        printed: list[str] = []
        await asyncio.to_thread(
            create_staff, owner, username=name, display_name=name.title(), role=role,
            read_password=lambda _: PASSWORD, out=printed.append,
        )  # fmt: skip
        assert PASSWORD not in "".join(printed)
        secrets[name] = secret_of(printed)

    now = [datetime.now(UTC)]
    app = create_library_app(
        settings=make_settings(),
        store=PgLibraryStore(library),
        staff_store=PgStaffStore(library),
        blobs=LocalBlobStore(tmp_path / "blobs"),
        gateway=FakeGateway(),
        clock=lambda: now[0],
    )

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://localhost"
        )

    async def sign_in(c: httpx.AsyncClient, name: str) -> None:
        now[0] += timedelta(seconds=60)
        r = await c.post(
            "/library/auth/login",
            json={"username": name, "password": PASSWORD,
                  "code": totp_code(secrets[name], now[0])},
            headers=CSRF,
        )  # fmt: skip
        assert r.status_code == 200, r.text

    async with client() as c:
        await sign_in(c, "asha")
        r = await c.post(
            "/library/documents",
            json={"title": "Invented Circular", "publisher": "Fictional Insurance Authority",
                  "kind": "circular", "temporal_basis": "current"},
            headers=CSRF,
        )  # fmt: skip
        assert r.status_code == 201, r.text
        r = await c.post(f"/library/documents/{r.json()['id']}/versions", json={}, headers=CSRF)
        vid = r.json()["id"]
        r = await c.put(f"/library/versions/{vid}/file", content=tiny_pdf(), headers=CSRF)
        assert r.status_code == 202, r.text
        assert (await c.get(f"/library/versions/{vid}")).json()["version"]["state"] == "processing"
        r = await c.post(
            f"/library/versions/{vid}/approve", json={"content_hash": "0" * 64}, headers=CSRF
        )
        assert r.status_code == 409, r.text
        assert (await c.get("/library/audit")).json()["events"]

    await asyncio.to_thread(disable_staff, owner, "asha")
    async with client() as c:
        now[0] += timedelta(seconds=60)
        r = await c.post(
            "/library/auth/login",
            json={"username": "asha", "password": PASSWORD,
                  "code": totp_code(secrets["asha"], now[0])},
            headers=CSRF,
        )  # fmt: skip
        assert r.status_code == 401
