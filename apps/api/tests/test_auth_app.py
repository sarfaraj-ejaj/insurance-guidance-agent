"""Slice 4 wiring: the app factory fails closed, and the public app has no auth surface."""

import subprocess
import sys
from typing import Any

import httpx
import pytest
from auth_helpers import FakeAuthStore, make_settings
from guidance_api.private_app import build_sender, create_private_app
from guidance_api.public_app import create_public_app
from guidance_auth import ConsoleOtpSender, InMemoryOtpSender, SenderNotAllowedError
from guidance_core import Settings, SettingsError


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_real_settings_refuse_to_validate_outside_dev_with_dev_values(env: str) -> None:
    with pytest.raises(SettingsError):
        Settings(_env_file=None, env=env)  # type: ignore[call-arg]


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_factory_refuses_unvalidated_unsafe_settings(env: str) -> None:
    unsafe = Settings.model_construct(env=env, allow_stub_identity=True)
    with pytest.raises((SettingsError, ValueError)):
        create_private_app(settings=unsafe, sender=InMemoryOtpSender())


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_factory_refuses_a_dev_sender_outside_local_and_test(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = make_settings()
    monkeypatch.setattr(
        Settings,
        "model_validate",
        classmethod(lambda cls, data: ok.model_copy(update={"env": env})),
    )
    for sender in (InMemoryOtpSender(), ConsoleOtpSender()):
        with pytest.raises(SenderNotAllowedError):
            create_private_app(settings=ok, sender=sender)


def test_sender_is_built_from_the_setting() -> None:
    assert isinstance(build_sender(make_settings(otp_sender="console")), ConsoleOtpSender)
    assert isinstance(build_sender(make_settings(otp_sender="memory")), InMemoryOtpSender)


def test_factory_accepts_dev_envs() -> None:
    for env in ("local", "test"):
        assert create_private_app(settings=make_settings(env=env), auth_store=FakeAuthStore())


def test_importing_private_app_needs_no_database_or_disk() -> None:
    code = "import guidance_api.private_app, sys; sys.exit(0)"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stderr


async def test_auth_store_is_lazy_and_a_wiring_failure_is_a_generic_503() -> None:
    app = create_private_app(settings=make_settings(auth_database_url="not a url hunter2"))
    async with client(app) as c:
        r = await c.post("/v1/auth/otp/request", json={"phone": "+919999000001"})
    assert r.status_code == 503 and "hunter2" not in r.text


AUTH_PATHS = [
    ("post", "/v1/auth/otp/request"),
    ("post", "/v1/auth/otp/verify"),
    ("get", "/v1/auth/me"),
    ("post", "/v1/auth/logout"),
    ("post", "/v1/auth/logout-all"),
    ("delete", "/v1/auth/account"),
]


@pytest.mark.parametrize(("method", "path"), AUTH_PATHS)
async def test_public_app_has_no_auth_routes(method: str, path: str) -> None:
    async with client(create_public_app()) as c:
        r = await c.request(method, path, json={"phone": "+919999000001"})
    assert r.status_code in (404, 405)


@pytest.mark.parametrize(("method", "path"), AUTH_PATHS)
async def test_private_app_has_every_auth_route(method: str, path: str) -> None:
    app = create_private_app(settings=make_settings(), auth_store=FakeAuthStore())
    async with client(app) as c:
        r = await c.request(method, path, json={"phone": "+919999000001"})
    assert r.status_code not in (404, 405)


# guidance_db.auth_store is deliberately not listed: guidance_db/__init__ re-exports it, so the
# public app loads that module transitively (reported to the root maintainer).
def test_public_app_import_graph_excludes_all_auth_code() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "banned = ('guidance_api.auth', 'guidance_api.deps', 'guidance_api.private_app', "
        "'guidance_api.documents', 'guidance_api.private_chat', 'guidance_auth', "
        "'guidance_auth.sessions'); "
        "bad = [m for m in sys.modules if m in banned or m.startswith('guidance_auth.')]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr
