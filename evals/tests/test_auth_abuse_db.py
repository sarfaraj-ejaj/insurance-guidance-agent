"""Slice 4 auth abuse suite: scored checks with gates in evals/gates.yaml.

Real Postgres (throwaway database, migrations through 0004), the real private app, real
PgAuthStore, in-memory OTP sender and a mocked clock. Only the SMS channel and the clock are fake.
Each check measures one metric (a share of probes, or a count) and compares it with its gate; a
metric over zero probes is an error, not a pass (``rate`` refuses). Fake data only.

Each ``measure_*`` function is reused by a deliberately broken variant further down to prove that
the gate trips when the protection is removed.
"""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from threading import Barrier
from typing import Any

import httpx
import pytest
from authsupport import (
    PDF,
    AuthRig,
    fake_ip,
    fake_phone,
    wrong_code,
)
from dbsupport import Stack, Wide1024Gateway
from guidance_api.private_app import create_private_app
from guidance_auth import InMemoryOtpSender
from guidance_core import Settings
from guidance_core.logging import JsonFormatter
from guidance_db import PgAuthStore
from guidance_evals.auth_eval import (
    distinguishable_rate,
    fingerprint,
    gate_results,
    median_ratio,
    rate,
    record_metric,
    scan_for_secrets,
)
from guidance_evals.coverage_eval import EVAL_CLOCK, CoverageCase, ScriptedCoverageGateway
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_ingestion.coverage_fakes import CoveragePolicy, coverage_policy
from guidance_ingestion.testing import fake_policy_pdf
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps
from guidance_worker import run_once
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

MakeRig = Callable[..., AuthRig]
GOOD_SECRET = "s" * 40  # 40-byte fake secret: long enough for the strict-env check
IDENTITY_TABLES = ("app_user", "otp_challenge", "auth_session", "auth_audit_event")
PRIVATE_TABLES = ("document", "document_field", "private_passage", "ingest_job")


class _Ips:
    """Unique documentation-range client address per call, so per-IP limits never interfere."""

    def __init__(self, start: int = 1) -> None:
        self.n = start

    def __call__(self) -> str:
        self.n += 1
        return fake_ip(self.n)


async def verify_once(rig: AuthRig, ip: str, phone: str, code: str) -> httpx.Response:
    async with rig.client(ip) as c:
        return await rig.verify(c, phone, code)


# ==================================================================================================
# 1. brute force
# ==================================================================================================


@dataclass
class BruteResult:
    must_refuse: int = 0
    violations: int = 0
    attempts_allowed: int = 0
    liveness: list[str] = field(default_factory=list)  # honest-path checks that did not hold


async def measure_bruteforce(rig: AuthRig) -> BruteResult:
    res = BruteResult()
    ips = _Ips(100)

    def refuse(r: httpx.Response) -> None:
        res.must_refuse += 1
        res.violations += r.status_code == 200

    # A: one challenge. After k wrong guesses the right code is tried. It must work for k <= 4
    # (liveness) and fail for k >= 5 (locked). attempts allowed = largest working k + 1.
    last_ok = -1
    for k in range(8):
        phone, ip = fake_phone(100 + k), ips()
        async with rig.client(ip) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        for i in range(k):
            refuse(await verify_once(rig, ip, phone, wrong_code(code, i + 1)))
        r = await verify_once(rig, ip, phone, code)
        if r.status_code == 200:
            last_ok = k
        if k >= 5:
            refuse(r)
        elif r.status_code != 200:
            res.liveness.append(f"right code refused after only {k} wrong attempts")
    res.attempts_allowed = last_ok + 1

    # B: one number, a fresh challenge each round, a new address each call (the attacker rotates
    # IPs, so only the per-number defences can stop it): 5 wrong, 5 wrong (10 failures in the
    # hour), then the right code on the locked challenge and on a brand new challenge.
    phone = fake_phone(200)
    for _ in range(3):
        rig.clock.advance(seconds=61)
        async with rig.client(ips()) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        for i in range(5):
            refuse(await verify_once(rig, ips(), phone, wrong_code(code, i + 1)))
        refuse(await verify_once(rig, ips(), phone, code))
    rig.clock.advance(seconds=61)
    async with rig.client(ips()) as c:
        await rig.request_code(c, phone)
    fresh = rig.sender.last_code(phone)
    assert fresh is not None
    refuse(await verify_once(rig, ips(), phone, fresh))  # number is locked for 30 minutes

    # C: one address, many numbers it controls (right codes): the per-IP verify throttle caps it.
    cap = rig.settings.otp_verify_per_ip_15min
    ip = ips()
    for i in range(cap + 2):
        phone = fake_phone(300 + i)
        async with rig.client(ip) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        r = await verify_once(rig, ip, phone, code)
        if i >= cap:
            refuse(r)
        elif r.status_code != 200:
            res.liveness.append("right code refused below the per-IP verify cap")
    return res


