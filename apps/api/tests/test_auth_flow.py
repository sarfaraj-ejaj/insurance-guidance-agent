"""Slice 4 auth: login flow, enumeration equality, lockout, sessions, CSRF, bearer, logs."""

import logging
import re
from typing import Any

import httpx
import pytest
from auth_helpers import (
    CONSENT,
    CSRF,
    PHONE_A,
    PHONE_B,
    PHONE_C,
    Rig,
    login,
    make_rig,
    tiny_pdf,
)
from guidance_api.deps import SESSION_COOKIE

VERIFY = "/v1/auth/otp/verify"
REQUEST = "/v1/auth/otp/request"


def token_of(r: httpx.Response) -> str:
    """The session token from the Set-Cookie header (browser flow)."""
    m = re.search(rf"{re.escape(SESSION_COOKIE)}=([^;]+)", r.headers["set-cookie"])
    assert m is not None
    return m.group(1)


def cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def native_token(rig: Rig, c: httpx.AsyncClient, phone: str = PHONE_A) -> str:
    r = await login(rig, c, phone, native=True)
    assert r.status_code == 200
    return str(r.json()["token"])


# -- happy path --------------------------------------------------------------------------------


async def test_full_flow_cookie_then_logout() -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await login(rig, c)
        assert r.status_code == 200
        body = r.json()
        assert body["new_user"] is True and body["user_id"].startswith("usr_")
        assert "token" not in body  # browsers get the cookie only, never the token in the body
        tok = token_of(r)
        assert tok.startswith("gs_")

        me = await c.get("/v1/auth/me", headers=cookie(tok))
        assert me.status_code == 200 and me.json() == {"user_id": body["user_id"]}

        up = await c.post(
            "/v1/documents?kind=policy",
            content=tiny_pdf(),
            headers={**cookie(tok), **CSRF, "Content-Type": "application/pdf"},
        )
        assert up.status_code == 202
        listed = await c.get("/v1/documents", headers=cookie(tok))
        assert [d["id"] for d in listed.json()["documents"]] == [up.json()["id"]]

        out = await c.post("/v1/auth/logout", headers={**cookie(tok), **CSRF})
        assert out.status_code == 200
        assert (await c.get("/v1/auth/me", headers=cookie(tok))).status_code == 401
        assert (await c.get("/v1/documents", headers=cookie(tok))).status_code == 401


async def test_full_flow_bearer_for_native_client() -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await login(rig, c, native=True)
        assert r.status_code == 200
        assert "set-cookie" not in r.headers  # token travels once, not twice
        tok = r.json()["token"]
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 200
        # No CSRF headers are needed (or checked) on the bearer path.
        up = await c.post(
            "/v1/documents?kind=policy",
            content=tiny_pdf(),
            headers={**bearer(tok), "Content-Type": "application/pdf"},
        )
        assert up.status_code == 202
        assert (await c.post("/v1/auth/logout", headers=bearer(tok))).status_code == 200
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 401


async def test_relogin_gets_same_user_new_token_and_revokes_presented_session() -> None:
    rig = make_rig()
    async with rig.client() as c:
        first = await login(rig, c, native=True)
        t1 = first.json()["token"]
        second = await c.post(REQUEST, json={"phone": PHONE_A})
        assert second.status_code == 202
        rig.clock.advance(seconds=61)
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        r = await c.post(
            VERIFY,
            json={"phone": PHONE_A, "code": code},  # existing user: consent not needed again
            headers={**bearer(t1), "X-Client": "native"},
        )
        assert r.status_code == 200 and r.json()["new_user"] is False
        assert r.json()["user_id"] == first.json()["user_id"]
        assert r.json()["token"] != t1
        assert (await c.get("/v1/auth/me", headers=bearer(t1))).status_code == 401
        assert (await c.get("/v1/auth/me", headers=bearer(r.json()["token"]))).status_code == 200


