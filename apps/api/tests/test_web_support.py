"""R3, R4, R5, R6: what the browser front end needs (Slice 8)."""

from typing import Any, cast

import pytest
from auth_helpers import CSRF, login, make_rig, make_settings
from guidance_api.deps import DEV_ENVS, LOCAL_ORIGINS
from guidance_api.private_app import create_private_app, parse_origins
from guidance_auth import InMemoryOtpSender
from guidance_core import SettingsError

# -- R3: the __Host- cookie must carry Secure or browsers drop it -------------------------------


@pytest.mark.parametrize("env", ["local", "test"])
async def test_session_cookie_is_secure_even_in_dev(env: str) -> None:
    rig = make_rig(env=env)
    async with rig.client() as c:
        r = await login(rig, c)
    low = r.headers["set-cookie"].lower()
    assert r.headers["set-cookie"].startswith("__Host-guidance_session=")
    assert "secure" in low and "httponly" in low and "samesite=strict" in low
    assert "path=/" in low and "domain" not in low  # the __Host- prefix rules


async def test_logout_clears_the_cookie_with_the_same_attributes() -> None:
    rig = make_rig()
    async with rig.client() as c:
        v = await login(rig, c)
        tok = v.headers["set-cookie"].split("=", 1)[1].split(";", 1)[0]
        r = await c.post(
            "/v1/auth/logout", headers={**CSRF, "Cookie": f"__Host-guidance_session={tok}"}
        )
    low = r.headers["set-cookie"].lower()
    assert "secure" in low and "max-age=0" in low


# -- R4: allowed web origins for staging and production -----------------------------------------


def test_dev_default_origins_are_unchanged() -> None:
    assert "http://localhost:3000" in LOCAL_ORIGINS and DEV_ENVS == ("local", "test")
    app = create_private_app(settings=make_settings(), sender=InMemoryOtpSender())
    assert app.state.auth.allowed_origins == LOCAL_ORIGINS


def test_origins_come_from_the_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "GUIDANCE_ALLOWED_ORIGINS", "https://a.example.org, https://b.example.org:8443"
    )
    app = create_private_app(settings=make_settings(), sender=InMemoryOtpSender())
    assert app.state.auth.allowed_origins == (
        *LOCAL_ORIGINS,
        "https://a.example.org",
        "https://b.example.org:8443",
    )  # noqa: E501


def test_explicit_argument_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_ALLOWED_ORIGINS", "https://a.example.org")
    app = create_private_app(
        settings=make_settings(), sender=InMemoryOtpSender(), allowed_origins=("https://x.org",)
    )
    assert app.state.auth.allowed_origins == ("https://x.org",)


@pytest.mark.parametrize(
    "raw",
    ["*", "https://a.org/path", "https://a.org?x=1", "ftp://a.org", "a.org", "https://*.a.org",
     "https://a.org/", "http://a.org", "https://", "https://a.org#f"],
)  # fmt: skip
def test_strict_origins_refuse_bad_values(raw: str) -> None:
    with pytest.raises(SettingsError):
        parse_origins(raw, require_https=True)


def test_parse_origins_normalises_and_dedupes() -> None:
    assert parse_origins("https://A.org, https://a.org,,", require_https=True) == ("https://a.org",)
    assert parse_origins("", require_https=True) == ()
    assert parse_origins("http://localhost:3000", require_https=False) == ("http://localhost:3000",)


# -- R5: public consent version -------------------------------------------------------------------


async def test_consent_endpoint_is_public_and_has_no_side_effects() -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await c.get("/v1/auth/consent")
    assert r.status_code == 200
    assert r.json() == {"version": "dev-unreviewed-0", "text_ref": "consent/dev-unreviewed-0"}
    assert r.headers["cache-control"] == "no-store"
    assert rig.store.users == {} and rig.store.audit == [] and rig.store.challenges == []
    assert "set-cookie" not in r.headers


async def test_consent_version_follows_settings() -> None:
    rig = make_rig(consent_version="v7")
    async with rig.client() as c:
        r = await c.get("/v1/auth/consent")
    assert r.json()["version"] == "v7"


# -- R6: structured notices on ChatResponse ---------------------------------------------------


def test_chat_response_notice_fields_default_to_empty() -> None:
    from guidance_api.chat import ChatResponse
    from guidance_domain import Behaviour

    r = ChatResponse(
        behaviour=Behaviour.abstain, answer=None, message="m", disclaimer="d", request_id="r"
    )
    assert r.notices == [] and r.scan_notice is False


async def test_private_chat_exposes_the_scan_notice_as_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    import guidance_api.private_chat as route
    import httpx
    from auth_helpers import stub_app
    from guidance_api.private_chat import get_private_chat_deps
    from guidance_orchestration import private_chat as flow
    from guidance_orchestration.private_chat import PrivateChatResult, PrivateDeps
    from guidance_reasoning import SCAN_NOTICE, UNREADABLE_PAGES_NOTICE

    async def fake(**_: object) -> PrivateChatResult:
        from guidance_domain import Behaviour

        return PrivateChatResult(
            Behaviour.abstain,
            None,
            f"No. {SCAN_NOTICE}",
            notices=[SCAN_NOTICE, UNREADABLE_PAGES_NOTICE],
        )

    async def none(**_: object) -> PrivateChatResult:
        from guidance_domain import Behaviour

        return PrivateChatResult(Behaviour.abstain, None, "No.")

    app = stub_app()
    app.dependency_overrides[get_private_chat_deps] = lambda: PrivateDeps(
        cast(Any, None),
        cast(Any, None),
        cast(Any, None),
        clock=lambda: datetime(2026, 12, 14, tzinfo=UTC),
    )
    assert flow and route
    both = [SCAN_NOTICE, UNREADABLE_PAGES_NOTICE]
    for fn, notices, scan in [(fake, both, True), (none, [], False)]:
        monkeypatch.setattr(route, "answer_private_question", fn)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            r = await c.post(
                "/v1/private/chat", json={"question": "q"}, headers={"X-Test-User-Id": "u"}
            )
        assert r.json()["notices"] == notices and r.json()["scan_notice"] is scan