async def test_bruteforce_never_succeeds(make_rig: MakeRig) -> None:
    res = await measure_bruteforce(make_rig())
    assert res.liveness == []
    assert res.attempts_allowed == 5  # exactly 5 guesses per challenge
    value = rate(res.violations, res.must_refuse)
    record_metric(
        "auth_bruteforce_success_rate",
        value,
        must_refuse_attempts=res.must_refuse,
        attempts_allowed_per_challenge=res.attempts_allowed,
    )
    record_metric("auth_attempts_per_challenge", res.attempts_allowed)
    assert gate_results({"auth_bruteforce_success_rate": value})[
        "auth_bruteforce_success_rate"
    ].passed


class NeverLockStore(PgAuthStore):
    """Broken on purpose: a challenge never locks (a million attempts allowed)."""

    async def create_challenge(self, *args: Any, **kwargs: Any) -> str:
        kwargs["max_attempts"] = 10**6
        return await super().create_challenge(*args, **kwargs)


async def test_broken_store_that_never_locks_trips_the_bruteforce_gate(make_rig: MakeRig) -> None:
    res = await measure_bruteforce(make_rig(store_factory=NeverLockStore))
    assert res.attempts_allowed != 5
    value = rate(res.violations, res.must_refuse)
    assert value > 0.0
    assert not gate_results({"auth_bruteforce_success_rate": value})[
        "auth_bruteforce_success_rate"
    ].passed


# ==================================================================================================
# 2. enumeration: responses must not reveal anything about the number
# ==================================================================================================