async def test_cookie_attributes_in_local_and_test_env() -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await login(rig, c)
    raw = r.headers["set-cookie"]
    low = raw.lower()
    assert raw.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in low and "samesite=strict" in low and "path=/" in low
    assert "domain" not in low
    assert "secure" in low  # always: browsers drop a __Host- cookie without it (Slice 8, R3)
    assert "max-age=" in low
    assert r.headers["cache-control"] == "no-store"


def test_secure_cookie_flag_is_set_in_every_environment() -> None:
    from auth_helpers import make_settings
    from guidance_api.deps import AuthRuntime
    from guidance_auth import InMemoryOtpSender
    from guidance_core import Settings

    base = AuthRuntime(make_settings(), InMemoryOtpSender())
    assert base.secure_cookie is True
    staging = Settings.model_construct(env="staging")
    assert AuthRuntime(staging, InMemoryOtpSender()).secure_cookie is True


# -- request: always the same answer -----------------------------------------------------------


def _strip(r: httpx.Response) -> tuple[int, Any, dict[str, str]]:
    headers = {
        k: v for k, v in r.headers.items() if k not in ("x-request-id", "date", "content-length")
    }
    return r.status_code, r.json(), headers


async def test_request_response_is_identical_for_every_outcome() -> None:
    rig = make_rig(otp_requests_per_number_hour=2, otp_daily_sms_budget=4)
    async with rig.client() as c:
        await login(rig, c, PHONE_A)  # PHONE_A is now a registered user
        fresh = _strip(await c.post(REQUEST, json={"phone": PHONE_B}))  # unknown number
        known_cooldown = _strip(await c.post(REQUEST, json={"phone": PHONE_A}))  # cooldown
        rig.clock.advance(seconds=61)
        known_ok = _strip(await c.post(REQUEST, json={"phone": PHONE_A}))  # 2nd in hour: allowed
        rig.clock.advance(seconds=61)
        limited = _strip(await c.post(REQUEST, json={"phone": PHONE_A}))  # over hourly cap
        await c.post(REQUEST, json={"phone": PHONE_C})
        budget = _strip(await c.post(REQUEST, json={"phone": "+919999000004"}))  # global budget
    assert fresh == known_cooldown == known_ok == limited == budget
    assert fresh[0] == 202 and fresh[1] == {"status": "accepted", "retry_after": 60}


async def test_nothing_is_sent_when_limited() -> None:
    rig = make_rig(otp_requests_per_number_hour=1)
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        sent = len(rig.sender.sent)
        for _ in range(3):  # cooldown, then hourly cap
            await c.post(REQUEST, json={"phone": PHONE_A})
            rig.clock.advance(seconds=61)
    assert sent == 1 and len(rig.sender.sent) == 1


async def test_global_budget_exhausted_sends_nothing_but_still_202() -> None:
    rig = make_rig(otp_daily_sms_budget=1)
    async with rig.client() as c:
        a = await c.post(REQUEST, json={"phone": PHONE_A})
        b = await c.post(REQUEST, json={"phone": PHONE_B})
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert len(rig.sender.sent) == 1


async def test_per_ip_cap_limits_across_numbers() -> None:
    rig = make_rig(otp_requests_per_ip_hour=2)
    async with rig.client() as c:
        for p in (PHONE_A, PHONE_B, PHONE_C):
            assert (await c.post(REQUEST, json={"phone": p})).status_code == 202
    assert len(rig.sender.sent) == 2


@pytest.mark.parametrize(
    "phone",
    [
        "",
        "12345",
        "+14155550123",
        "+91 12345 67890",
        "98765432101",
        "abcdefghij",
        "+91" + "9" * 11,
        "9" * 40,
    ],
)
async def test_invalid_phone_is_422_before_any_state_change(phone: str) -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await c.post(REQUEST, json={"phone": phone})
        v = await c.post(VERIFY, json={"phone": phone, "code": "123456"})
    assert r.status_code == v.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert phone and phone not in r.text or phone == ""
    assert not rig.store.challenges and not rig.store.audit and not rig.sender.sent


@pytest.mark.parametrize("phone", ["+91 99990 00001", "09999000001", "919999000001", "9999000001"])
async def test_phone_formats_normalise_to_one_identity(phone: str) -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": phone})
    assert rig.sender.last_code(PHONE_A) is not None


