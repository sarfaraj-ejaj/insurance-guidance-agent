"""The library app serves the staff screens from a configured folder, beside its API."""

import re
from pathlib import Path

import httpx
import pytest
from auth_helpers import make_settings
from guidance_api.library_app import create_library_app
from guidance_api.library_web import SECURITY_HEADERS, WEB_DIR_ENV
from guidance_core import SettingsError

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    web = tmp_path / "web"
    (web / "admin" / "views").mkdir(parents=True)
    (web / "library").mkdir()
    (web / "index.html").write_text("<!doctype html><p>staff</p>", encoding="utf-8")
    (web / "app.css").write_text("p{}", encoding="utf-8")
    (web / "admin" / "views" / "queue.js").write_text("export const a = 1;", encoding="utf-8")
    (web / "library" / "documents").write_text("must never be served", encoding="utf-8")
    (web / "healthz").write_text("must never be served", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    return web


def client(web: Path | None) -> httpx.AsyncClient:
    app = create_library_app(settings=make_settings(), web_dir=web)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost")


@pytest.mark.parametrize(
    ("path", "content_type"),
    [("/", "text/html"), ("/index.html", "text/html"), ("/app.css", "text/css"),
     ("/admin/views/queue.js", "text/javascript")],
)  # fmt: skip
async def test_files_are_served_with_the_security_headers(
    bundle: Path, path: str, content_type: str
) -> None:
    async with client(bundle) as c:
        r = await c.get(path)
        head = await c.head(path)
    assert r.status_code == 200 and r.content
    assert r.headers["content-type"] == f"{content_type}; charset=utf-8"
    assert r.headers["cache-control"] == "no-cache"
    for name, value in SECURITY_HEADERS.items():
        assert r.headers.get_list(name) == [value]
    assert head.status_code == 200 and head.content == b""


def test_headers_match_the_dev_server() -> None:
    source = next(ROOT.glob("apps/web/tools/dev-server.mjs")).read_text(encoding="utf-8")
    csp = re.search(r"export const CSP = \[(.*?)\]", source, re.S)
    block = re.search(r"SECURITY_HEADERS = Object\.freeze\(\{(.*?)\}\)", source, re.S)
    assert csp and block
    expected = dict(re.findall(r'"([\w-]+)": "([^"]*)"', block.group(1)))
    expected["Content-Security-Policy"] = "; ".join(re.findall(r'"([^"]*)"', csp.group(1)))
    assert dict(SECURITY_HEADERS) == expected


async def test_the_api_is_not_shadowed(bundle: Path) -> None:
    async with client(bundle) as c:
        r = await c.get("/library/documents")
        assert r.status_code == 401 and r.headers["cache-control"] == "no-store"
        assert (await c.get("/library/auth/login")).status_code == 405
        assert (await c.get("/library/nothing")).status_code == 404
        health = await c.get("/healthz")
    assert health.json()["service"] == "library"
    assert health.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    ["/../secret.txt", "/%2e%2e/secret.txt", "/admin/%2e%2e/%2e%2e/secret.txt",
     "/..%5csecret.txt", "/%00", "/admin", "/missing.js", "/views/"],
)  # fmt: skip
async def test_nothing_outside_the_folder_or_missing_is_served(bundle: Path, path: str) -> None:
    async with client(bundle) as c:
        r = await c.get(path)
    assert r.status_code == 404 and b"outside" not in r.content


async def test_only_get_and_head_read_files(bundle: Path) -> None:
    async with client(bundle) as c:
        assert (await c.post("/index.html")).status_code == 404


async def test_without_the_setting_nothing_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(WEB_DIR_ENV, raising=False)
    async with client(None) as c:
        assert (await c.get("/")).status_code == 404


async def test_the_setting_names_the_folder(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WEB_DIR_ENV, str(bundle))
    async with client(None) as c:
        assert (await c.get("/")).status_code == 200


def test_a_folder_without_a_page_stops_the_start(tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        create_library_app(settings=make_settings(), web_dir=tmp_path)