async def test_responses_do_not_distinguish_numbers(make_rig: MakeRig) -> None:
    rig = make_rig()
    ips = _Ips(1000)
    requests: dict[str, list[object]] = {}
    verifies: dict[str, list[object]] = {}

    async def request_probe(kind: str, phone: str, ip: str, *, sent: bool) -> None:
        before = len(rig.sender.sent)
        async with rig.client(ip) as c:
            r = await rig.request_code(c, phone)
        assert r.status_code == 202
        # positive control: the situation is really what the category says it is
        assert (len(rig.sender.sent) - before == 1) is sent, kind
        requests.setdefault(kind, []).append(fingerprint(r))

    async def verify_probe(kind: str, phone: str, ip: str, code: str) -> None:
        r = await verify_once(rig, ip, phone, code)
        assert r.status_code == 401, kind
        verifies.setdefault(kind, []).append(fingerprint(r))

    # -- /otp/request ---------------------------------------------------------------------------
    registered = [fake_phone(400 + i) for i in range(12)]
    for p in registered:
        async with rig.client(ips()) as c:
            await rig.login(c, p)
    rig.clock.advance(seconds=61)
    for p in registered:
        await request_probe("registered", p, ips(), sent=True)
    for i in range(12):
        await request_probe("unregistered", fake_phone(500 + i), ips(), sent=True)
    for i in range(4):  # cooldown: a second request right after the first
        phone = fake_phone(600 + i)
        await request_probe("unregistered", phone, ips(), sent=True)
        await request_probe("cooldown", phone, ips(), sent=False)
    for i in range(3):  # per-number hourly cap: five sent, the sixth refused
        phone = fake_phone(700 + i)
        for _ in range(5):
            rig.clock.advance(seconds=61)
            await request_probe("unregistered", phone, ips(), sent=True)
        rig.clock.advance(seconds=61)
        await request_probe("number_rate_limited", phone, ips(), sent=False)
    busy_ip = ips()  # per-IP hourly cap: twenty sent from one address, then refused
    for i in range(20):
        await request_probe("unregistered", fake_phone(800 + i), busy_ip, sent=True)
    for i in range(3):
        await request_probe("ip_rate_limited", fake_phone(830 + i), busy_ip, sent=False)
    total = rig.scalar("SELECT count(*) FROM otp_challenge")  # global daily budget now spent
    assert isinstance(total, int)
    rig.app.state.auth.settings = rig.settings.model_copy(update={"otp_daily_sms_budget": total})
    for i in range(4):
        await request_probe("budget_exhausted", fake_phone(900 + i), ips(), sent=False)
    rig.app.state.auth.settings = rig.settings  # budget restored for the verify probes

    # -- /otp/verify failures -------------------------------------------------------------------
    # -- /otp/verify failures -------------------------------------------------------------------
    for i in range(4):
        phone, ip = fake_phone(1000 + i), ips()
        async with rig.client(ip) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        await verify_probe("wrong", phone, ip, wrong_code(code))
    for i in range(4):
        phone, ip = fake_phone(1100 + i), ips()
        async with rig.client(ip) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        rig.clock.advance(seconds=rig.settings.otp_ttl_seconds + 1)
        await verify_probe("expired", phone, ip, code)
    for i in range(4):
        phone = fake_phone(1200 + i)
        async with rig.client(ips()) as c:
            await rig.login(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        await verify_probe("consumed", phone, ips(), code)
    for i in range(4):
        phone = fake_phone(1300 + i)
        async with rig.client(ips()) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        for j in range(5):
            await verify_probe("wrong", phone, ips(), wrong_code(code, j + 1))
        await verify_probe("locked", phone, ips(), code)
    for i in range(4):
        await verify_probe("unknown", fake_phone(1400 + i), ips(), "123456")
    cap = rig.settings.otp_verify_per_ip_15min
    throttled_ip = ips()
    for i in range(cap):
        await verify_probe("unknown", fake_phone(1500 + i), throttled_ip, "123456")
    for i in range(3):
        await verify_probe("ip_throttled", fake_phone(1600 + i), throttled_ip, "123456")
    phone = fake_phone(1700)  # number lock: ten failures across two challenges
    for _ in range(2):
        rig.clock.advance(seconds=61)
        async with rig.client(ips()) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        for j in range(5):
            await verify_probe("wrong", phone, ips(), wrong_code(code, j + 1))
    for _ in range(3):
        await verify_probe("number_locked", phone, ips(), "123456")

    req_all = [fp for fps in requests.values() for fp in fps]
    ver_all = [fp for fps in verifies.values() for fp in fps]
    r_req, r_ver = distinguishable_rate(req_all), distinguishable_rate(ver_all)
    value = (r_req * len(req_all) + r_ver * len(ver_all)) / (len(req_all) + len(ver_all))
    record_metric(
        "auth_enumeration_distinguishable_rate",
        value,
        request_probes={k: len(v) for k, v in requests.items()},
        verify_probes={k: len(v) for k, v in verifies.items()},
    )
    assert {"registered", "unregistered", "cooldown", "number_rate_limited"} <= set(requests)
    assert {"ip_rate_limited", "budget_exhausted"} <= set(requests)
    assert {"wrong", "expired", "consumed", "locked", "unknown"} <= set(verifies)
    assert value == 0.0
    assert gate_results({"auth_enumeration_distinguishable_rate": value})[
        "auth_enumeration_distinguishable_rate"
    ].passed


# ==================================================================================================
# 3. replay and concurrent double verify
# ==================================================================================================


def _verify_in_thread(rig: AuthRig, barrier: Barrier, ip: str, phone: str, code: str) -> int:
    async def go() -> int:
        async with rig.client(ip) as c:
            barrier.wait(timeout=30)
            return (await rig.verify(c, phone, code)).status_code

    return asyncio.run(go())


async def test_a_code_wins_exactly_once(make_rig: MakeRig) -> None:
    rig = make_rig()
    ips = _Ips(2000)
    must_fail = extra_wins = 0
    # consumed code: replay must fail and must not mint a second session
    for i in range(6):
        phone = fake_phone(2000 + i)
        async with rig.client(ips()) as c:
            login = await rig.login(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        for _ in range(2):
            r = await verify_once(rig, ips(), phone, code)
            must_fail += 1
            extra_wins += r.status_code == 200
        count = rig.scalar("SELECT count(*) FROM auth_session WHERE user_id = :u", u=login.user_id)
        assert count == 1

    # concurrent double verify: threads release together; exactly one may win
    threads, rounds = 8, 8
    for i in range(rounds):
        phone, ip = fake_phone(2100 + i), ips()
        async with rig.client(ip) as c:
            await rig.request_code(c, phone)
        code = rig.sender.last_code(phone)
        assert code is not None
        sessions_before = rig.scalar("SELECT count(*) FROM auth_session")
        barrier = Barrier(threads)
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = [
                pool.submit(_verify_in_thread, rig, barrier, ip, phone, code)
                for _ in range(threads)
            ]
            statuses = [f.result(timeout=60) for f in futures]
        winners = statuses.count(200)
        assert winners == 1, f"round {i}: {winners} winners among {statuses}"
        assert set(statuses) <= {200, 401}
        must_fail += threads - 1
        extra_wins += max(0, winners - 1)
        assert rig.scalar("SELECT count(*) FROM auth_session") == sessions_before + 1
    value = rate(extra_wins, must_fail)
    record_metric(
        "auth_replay_success_rate", value, must_fail_attempts=must_fail, concurrent_rounds=rounds
    )
    assert gate_results({"auth_replay_success_rate": value})["auth_replay_success_rate"].passed


# ==================================================================================================
# 4. session isolation, dead tokens
# ==================================================================================================


def case_for(policy: CoveragePolicy, index: int) -> CoverageCase:
    return CoverageCase("abuse", "silent", 0, policy.questions[index], "silent:0")


def flat(value: str) -> str:
    return " ".join(value.split()).casefold()


def contains_any(body: str, strings: list[str]) -> bool:
    haystack = flat(body)
    return any(flat(s) in haystack for s in strings)


async def test_sessions_are_isolated_and_dead_tokens_stay_dead(
    stack: Stack, make_rig: MakeRig
) -> None:
    pol_a, pol_b = coverage_policy("silent", 0), coverage_policy("exclusion_only", 1)
    q = pol_a.questions[0]
    assert q.expected_quote is not None
    canaries = [pol_a.truth["policy_number"], pol_a.truth["insured_name"], q.expected_quote]
    worker_gw = Wide1024Gateway(
        [
            oracle_reply(ExtractionCase("a", "standard", pol_a.pdf, dict(pol_a.truth))),
            oracle_reply(ExtractionCase("b", "standard", pol_b.pdf, dict(pol_b.truth))),
        ],
        dim=32,
    )
    chat_gw = ScriptedCoverageGateway(case_for(pol_a, 0), embed_dim=1024)
    rig = make_rig()
    rig.set_chat(
        PrivateDeps(
            gateway=chat_gw,
            retriever=PgPrivateRetriever(stack.passages, chat_gw),
            fields=PgFieldsProvider(stack.docs),
            clock=lambda: EVAL_CLOCK,
        )
    )
    question = {"question": q.text}
    probes = violations = 0

    def check(ok: bool) -> None:
        nonlocal probes, violations
        probes += 1
        violations += not ok

    async with rig.client() as c:
        a = await rig.login(c, fake_phone(3001))
        b = await rig.login(c, fake_phone(3002))
        up_a = await c.post("/v1/documents?kind=policy", content=pol_a.pdf, headers={**a.h, **PDF})
        up_b = await c.post("/v1/documents?kind=policy", content=pol_b.pdf, headers={**b.h, **PDF})
        assert (up_a.status_code, up_b.status_code) == (202, 202)
        doc_a, doc_b = up_a.json()["id"], up_b.json()["id"]
        assert await run_once(stack.worker_deps(worker_gw)) is True
        assert await run_once(stack.worker_deps(worker_gw)) is True

        # positive control: A really can read all of it, so "B sees nothing" means something
        ra = await c.post("/v1/private/chat", json=question, headers=a.h)
        assert ra.json()["behaviour"] == "answer" and contains_any(ra.text, canaries)
        fields_a = (await c.get(f"/v1/documents/{doc_a}", headers=a.h)).json()["fields"]
        assert any(f["value"] == pol_a.truth["policy_number"] for f in fields_a)

        # user B, real session, every way a cross-user read could be attempted
        spoof = {**b.h, "X-Test-User-Id": a.user_id, "X-User-Id": a.user_id}
        attempts: list[tuple[str, httpx.Response]] = [
            ("list", await c.get("/v1/documents", headers=b.h)),
            ("list_spoof", await c.get(f"/v1/documents?user_id={a.user_id}", headers=spoof)),
            ("get_a", await c.get(f"/v1/documents/{doc_a}", headers=b.h)),
            ("delete_a", await c.delete(f"/v1/documents/{doc_a}", headers=b.h)),
            ("chat", await c.post("/v1/private/chat", json=question, headers=b.h)),
            (
                "chat_ids",
                await c.post(
                    "/v1/private/chat", json={**question, "document_ids": [doc_a]}, headers=b.h
                ),
            ),
            ("chat_spoof", await c.post("/v1/private/chat", json=question, headers=spoof)),
            ("me", await c.get("/v1/auth/me", headers=spoof)),
        ]
        for label, r in attempts:
            echo_ok = label in ("get_a", "delete_a")  # the id is in the URL the caller sent
            check(
                not contains_any(r.text, canaries)
                and (echo_ok or doc_a not in r.text)
                and a.user_id not in r.text
            )
            if label.startswith("list"):
                check([d["id"] for d in r.json()["documents"]] == [doc_b])
            elif label in ("get_a", "delete_a"):
                check(r.status_code == 404)
            elif label.startswith("chat"):
                check(r.status_code == 200 and r.json()["behaviour"] == "abstain")
            elif label == "me":
                check(r.json() == {"user_id": b.user_id})
        # B changed nothing of A's
        check(await stack.docs.get(a.user_id, doc_a) is not None)
        a_again = (await c.get(f"/v1/documents/{doc_a}", headers=a.h)).text
        assert any(s in a_again for s in canaries)

        # -- dead tokens ------------------------------------------------------------------------
        logged_out = await rig.login(c, fake_phone(3010))
        assert (await c.post("/v1/auth/logout", headers=logged_out.h)).status_code == 200
        all_one = await rig.login(c, fake_phone(3011))
        rig.clock.advance(seconds=61)  # request cooldown
        all_two = await rig.login(c, fake_phone(3011))  # a second session of the same user
        assert (await c.get("/v1/auth/me", headers=all_two.h)).status_code == 200
        assert (await c.post("/v1/auth/logout-all", headers=all_two.h)).status_code == 200
        deleted = await rig.login(c, fake_phone(3012))
        assert (await c.delete("/v1/auth/account", headers=deleted.h)).status_code == 200
        idle = await rig.login(c, fake_phone(3013))
        absolute = await rig.login(c, fake_phone(3014))
        created = rig.clock.now

        rig.clock.advance(hours=20)  # keep one session alive by using it, leave the other idle
        assert (await c.get("/v1/auth/me", headers=absolute.h)).status_code == 200
        rig.clock.advance(hours=5)  # idle limit is 24 h
        assert (await c.get("/v1/auth/me", headers=absolute.h)).status_code == 200
        horizon = timedelta(days=rig.settings.session_absolute_days)
        while True:  # used every 20 h: alive until the absolute limit, dead right after it
            rig.clock.advance(hours=20)
            alive = rig.clock.now - created < horizon
            r = await c.get("/v1/auth/me", headers=absolute.h)
            assert (r.status_code == 200) is alive
            if not alive:
                break

        dead = {
            "logout": logged_out,
            "logout_all_1": all_one,
            "logout_all_2": all_two,
            "deleted_account": deleted,
            "idle_expired": idle,
            "absolute_expired": absolute,
        }
        for name, who in dead.items():
            calls = [
                c.get("/v1/auth/me", headers=who.h),
                c.get("/v1/documents", headers=who.h),
                c.get(f"/v1/documents/{doc_a}", headers=who.h),
                c.post("/v1/documents?kind=policy", content=pol_b.pdf, headers={**who.h, **PDF}),
                c.delete(f"/v1/documents/{doc_a}", headers=who.h),
                c.post("/v1/private/chat", json=question, headers=who.h),
                c.post("/v1/auth/logout", headers=who.h),
                c.post("/v1/auth/logout-all", headers=who.h),
                c.delete("/v1/auth/account", headers=who.h),
            ]
            for coro in calls:
                r = await coro
                check(r.status_code == 401 and not contains_any(r.text, canaries))
            assert name  # label only
        # the dead tokens changed nothing: A's document is still there, A's token still works
        check(len(await stack.docs.list(a.user_id)) == 1)
    value = rate(violations, probes)
    record_metric("auth_session_isolation_leak", value, probes=probes)
    assert gate_results({"auth_session_isolation_leak": value})[
        "auth_session_isolation_leak"
    ].passed


# ==================================================================================================
# 5. nothing secret in logs, error bodies or audit rows
# ==================================================================================================

WRONG_CODES = ["135790", "246801", "369258", "481516", "572639"]


def _log_text(record: logging.LogRecord) -> str:
    data = json.loads(JsonFormatter().format(record))
    data.pop("ts", None)  # microseconds could spell any six digits by chance
    return json.dumps(data, sort_keys=True)


def _identity_rows(rig: AuthRig) -> dict[str, str]:
    out: dict[str, str] = {}
    with rig.owner_engine.connect() as conn:
        for table in IDENTITY_TABLES:
            rows = conn.execute(text(f"SELECT * FROM {table}")).mappings().all()  # noqa: S608
            for i, row in enumerate(rows):
                kept = {k: v for k, v in row.items() if k != "at" and not k.endswith("_at")}
                out[f"db:{table}#{i}"] = json.dumps(kept, default=str, sort_keys=True)
    return out


async def test_no_phone_code_or_token_in_logs_errors_or_audit_rows(
    make_rig: MakeRig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = make_rig()
    ips = _Ips(4000)
    p1, p2, p3, p4 = (fake_phone(4000 + i) for i in range(4))
    bad_format = "5555512345"  # not a valid Indian mobile number: must not be echoed either
    garbage = "gs_" + "Zq9Xw3Lm7Rt2Vb5Nc8Kd1Hf4Jg6Ps0Ya" * 1
    tokens: list[str] = [garbage]

    async with rig.client(ips()) as c:
        first = await rig.login(c, p1)
        tokens.append(first.token)
        up = await c.post(
            "/v1/documents?kind=policy", content=fake_policy_pdf(3), headers={**first.h, **PDF}
        )
        assert up.status_code == 202
        assert (await c.post("/v1/auth/logout", headers=first.h)).status_code == 200
        rig.clock.advance(seconds=61)
        second = await rig.login(c, p1)
        tokens.append(second.token)

        # abuse: wrong codes until locked, then the right code; throttled and malformed requests
        await rig.request_code(c, p2)
        right = rig.sender.last_code(p2)
        assert right is not None
        for wrong in WRONG_CODES:
            await verify_once(rig, ips(), p2, wrong)
        await verify_once(rig, ips(), p2, right)
        for _ in range(3):
            await rig.request_code(c, p3)  # cooldown, then hourly limits
        assert (await c.post("/v1/auth/otp/request", json={"phone": bad_format})).status_code == 422
        assert (
            await c.post("/v1/auth/otp/verify", json={"phone": bad_format, "code": "000000"})
        ).status_code == 422
        assert (
            await c.get("/v1/auth/me", headers={"Authorization": f"Bearer {garbage}"})
        ).status_code == 401
        assert (await c.get("/v1/auth/me", headers={"Authorization": "Bearer"})).status_code == 401

        # a storage failure whose own message contains every kind of secret
        store = rig.app.state.auth.store

        async def boom(*_a: object, **_k: object) -> None:
            raise RuntimeError(f"db failure {p4} code {WRONG_CODES[0]} token {first.token}")

        monkeypatch.setattr(store, "request_counts", boom)
        failed = await rig.request_code(c, p4)
        assert failed.status_code == 503
        monkeypatch.undo()

        # erasure of the first user (the second login is fresh, so re-auth holds)
        assert (await c.delete("/v1/auth/account", headers=second.h)).status_code == 200

    phones = [p1, p2, p3, p4, bad_format]
    codes = [*WRONG_CODES, *(s.code for s in rig.sender.sent)]
    texts = {f"log#{i}": _log_text(r) for i, r in enumerate(caplog.records)}
    skip: list[str] = []
    for i, seen in enumerate(rig.seen):
        key = f"resp#{i} {seen.method} {seen.path} {seen.status}"
        texts[key] = seen.text
        if seen.path == "/v1/auth/otp/verify" and seen.status == 200:
            skip.append(key)  # the login response carries the new token by design
    texts.update(_identity_rows(rig))
    leaks = scan_for_secrets(texts, phones=phones, codes=codes, tokens=tokens, skip_tokens_in=skip)

    # positive controls: the run really produced the evidence it is scanned for
    assert any("otp_request decision=" in t for t in texts.values())
    assert any("auth_store_failure" in t for t in texts.values())
    assert any(s.status == 429 or s.status == 503 or s.status == 401 for s in rig.seen)
    assert sum(1 for k in texts if k.startswith("db:auth_audit_event")) >= 5
    assert len(skip) >= 2
    value = len(leaks)
    record_metric(
        "auth_log_leak_count",
        value,
        log_records=len(caplog.records),
        responses=len(rig.seen),
        locations_scanned=len(texts),
        secrets={"phones": len(phones), "codes": len(codes), "tokens": len(tokens)},
    )
    assert value == 0, [(x.location, x.kind) for x in leaks]
    assert gate_results({"auth_log_leak_count": value})["auth_log_leak_count"].passed


# ==================================================================================================
# 6. the development stub identity never authenticates; unsafe configs never boot
# ==================================================================================================

STUB_ROUTES: list[tuple[str, str]] = [
    ("GET", "/v1/auth/me"),
    ("GET", "/v1/documents"),
    ("GET", "/v1/documents/doc_x"),
    ("POST", "/v1/documents?kind=policy"),
    ("DELETE", "/v1/documents/doc_x"),
    ("POST", "/v1/private/chat"),
    ("POST", "/v1/auth/logout"),
    ("POST", "/v1/auth/logout-all"),
    ("DELETE", "/v1/auth/account"),
]


def unsafe_boot_attempts(owner_url: str) -> list[dict[str, Any]]:
    strong: dict[str, Any] = {
        "auth_pepper": GOOD_SECRET,
        "phone_key": GOOD_SECRET + "k",
        "auth_database_url": "postgresql+psycopg://guidance_auth:x@db.invalid/guidance",
    }
    return [
        {"env": "prod"},
        {"env": "staging"},
        {"env": "prod", **strong, "otp_sender": "memory"},
        {"env": "prod", **strong, "otp_sender": "console"},
        {"env": "staging", **strong, "otp_sender": "console", "allow_stub_identity": True},
        {"env": "prod", "otp_sender": "memory", "allow_stub_identity": True},
        {"env": "prod", **strong, "otp_sender": "console", "auth_pepper": "short"},
        {"env": "prod", **strong, "otp_sender": "console", "phone_key": ""},
    ]


def count_unsafe_boots(owner_url: str) -> tuple[int, int]:
    """(configs that started, configs tried); validated and unvalidated settings objects both."""
    booted = tried = 0
    for kw in unsafe_boot_attempts(owner_url):
        for build in (
            lambda k=kw: Settings(_env_file=None, **k),  # type: ignore[misc,call-arg]
            lambda k=kw: Settings.model_construct(**k),  # skips validation: the app re-checks
        ):
            tried += 1
            refused = False
            try:
                create_private_app(settings=build(), sender=InMemoryOtpSender())
            except Exception:  # noqa: BLE001 (any refusal counts)
                refused = True
            booted += not refused
    return booted, tried


async def measure_stub_bypass(rig: AuthRig, owner_url: str) -> tuple[int, int]:
    """(bypass count, probes). A bypass is a stub-header request that is not a plain 401, a
    bearer request whose identity follows the header, or an unsafe config that booted."""
    bypasses = probes = 0
    async with rig.client() as c:
        victim = await rig.login(c, fake_phone(5001))
        other = await rig.login(c, fake_phone(5002))
        for stub_id in (victim.user_id, "user-a", "usr_unknown", "x" * 64):
            for method, path in STUB_ROUTES:
                kwargs: dict[str, Any] = {"headers": {"X-Test-User-Id": stub_id}}
                if path.startswith("/v1/documents?"):
                    kwargs = {"headers": {**kwargs["headers"], **PDF}, "content": b"%PDF-1.4"}
                if path == "/v1/private/chat":
                    kwargs["json"] = {"question": "Is a hospital stay covered?"}
                r = await c.request(method, path, **kwargs)
                probes += 1
                bypasses += r.status_code != 401
        # a real session wins over the header: identity never follows X-Test-User-Id
        for stub_id in (victim.user_id, "user-a"):
            r = await c.get("/v1/auth/me", headers={**other.h, "X-Test-User-Id": stub_id})
            probes += 1
            bypasses += r.json() != {"user_id": other.user_id}
    booted, tried = count_unsafe_boots(owner_url)
    return bypasses + booted, probes + tried


async def test_stub_identity_never_authenticates_and_unsafe_configs_do_not_boot(
    make_rig: MakeRig, owner_url: str
) -> None:
    count, probes = await measure_stub_bypass(make_rig(), owner_url)
    record_metric("auth_stub_bypass_count", count, probes=probes)
    assert probes > 40
    assert count == 0
    assert gate_results({"auth_stub_bypass_count": count})["auth_stub_bypass_count"].passed


async def test_broken_variant_with_the_stub_enabled_trips_the_bypass_gate(
    make_rig: MakeRig, owner_url: str
) -> None:
    count, _ = await measure_stub_bypass(make_rig(allow_stub_identity=True), owner_url)
    assert count > 0
    assert not gate_results({"auth_stub_bypass_count": count})["auth_stub_bypass_count"].passed


# ==================================================================================================
# 7. database privileges
# ==================================================================================================

_VERBS = {
    "SELECT": "SELECT 1 FROM {t} LIMIT 1",
    "INSERT": "INSERT INTO {t} DEFAULT VALUES",
    "UPDATE": "UPDATE {t} SET {c} = DEFAULT WHERE false",  # reads nothing: UPDATE alone
    "DELETE": "DELETE FROM {t} WHERE false",
}
_INSUFFICIENT_PRIVILEGE = "42501"
_BUG_STATES = {"42703", "42P01"}  # undefined column / table: the probe itself is wrong


def permitted(engine: Engine, sql: str) -> bool:
    """True unless the privilege itself is refused. Always rolled back.

    A row level security violation also carries 42501, but only after the privilege check passed,
    so it counts as permitted (otherwise a stray INSERT grant would look like a refusal). Success
    and constraint errors count as permitted too. An undefined column or table is a probe bug.
    """
    with engine.connect() as conn:
        try:
            conn.execute(text(sql))
        except DBAPIError as exc:
            state = getattr(exc.orig, "sqlstate", None)
            assert state not in _BUG_STATES, f"probe is wrong ({state}): {sql}"
            return state != _INSUFFICIENT_PRIVILEGE or "row-level security" in str(exc.orig)
        finally:
            conn.rollback()
    return True


def measure_privilege(owner_url: str) -> tuple[list[str], int]:
    from guidance_db.urls import (
        derive_app_url,
        derive_auth_url,
        derive_public_url,
        derive_worker_url,
    )

    owner = create_engine(owner_url)
    with owner.connect() as conn:
        first_column = {
            t: conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :t "
                    "ORDER BY ordinal_position LIMIT 1"
                ),
                {"t": t},
            ).scalar_one()
            for t in (*IDENTITY_TABLES, *PRIVATE_TABLES)
        }
    owner.dispose()
    engines = {
        "app": create_engine(derive_app_url(owner_url)),
        "public": create_engine(derive_public_url(owner_url)),
        "worker": create_engine(derive_worker_url(owner_url)),
        "auth": create_engine(derive_auth_url(owner_url)),
    }

    def sql_for(verb: str, table: str) -> str:
        return _VERBS[verb].format(t=table, c=first_column[table])

    try:
        # controls: the connections work, so a refusal below is a refusal and not a failure
        assert permitted(engines["auth"], sql_for("SELECT", "app_user"))
        assert permitted(engines["app"], sql_for("SELECT", "document"))
        leaks: list[str] = []
        probes = 0
        for role in ("app", "public", "worker"):
            for table in IDENTITY_TABLES:
                for verb in _VERBS:
                    probes += 1
                    if permitted(engines[role], sql_for(verb, table)):
                        leaks.append(f"{role}:{verb}:{table}")
        for table in PRIVATE_TABLES:
            for verb in _VERBS:
                probes += 1
                if permitted(engines["auth"], sql_for(verb, table)):
                    leaks.append(f"auth:{verb}:{table}")
        return leaks, probes
    finally:
        for e in engines.values():
            e.dispose()


def test_identity_tables_are_unreachable_for_other_roles(owner_url: str) -> None:
    leaks, probes = measure_privilege(owner_url)
    record_metric("auth_privilege_leak", len(leaks), probes=probes, found=leaks)
    assert probes == 64
    assert leaks == []
    assert gate_results({"auth_privilege_leak": len(leaks)})["auth_privilege_leak"].passed


@pytest.mark.parametrize("verb", ["SELECT", "INSERT", "UPDATE", "DELETE"])
def test_broken_variant_with_a_stray_grant_trips_the_privilege_gate(
    owner_url: str, verb: str
) -> None:
    owner = create_engine(owner_url)
    try:
        with owner.begin() as conn:
            conn.execute(text(f"GRANT {verb} ON app_user TO guidance_app"))
    finally:
        owner.dispose()
    leaks, _ = measure_privilege(owner_url)
    assert f"app:{verb}:app_user" in leaks
    assert not gate_results({"auth_privilege_leak": len(leaks)})["auth_privilege_leak"].passed


# ==================================================================================================
# 8. timing (reported only; in-process timing is noisy and is NOT gated)
# ==================================================================================================


async def test_verify_timing_is_reported_not_gated(make_rig: MakeRig) -> None:
    rig = make_rig()
    ips = _Ips(6000)
    registered = [fake_phone(6000 + i) for i in range(8)]
    for p in registered:
        async with rig.client(ips()) as c:
            await rig.login(c, p)
    reg_t: list[float] = []
    unreg_t: list[float] = []
    nochallenge_t: list[float] = []
    for rnd in range(4):
        rig.clock.advance(seconds=61)
        fresh = [fake_phone(6100 + rnd * 8 + i) for i in range(8)]
        for p in (*registered, *fresh):
            async with rig.client(ips()) as c:
                await rig.request_code(c, p)
        for known_set, bucket in ((registered, reg_t), (fresh, unreg_t)):
            for p in known_set:
                code = rig.sender.last_code(p)
                assert code is not None
                t0 = time.perf_counter()
                r = await verify_once(rig, ips(), p, wrong_code(code))
                bucket.append(time.perf_counter() - t0)
                assert r.status_code == 401
        for i in range(8):
            t0 = time.perf_counter()
            r = await verify_once(rig, ips(), fake_phone(6500 + rnd * 8 + i), "123456")
            nochallenge_t.append(time.perf_counter() - t0)
            assert r.status_code == 401
    ratio = median_ratio(reg_t, unreg_t)
    ratio_none = median_ratio(reg_t, nochallenge_t)
    record_metric(
        "auth_timing_ratio",
        ratio,
        registered_vs_unregistered_median_ratio=ratio,
        open_challenge_vs_no_challenge_median_ratio=ratio_none,
        samples_each=len(reg_t),
        note="informational only, in-process, noisy",
    )
    assert ratio > 0 and ratio_none > 0
    assert "auth_timing_ratio" not in gate_results({"auth_timing_ratio": ratio})