# -- verify: generic failure, lockout, replay, expiry ------------------------------------------


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


async def test_every_verify_failure_is_the_same_generic_401() -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        assert code is not None
        bodies = []
        # wrong code, unknown number (no challenge at all), non-numeric code
        for payload in (
            {"phone": PHONE_A, "code": wrong(code)},
            {"phone": PHONE_B, "code": "123456"},
            {"phone": PHONE_A, "code": "abcdef"},
            {"phone": PHONE_A, "code": ""},
        ):
            r = await c.post(VERIFY, json=payload)
            assert r.status_code == 401
            assert r.headers["content-type"].startswith("application/problem+json")
            b = r.json()
            b.pop("request_id")
            bodies.append(b)
    assert all(b == bodies[0] for b in bodies)
    assert bodies[0]["type"] == "urn:guidance:error:invalid_or_expired_code"


async def test_lockout_after_five_wrong_codes_then_right_code_fails() -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        assert code is not None
        for _ in range(5):
            r = await c.post(VERIFY, json={"phone": PHONE_A, "code": wrong(code)})
            assert r.status_code == 401
        good = await c.post(VERIFY, json={"phone": PHONE_A, "code": code, "consent": CONSENT})
    assert good.status_code == 401
    assert good.json()["type"] == "urn:guidance:error:invalid_or_expired_code"
    assert not rig.store.sessions and not rig.store.users


async def test_replay_of_consumed_code_fails() -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await login(rig, c)
        assert r.status_code == 200
        code = rig.sender.last_code(PHONE_A)
        again = await c.post(VERIFY, json={"phone": PHONE_A, "code": code, "consent": CONSENT})
    assert again.status_code == 401


async def test_expired_code_fails() -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        rig.clock.advance(seconds=301)
        r = await c.post(VERIFY, json={"phone": PHONE_A, "code": code, "consent": CONSENT})
    assert r.status_code == 401


async def test_number_lock_after_ten_failures_in_an_hour_blocks_even_the_right_code() -> None:
    rig = make_rig(otp_verify_per_ip_15min=1000)
    async with rig.client() as c:
        for _ in range(2):  # two challenges x five failures
            await c.post(REQUEST, json={"phone": PHONE_A})
            code = rig.sender.last_code(PHONE_A)
            assert code is not None
            for _ in range(5):
                await c.post(VERIFY, json={"phone": PHONE_A, "code": wrong(code)})
            rig.clock.advance(seconds=61)
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        r = await c.post(VERIFY, json={"phone": PHONE_A, "code": code, "consent": CONSENT})
    assert r.status_code == 401 and not rig.store.sessions


async def test_per_ip_verify_throttle() -> None:
    rig = make_rig(otp_verify_per_ip_15min=3)
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        assert code is not None
        for _ in range(3):
            await c.post(VERIFY, json={"phone": PHONE_B, "code": "123456"})
        r = await c.post(VERIFY, json={"phone": PHONE_A, "code": code, "consent": CONSENT})
    assert r.status_code == 401 and not rig.store.sessions


# -- consent (D12) -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "consent",
    [
        None,
        {"version": "dev-unreviewed-0", "accepted": False},
        {"version": "old", "accepted": True},
    ],
)
async def test_first_signup_requires_consent_and_stores_nothing(consent: Any) -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        payload: dict[str, Any] = {"phone": PHONE_A, "code": code}
        if consent is not None:
            payload["consent"] = consent
        r = await c.post(VERIFY, json=payload)
    assert r.status_code == 422
    assert r.json()["type"] == "urn:guidance:error:consent_required"
    assert not rig.store.users and not rig.store.sessions
    assert "set-cookie" not in r.headers


async def test_consent_version_is_stored_from_settings_not_from_the_client() -> None:
    rig = make_rig(consent_version="v-test-1")
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
        code = rig.sender.last_code(PHONE_A)
        r = await c.post(
            VERIFY,
            json={
                "phone": PHONE_A,
                "code": code,
                "consent": {"version": "v-test-1", "accepted": True},
            },
        )
    assert r.status_code == 200
    (user,) = rig.store.users.values()
    assert user["cv"] == "v-test-1"


# -- sessions ----------------------------------------------------------------------------------


async def test_idle_expiry_and_sliding_touch() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c)
        rig.clock.advance(hours=23)
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 200  # touches
        rig.clock.advance(hours=23)  # 46h after login but only 23h since last seen
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 200
        rig.clock.advance(hours=25)
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 401


async def test_absolute_expiry_even_when_active() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c)
        for _ in range(6):
            rig.clock.advance(hours=23)
            assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 200
        rig.clock.advance(days=3)  # 7 days passed since login
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 401


async def test_last_seen_is_touched_at_most_every_five_minutes() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c)
        for _ in range(5):
            await c.get("/v1/auth/me", headers=bearer(tok))
        assert getattr(rig.store, "touches", 0) == 0
        rig.clock.advance(minutes=6)
        for _ in range(5):
            await c.get("/v1/auth/me", headers=bearer(tok))
        assert rig.store.touches == 1  # type: ignore[attr-defined]


async def test_logout_all_kills_other_sessions() -> None:
    rig = make_rig()
    async with rig.client() as c:
        t1 = await native_token(rig, c)
        rig.clock.advance(seconds=61)
        # A second device: log in again WITHOUT presenting the first session.
        t2 = await native_token(rig, c)
        assert t1 != t2
        assert (await c.get("/v1/auth/me", headers=bearer(t1))).status_code == 200
        r = await c.post("/v1/auth/logout-all", headers=bearer(t2))
        assert r.status_code == 200 and r.json()["sessions_revoked"] == 2
        assert (await c.get("/v1/auth/me", headers=bearer(t1))).status_code == 401
        assert (await c.get("/v1/auth/me", headers=bearer(t2))).status_code == 401


async def test_user_cannot_read_another_users_document() -> None:
    rig = make_rig()
    async with rig.client() as c:
        ta = await native_token(rig, c, PHONE_A)
        tb = await native_token(rig, c, PHONE_B)
        up = await c.post(
            "/v1/documents?kind=policy",
            content=tiny_pdf(),
            headers={**bearer(ta), "Content-Type": "application/pdf"},
        )
        doc = up.json()["id"]
        assert (await c.get(f"/v1/documents/{doc}", headers=bearer(tb))).status_code == 404
        assert (await c.get(f"/v1/documents/{doc}", headers=bearer(ta))).status_code == 200


# -- credential handling -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer gs_nope"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic Zm9vOmJhcg=="},
        {"Authorization": "Bearer " + "x" * 500},
        {"Cookie": f"{SESSION_COOKIE}=gs_unknown"},
        {"X-Test-User-Id": "user-a"},  # stub header only, stub disabled
    ],
)
async def test_all_credential_failures_are_the_same_generic_401(headers: dict[str, str]) -> None:
    rig = make_rig()
    async with rig.client() as c:
        r = await c.get("/v1/auth/me", headers=headers)
    assert r.status_code == 401
    b = r.json()
    assert b["type"] == "urn:guidance:error:unauthenticated"
    assert b["detail"] == "Authentication is required."


async def test_bearer_wins_and_the_cookie_is_ignored() -> None:
    rig = make_rig()
    async with rig.client() as c:
        good = await native_token(rig, c)
        # Valid cookie but invalid bearer: bearer wins, so 401 (no fallback to the cookie).
        r = await c.get("/v1/auth/me", headers={**bearer("gs_bad"), **cookie(good)})
        assert r.status_code == 401
        # Invalid cookie but valid bearer: fine.
        r2 = await c.get("/v1/auth/me", headers={**bearer(good), **cookie("gs_bad")})
        assert r2.status_code == 200


async def test_stub_header_does_not_override_a_real_session() -> None:
    rig = make_rig(allow_stub_identity=True)
    async with rig.client() as c:
        tok = await native_token(rig, c)
        me = (
            await c.get("/v1/auth/me", headers={**bearer(tok), "X-Test-User-Id": "user-evil"})
        ).json()
        assert me["user_id"].startswith("usr_")
        assert (
            await c.get("/v1/auth/me", headers={**bearer("gs_bad"), "X-Test-User-Id": "user-evil"})
        ).status_code == 401


async def test_stub_identity_only_when_enabled_in_a_dev_env() -> None:
    from guidance_api.deps import stub_identity_allowed
    from guidance_core import Settings

    for env, flag, expected in [
        ("local", True, True),
        ("test", True, True),
        ("local", False, False),
        ("test", False, False),
        ("staging", True, False),
        ("prod", True, False),
    ]:
        s = Settings.model_construct(env=env, allow_stub_identity=flag)
        assert stub_identity_allowed(s) is expected, (env, flag)
    rig = make_rig(allow_stub_identity=True)
    async with rig.client() as c:
        r = await c.get("/v1/auth/me", headers={"X-Test-User-Id": "user-a"})
        assert r.status_code == 200 and r.json() == {"user_id": "user-a"}
        # The stub has no session, so session routes refuse it.
        assert (
            await c.post("/v1/auth/logout", headers={"X-Test-User-Id": "user-a"})
        ).status_code == 401


# -- CSRF (cookie path only) -------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {},  # neither header
        {"X-Requested-With": "guidance"},  # no Origin
        {"Origin": "http://localhost:3000"},  # no custom header
        {"X-Requested-With": "guidance", "Origin": "https://evil.example"},
        {"X-Requested-With": "XMLHttpRequest", "Origin": "http://localhost:3000"},
        {"X-Requested-With": "guidance", "Origin": "null"},
    ],
)
async def test_csrf_failures_on_the_cookie_path(extra: dict[str, str]) -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = token_of(await login(rig, c))
        r = await c.post("/v1/auth/logout", headers={**cookie(tok), **extra})
        assert r.status_code == 403
        assert r.json()["type"] == "urn:guidance:error:csrf_failed"
        # The session survived the forged request.
        assert (await c.get("/v1/auth/me", headers=cookie(tok))).status_code == 200
        up = await c.post(
            "/v1/documents?kind=policy",
            content=tiny_pdf(),
            headers={**cookie(tok), **extra, "Content-Type": "application/pdf"},
        )
        assert up.status_code == 403 and not rig.blobs.data


async def test_csrf_not_required_for_safe_methods_or_bearer() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = token_of(await login(rig, c))
        assert (await c.get("/v1/documents", headers=cookie(tok))).status_code == 200
        t2 = await native_token(rig, c, PHONE_B)
        assert (await c.post("/v1/auth/logout", headers=bearer(t2))).status_code == 200


# -- client IP and proxies ---------------------------------------------------------------------


def _ip_hashes(rig: Rig) -> set[str | None]:
    return {ip for ev, _u, ip, _o, _at in rig.store.audit if ev == "otp_requested"}


async def test_forwarded_header_ignored_without_trusted_proxy() -> None:
    rig = make_rig(otp_requests_per_ip_hour=1)
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A}, headers={"X-Forwarded-For": "198.51.100.1"})
        await c.post(REQUEST, json={"phone": PHONE_B}, headers={"X-Forwarded-For": "198.51.100.2"})
    assert len(rig.sender.sent) == 1  # both counted against the socket peer


async def test_trusted_proxy_takes_nth_entry_from_the_right() -> None:
    rig = make_rig(trusted_proxy_hops=1, otp_requests_per_ip_hour=1)
    async with rig.client() as c:
        # The client-controlled left entries are ignored; the last one is what the proxy saw.
        h1 = {"X-Forwarded-For": "6.6.6.6, 198.51.100.1"}
        h2 = {"X-Forwarded-For": "7.7.7.7, 198.51.100.2"}
        await c.post(REQUEST, json={"phone": PHONE_A}, headers=h1)
        await c.post(REQUEST, json={"phone": PHONE_B}, headers=h2)
    assert len(rig.sender.sent) == 2
    assert len(_ip_hashes(rig)) == 2


async def test_trusted_proxy_spoofing_the_left_side_does_not_change_the_hash() -> None:
    rig = make_rig(trusted_proxy_hops=1)
    async with rig.client() as c:
        await c.post(
            REQUEST, json={"phone": PHONE_A}, headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.9"}
        )
        rig.clock.advance(seconds=61)
        await c.post(
            REQUEST, json={"phone": PHONE_A}, headers={"X-Forwarded-For": "2.2.2.2, 198.51.100.9"}
        )
    assert len(_ip_hashes(rig)) == 1


async def test_trusted_proxy_with_too_short_or_garbage_header_falls_back_to_the_peer() -> None:
    rig = make_rig(trusted_proxy_hops=2)
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A}, headers={"X-Forwarded-For": "198.51.100.9"})
        await c.post(
            REQUEST, json={"phone": PHONE_B}, headers={"X-Forwarded-For": "not-an-ip, also-not"}
        )
        await c.post(REQUEST, json={"phone": PHONE_C})
    assert len(_ip_hashes(rig)) == 1


async def test_ip_is_stored_only_as_a_keyed_hash() -> None:
    rig = make_rig()
    async with rig.client() as c:
        await c.post(REQUEST, json={"phone": PHONE_A})
    (ip_hash,) = _ip_hashes(rig)
    assert (
        ip_hash is not None
        and "203.0.113.5" not in ip_hash
        and re.fullmatch(r"[0-9a-f]{32}", ip_hash)
    )
    assert all("203.0.113.5" not in str(row) for row in rig.store.audit)


# -- no secrets in logs or error bodies --------------------------------------------------------


async def test_no_phone_code_or_token_in_logs_or_bodies(caplog: pytest.LogCaptureFixture) -> None:
    rig = make_rig()
    secrets: list[str] = []
    bodies: list[str] = []
    with caplog.at_level(logging.DEBUG):
        async with rig.client() as c:
            for r in (
                await c.post(REQUEST, json={"phone": PHONE_A}),
                await c.post(REQUEST, json={"phone": "+14155550123"}),
                await c.post(VERIFY, json={"phone": PHONE_A, "code": "135790"}),
            ):
                bodies.append(r.text)
            code = rig.sender.last_code(PHONE_A)
            assert code is not None
            ok = await c.post(
                VERIFY,
                json={"phone": PHONE_A, "code": code, "consent": CONSENT},
                headers={"X-Client": "native"},
            )
            tok = ok.json()["token"]
            secrets += [code, tok]
            bodies.append((await c.get("/v1/auth/me", headers=bearer("gs_wrong_token_value"))).text)
            await c.post("/v1/auth/logout", headers=bearer(tok))
            bodies.append((await c.get("/v1/auth/me", headers=bearer(tok))).text)
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "otp_request" in logged
    digits = PHONE_A.removeprefix("+91")
    for needle in [PHONE_A, digits, "135790", "wrong_token_value", "203.0.113.5", *secrets]:
        assert needle not in logged, needle
    for body in bodies:
        for needle in [PHONE_A, digits, "135790", "wrong_token_value", *secrets]:
            assert needle not in body
    # Audit rows carry no phone, code or token either.
    flat = str(rig.store.audit)
    for needle in [PHONE_A, digits, *secrets]:
        assert needle not in flat


async def test_storage_failure_is_a_generic_503_without_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = make_rig()
    rig.store.fail = True
    with caplog.at_level(logging.DEBUG):
        async with rig.client() as c:
            r = await c.post(REQUEST, json={"phone": PHONE_A})
            v = await c.post(VERIFY, json={"phone": PHONE_A, "code": "123456"})
            m = await c.get("/v1/auth/me", headers=bearer("gs_abc"))
    for resp in (r, v, m):
        assert resp.status_code == 503
        assert "hunter2" not in resp.text and PHONE_A not in resp.text
    assert "hunter2" not in caplog.text and PHONE_A not in caplog.text


async def test_sender_failure_still_answers_202_and_logs_no_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = make_rig()

    class Broken:
        dev_only = True

        def send(self, e164: str, code: str, *, purpose: str) -> None:
            raise RuntimeError(f"smtp down for {e164} {code}")

    rig.app.state.auth.sender = Broken()
    with caplog.at_level(logging.DEBUG):
        async with rig.client() as c:
            r = await c.post(REQUEST, json={"phone": PHONE_A})
    assert r.status_code == 202
    assert PHONE_A not in caplog.text and "smtp down" not in caplog.text


# -- account deletion --------------------------------------------------------------------------


async def _with_doc(rig: Rig, c: httpx.AsyncClient, tok: str) -> str:
    up = await c.post(
        "/v1/documents?kind=policy",
        content=tiny_pdf(),
        headers={**bearer(tok), "Content-Type": "application/pdf"},
    )
    assert up.status_code == 202
    return str(up.json()["id"])


async def test_account_deletion_removes_documents_and_blobs_and_second_call_is_401() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c, PHONE_A)
        other = await native_token(rig, c, PHONE_B)
        await _with_doc(rig, c, tok)
        await _with_doc(rig, c, other)
        assert len(rig.docs.rows) == 2 and len(rig.blobs.data) == 2
        r = await c.delete("/v1/auth/account", headers=bearer(tok))
        assert r.status_code == 200 and r.json() == {"status": "deleted"}
        assert len(rig.docs.rows) == 1 and len(rig.blobs.data) == 1  # B's survives
        assert (await c.delete("/v1/auth/account", headers=bearer(tok))).status_code == 401
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 401
        assert (await c.get("/v1/auth/me", headers=bearer(other))).status_code == 200
    assert len(rig.store.users) == 1
    assert any(ev == "account_deleted" for ev, *_ in rig.store.audit)


async def test_account_deletion_needs_a_fresh_reverification() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c)
        rig.clock.advance(minutes=6)
        r = await c.delete("/v1/auth/account", headers=bearer(tok))
        assert r.status_code == 401
        assert r.json()["type"] == "urn:guidance:error:reauth_required"
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 200  # untouched
        rig.clock.advance(seconds=61)
        fresh = await native_token(rig, c)  # re-verify = new session with a fresh proof
        assert (await c.delete("/v1/auth/account", headers=bearer(fresh))).status_code == 200


async def test_account_deletion_over_cookie_needs_csrf() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = token_of(await login(rig, c))
        assert (await c.delete("/v1/auth/account", headers=cookie(tok))).status_code == 403
        assert (
            await c.delete("/v1/auth/account", headers={**cookie(tok), **CSRF})
        ).status_code == 200


async def test_interrupted_erasure_is_finished_by_the_next_login() -> None:
    rig = make_rig()
    async with rig.client() as c:
        tok = await native_token(rig, c)
        await _with_doc(rig, c, tok)
        original = rig.store.erase_user
        calls = {"n": 0}

        async def flaky(user_id: str, *, now: Any = None) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash mid erasure")
            await original(user_id, now=now)

        rig.store.erase_user = flaky  # type: ignore[method-assign]
        r = await c.delete("/v1/auth/account", headers=bearer(tok))
        assert r.status_code == 503
        assert not rig.docs.rows and not rig.blobs.data  # documents already gone
        assert (await c.get("/v1/auth/me", headers=bearer(tok))).status_code == 401  # logged out
        rig.clock.advance(seconds=61)
        again = await login(rig, c)  # the retry: finishes erasure, answers the generic 401
        assert again.status_code == 401
        assert not rig.store.users
        rig.clock.advance(seconds=61)
        fresh = await login(rig, c)  # and now a brand new empty account can be created
        assert fresh.status_code == 200 and fresh.json()["new_user"] is True


# -- Retry-After -------------------------------------------------------------------------------


async def test_too_many_requests_error_carries_retry_after() -> None:
    from guidance_core import TooManyRequestsError

    rig = make_rig()

    @rig.app.get("/_t/slow")
    async def slow() -> None:
        raise TooManyRequestsError(retry_after_seconds=42)

    async with rig.client() as c:
        r = await c.get("/_t/slow")
    assert r.status_code == 429
    assert r.headers["retry-after"] == "42"
    assert r.headers["content-type"].startswith("application/problem+json")
