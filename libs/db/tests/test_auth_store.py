# ruff: noqa: S608, S107  (test SQL is built from fixed table names; secrets are fake)
"""Identity tables (migration 0004): privilege matrix, RLS and PgAuthStore behaviour."""

import asyncio
import hmac
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from guidance_db.auth_store import (
    PgAuthStore,
    SessionTimes,
    VerifyOutcome,
)
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine
from guidance_db.urls import derive_auth_url, derive_public_url, derive_worker_url
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

IDENTITY = ("app_user", "otp_challenge", "auth_session", "auth_audit_event")
PRIVATE = ("document", "document_field", "private_passage", "ingest_job")
T0 = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def ph() -> str:
    return "ph_" + uuid.uuid4().hex


def run[T](coro: "asyncio.Future[T] | object") -> T:  # noqa: ANN401
    return asyncio.run(coro)  # type: ignore[arg-type]


def checker(code: str, secret: str = "pepper") -> Callable[[bytes, str], bool]:
    """Stand-in for guidance_auth: stored = hex(HMAC(secret, salt || code))."""

    def check(salt: bytes, stored: str) -> bool:
        calc = hmac.digest(secret.encode(), salt + code.encode(), "sha256").hex()
        return hmac.compare_digest(calc, stored)

    return check


def stored_hash(salt: bytes, code: str, secret: str = "pepper") -> str:
    return hmac.digest(secret.encode(), salt + code.encode(), "sha256").hex()


@pytest.fixture(scope="module")
def engines(migrated_db: tuple[str, str]) -> Iterator[dict[str, Engine]]:
    owner, app = migrated_db
    out = {
        "owner": make_engine(owner),
        "app": make_engine(app),
        "worker": make_engine(derive_worker_url(owner)),
        "public": make_engine(derive_public_url(owner)),
        "auth": make_engine(derive_auth_url(owner)),
    }
    yield out
    for e in out.values():
        e.dispose()


@pytest.fixture
def store(engines: dict[str, Engine]) -> PgAuthStore:
    return PgAuthStore(engines["auth"])


def try_sql(engine: Engine, sql: str) -> str:
    """'ok' or 'denied' (permission denied); anything else re-raises."""
    try:
        with engine.begin() as c:
            c.execute(text(sql))
    except DBAPIError as exc:
        if "permission denied" in str(exc):
            return "denied"
        raise
    return "ok"


# --- privilege matrix ----------------------------------------------------------------------


@pytest.mark.parametrize("role", ["app", "public", "worker"])
@pytest.mark.parametrize("table", IDENTITY)
def test_other_roles_have_no_privilege_on_identity_tables(
    engines: dict[str, Engine], role: str, table: str
) -> None:
    e = engines[role]
    assert try_sql(e, f"SELECT 1 FROM {table}") == "denied"
    assert try_sql(e, f"INSERT INTO {table} DEFAULT VALUES") == "denied"
    assert try_sql(e, f"UPDATE {table} SET id = id") == "denied"
    assert try_sql(e, f"DELETE FROM {table}") == "denied"


def test_privilege_catalog_has_no_grant_to_others(engines: dict[str, Engine]) -> None:
    with engines["owner"].connect() as c:
        rows = c.execute(
            text(
                "SELECT grantee, table_name, privilege_type "
                "FROM information_schema.role_table_grants "
                "WHERE table_name = ANY(:t) AND grantee NOT IN ('guidance_auth', "
                "current_user)"
            ),
            {"t": list(IDENTITY)},
        ).all()
    assert rows == []


@pytest.mark.parametrize("table", PRIVATE)
def test_auth_role_cannot_touch_other_tables(engines: dict[str, Engine], table: str) -> None:
    e = engines["auth"]
    assert try_sql(e, f"SELECT 1 FROM {table}") == "denied"
    assert try_sql(e, f"INSERT INTO {table} DEFAULT VALUES") == "denied"
    assert try_sql(e, f"UPDATE {table} SET owner_user_id = owner_user_id") == "denied"
    assert try_sql(e, f"DELETE FROM {table}") == "denied"


def test_auth_role_cannot_touch_knowledge_passage(engines: dict[str, Engine]) -> None:
    e = engines["auth"]
    assert try_sql(e, "SELECT 1 FROM knowledge_passage") == "denied"
    assert try_sql(e, "INSERT INTO knowledge_passage DEFAULT VALUES") == "denied"
    assert try_sql(e, "UPDATE knowledge_passage SET id = id") == "denied"
    assert try_sql(e, "DELETE FROM knowledge_passage") == "denied"


def test_auth_role_cannot_touch_rls_probe(engines: dict[str, Engine]) -> None:
    assert try_sql(engines["auth"], "SELECT 1 FROM rls_probe") == "denied"


def test_auth_role_attributes(engines: dict[str, Engine]) -> None:
    with engines["owner"].connect() as c:
        r = c.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolinherit, rolcanlogin, rolcreatedb, "
                "rolcreaterole FROM pg_roles WHERE rolname = 'guidance_auth'"
            )
        ).one()
    assert tuple(r) == (False, False, False, True, False, False)


def test_auth_role_grants_exactly(engines: dict[str, Engine]) -> None:
    e = engines["auth"]
    for table in ("app_user", "otp_challenge", "auth_session"):
        assert try_sql(e, f"SELECT 1 FROM {table}") == "ok"
        assert try_sql(e, f"DELETE FROM {table} WHERE false") == "ok"
    # audit table: insert yes; update/delete never; select only the three counter columns
    assert (
        try_sql(
            e,
            "INSERT INTO auth_audit_event (id, event, outcome) "
            f"VALUES ('a_{uuid.uuid4().hex}', 'otp_requested', 'ok')",
        )
        == "ok"
    )
    assert try_sql(e, "UPDATE auth_audit_event SET outcome = 'x'") == "denied"
    assert try_sql(e, "DELETE FROM auth_audit_event") == "denied"
    assert try_sql(e, "SELECT user_id FROM auth_audit_event") == "denied"
    assert try_sql(e, "SELECT outcome FROM auth_audit_event") == "denied"
    assert try_sql(e, "SELECT at, event, ip_hash FROM auth_audit_event") == "ok"
    # no DDL
    assert try_sql(e, "CREATE TABLE x (a int)") == "denied"
    assert try_sql(e, "TRUNCATE app_user") == "denied"


def test_force_rls_enabled_on_all_identity_tables(engines: dict[str, Engine]) -> None:
    with engines["owner"].connect() as c:
        rows = c.execute(
            text(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = ANY(:t)"
            ),
            {"t": list(IDENTITY)},
        ).all()
    assert {r[0] for r in rows} == set(IDENTITY)
    assert all(r[1] and r[2] for r in rows)


def test_force_rls_hides_rows_from_a_role_granted_by_mistake(
    engines: dict[str, Engine], store: PgAuthStore
) -> None:
    run(store.get_or_create_user(ph(), None))
    with engines["owner"].begin() as c:
        c.execute(text("GRANT SELECT ON app_user TO guidance_public"))
    try:
        with engines["public"].connect() as c:
            assert c.execute(text("SELECT count(*) FROM app_user")).scalar_one() == 0
    finally:
        with engines["owner"].begin() as c:
            c.execute(text("REVOKE ALL ON app_user FROM guidance_public"))


def test_user_context_setting_does_not_change_auth_access(
    engines: dict[str, Engine], store: PgAuthStore
) -> None:
    p = ph()
    user = run(store.get_or_create_user(p, None))
    with engines["auth"].begin() as c:
        c.execute(text("SELECT set_config('app.current_user_id', 'someone_else', true)"))
        n = c.execute(text("SELECT count(*) FROM app_user WHERE id = :i"), {"i": user.id})
        assert n.scalar_one() == 1
    with engines["app"].begin() as c:
        c.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": user.id})
        with pytest.raises(DBAPIError):
            c.execute(text("SELECT * FROM app_user"))


# --- challenges ----------------------------------------------------------------------------


def new_challenge(
    store: PgAuthStore, p: str, code: str = "123456", *, ttl: int = 300, max_attempts: int = 5,
    now: datetime = T0, ip: str | None = "ip1",
) -> bytes:  # fmt: skip
    salt = uuid.uuid4().bytes
    run(
        store.create_challenge(
            p,
            salt,
            stored_hash(salt, code),
            now + timedelta(seconds=ttl),
            ip,
            max_attempts=max_attempts,
            now=now,
        )  # fmt: skip
    )
    return salt


def test_verify_ok_then_replay_fails(store: PgAuthStore) -> None:
    p = ph()
    new_challenge(store, p)
    assert run(store.verify_challenge(p, checker("123456"), T0)) is VerifyOutcome.OK
    assert run(store.verify_challenge(p, checker("123456"), T0)) is VerifyOutcome.BAD


def test_verify_unknown_number_is_bad(store: PgAuthStore) -> None:
    assert run(store.verify_challenge(ph(), checker("123456"), T0)) is VerifyOutcome.BAD


def test_wrong_code_counts_and_locks_at_max(store: PgAuthStore, engines: dict[str, Engine]) -> None:
    p = ph()
    new_challenge(store, p, max_attempts=3)
    for _ in range(3):
        assert run(store.verify_challenge(p, checker("000000"), T0)) is VerifyOutcome.BAD
    # now locked: even the right code fails
    assert run(store.verify_challenge(p, checker("123456"), T0)) is VerifyOutcome.LOCKED
    with engines["auth"].connect() as c:
        row = c.execute(
            text("SELECT attempts, locked_at FROM otp_challenge WHERE phone_hash = :p"), {"p": p}
        ).one()
    assert row[0] == 3
    assert row[1] is not None


def test_correct_code_before_lock_still_works(store: PgAuthStore) -> None:
    p = ph()
    new_challenge(store, p)
    for _ in range(4):
        assert run(store.verify_challenge(p, checker("000000"), T0)) is VerifyOutcome.BAD
    assert run(store.verify_challenge(p, checker("123456"), T0)) is VerifyOutcome.OK


def test_expired_challenge(store: PgAuthStore) -> None:
    p = ph()
    new_challenge(store, p, ttl=300)
    just_before = T0 + timedelta(seconds=299)
    at_expiry = T0 + timedelta(seconds=300)
    assert run(store.verify_challenge(p, checker("000000"), just_before)) is VerifyOutcome.BAD
    assert run(store.verify_challenge(p, checker("123456"), at_expiry)) is VerifyOutcome.EXPIRED


def test_only_latest_challenge_counts(store: PgAuthStore) -> None:
    p = ph()
    new_challenge(store, p, "111111", now=T0)
    new_challenge(store, p, "222222", now=T0 + timedelta(seconds=90))
    now = T0 + timedelta(seconds=100)
    assert run(store.verify_challenge(p, checker("111111"), now)) is VerifyOutcome.BAD
    assert run(store.verify_challenge(p, checker("222222"), now)) is VerifyOutcome.OK


def test_concurrent_wrong_guesses_never_exceed_max(
    store: PgAuthStore, engines: dict[str, Engine]
) -> None:
    p = ph()
    new_challenge(store, p, max_attempts=5)
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [
            pool.submit(lambda: run(store.verify_challenge(p, checker("000000"), T0)))
            for _ in range(24)
        ]
        outcomes = [f.result() for f in futs]
    assert outcomes.count(VerifyOutcome.BAD) == 5
    assert outcomes.count(VerifyOutcome.LOCKED) == 19
    with engines["auth"].connect() as c:
        attempts = c.execute(
            text("SELECT attempts FROM otp_challenge WHERE phone_hash = :p"), {"p": p}
        ).scalar_one()
    assert attempts == 5


def test_concurrent_correct_code_wins_exactly_once(store: PgAuthStore) -> None:
    p = ph()
    new_challenge(store, p)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(lambda: run(store.verify_challenge(p, checker("123456"), T0)))
            for _ in range(8)
        ]
        outcomes = [f.result() for f in futs]
    assert outcomes.count(VerifyOutcome.OK) == 1


def test_check_callback_receives_salt_and_hash_only(store: PgAuthStore) -> None:
    p = ph()
    salt = new_challenge(store, p)
    seen: list[tuple[bytes, str]] = []

    def spy(s: bytes, h: str) -> bool:
        seen.append((s, h))
        return True

    run(store.verify_challenge(p, spy, T0))
    assert seen == [(salt, stored_hash(salt, "123456"))]


# --- users, sessions -----------------------------------------------------------------------


def test_get_or_create_user_is_idempotent(store: PgAuthStore) -> None:
    p = ph()
    a = run(store.get_or_create_user(p, "v1", now=T0))
    b = run(store.get_or_create_user(p, None))
    assert a.created is True
    assert b.created is False
    assert a.id == b.id
    assert a.id.startswith("usr_")
    assert (b.consent_version, b.consent_at) == ("v1", T0)


def test_phone_hash_unique(engines: dict[str, Engine], store: PgAuthStore) -> None:
    p = ph()
    run(store.get_or_create_user(p, None))
    with pytest.raises(DBAPIError), engines["auth"].begin() as c:
        c.execute(text("INSERT INTO app_user (id, phone_hash) VALUES ('dup', :p)"), {"p": p})


def times(
    now: datetime = T0, idle_h: int = 24, abs_d: int = 7, verified: bool = True
) -> SessionTimes:
    return SessionTimes(
        created_at=now,
        idle_expires_at=now + timedelta(hours=idle_h),
        absolute_expires_at=now + timedelta(days=abs_d),
        verified_at=now if verified else None,
    )


def make_session(store: PgAuthStore, **kw: object) -> tuple[str, str, str]:
    user = run(store.get_or_create_user(ph(), None))
    th = "th_" + uuid.uuid4().hex
    sid = run(store.create_session(user.id, th, times(), "ip1"))  # type: ignore[arg-type]
    return user.id, sid, th


def test_session_resolves_and_expiry_boundaries(store: PgAuthStore) -> None:
    uid, sid, th = make_session(store)
    row = run(store.resolve_session(th, T0 + timedelta(hours=1)))
    assert row is not None
    assert (row.id, row.user_id, row.verified_at) == (sid, uid, T0)
    assert run(store.resolve_session(th, T0 + timedelta(hours=24) - timedelta(seconds=1)))
    assert run(store.resolve_session(th, T0 + timedelta(hours=24))) is None  # idle boundary
    assert run(store.resolve_session("unknown", T0)) is None


def test_touch_extends_idle_but_not_past_absolute(store: PgAuthStore) -> None:
    _, sid, th = make_session(store)
    t1 = T0 + timedelta(hours=23)
    run(store.touch_session(sid, t1, t1 + timedelta(hours=24)))
    row = run(store.resolve_session(th, T0 + timedelta(hours=40)))
    assert row is not None
    assert row.last_seen_at == t1
    # absolute cap (7 days) wins over a touch that would extend beyond it
    t2 = T0 + timedelta(days=6, hours=23)
    run(store.touch_session(sid, t2, t2 + timedelta(hours=24)))
    assert run(store.resolve_session(th, T0 + timedelta(days=7) - timedelta(seconds=1)))
    assert run(store.resolve_session(th, T0 + timedelta(days=7))) is None


def test_revoke_session_and_revoke_all(store: PgAuthStore) -> None:
    user = run(store.get_or_create_user(ph(), None))
    hashes = []
    sids = []
    for _ in range(3):
        th = f"th_{uuid.uuid4().hex}"
        hashes.append(th)
        sids.append(run(store.create_session(user.id, th, times(), "ip")))
    run(store.revoke_session(sids[0], now=T0))
    assert run(store.resolve_session(hashes[0], T0)) is None
    assert run(store.resolve_session(hashes[1], T0)) is not None
    assert run(store.revoke_all(user.id, now=T0)) == 2
    assert all(run(store.resolve_session(h, T0)) is None for h in hashes)


def test_mark_session_verified(store: PgAuthStore) -> None:
    user = run(store.get_or_create_user(ph(), None))
    th = "th_" + uuid.uuid4().hex
    sid = run(store.create_session(user.id, th, times(verified=False), "ip"))
    row = run(store.resolve_session(th, T0))
    assert row is not None
    assert row.verified_at is None
    later = T0 + timedelta(minutes=3)
    run(store.mark_session_verified(sid, later))
    row = run(store.resolve_session(th, later))
    assert row is not None
    assert row.verified_at == later


def test_only_token_hash_is_stored(engines: dict[str, Engine], store: PgAuthStore) -> None:
    user = run(store.get_or_create_user(ph(), None))
    raw = "gs_RAWTOKEN" + uuid.uuid4().hex
    run(store.create_session(user.id, "hash-of-" + uuid.uuid4().hex, times(), "iph"))
    with engines["auth"].connect() as c:
        dump = c.execute(text("SELECT auth_session::text FROM auth_session")).scalars().all()
    assert all(raw not in row for row in dump)
    assert all("gs_" not in row for row in dump)


def test_session_of_user_marked_deleted_does_not_resolve(store: PgAuthStore) -> None:
    uid, _, th = make_session(store)
    run(store.begin_erasure(uid, T0))
    assert run(store.resolve_session(th, T0)) is None


# --- counters ------------------------------------------------------------------------------


def test_request_counts(store: PgAuthStore) -> None:
    p, other = ph(), ph()
    ip = "ip_" + uuid.uuid4().hex
    new_challenge(store, p, now=T0 - timedelta(minutes=90), ip=ip)  # outside the hour
    new_challenge(store, p, now=T0 - timedelta(minutes=30), ip=ip)
    new_challenge(store, p, now=T0 - timedelta(seconds=20), ip=ip)
    new_challenge(store, other, now=T0 - timedelta(minutes=5), ip=ip)
    c = run(store.request_counts(p, ip, T0))
    assert c.last_request_at == T0 - timedelta(seconds=20)
    assert c.number_last_hour == 2
    assert c.ip_last_hour == 3
    assert c.global_last_day >= 4
    empty = run(store.request_counts(ph(), None, T0))
    assert (empty.last_request_at, empty.number_last_hour, empty.ip_last_hour) == (None, 0, 0)


def test_verify_counts(store: PgAuthStore) -> None:
    p = ph()
    ip = "ip_" + uuid.uuid4().hex
    new_challenge(store, p, now=T0)
    for _ in range(3):
        run(store.verify_challenge(p, checker("000000"), T0 + timedelta(minutes=1)))
    run(store.append_audit("otp_failed", None, ip, "bad", at=T0 + timedelta(minutes=1)))
    run(store.append_audit("otp_verified", None, ip, "ok", at=T0 + timedelta(minutes=2)))
    run(store.append_audit("otp_requested", None, ip, "ok", at=T0 + timedelta(minutes=2)))
    run(store.append_audit("otp_failed", None, ip, "bad", at=T0 - timedelta(minutes=30)))
    c = run(store.verify_counts(p, ip, T0 + timedelta(minutes=5)))
    assert c.number_failed_last_hour == 3
    assert c.number_last_failure_at == T0 + timedelta(minutes=1)
    assert c.ip_attempts_last_15_min == 2
    later = run(store.verify_counts(p, ip, T0 + timedelta(hours=2)))
    assert (later.number_failed_last_hour, later.ip_attempts_last_15_min) == (0, 0)


def test_append_audit_rejects_unknown_event_and_pii_columns_absent(
    engines: dict[str, Engine], store: PgAuthStore
) -> None:
    with pytest.raises(ValueError):
        run(store.append_audit("login_with_phone_555", None, None, "ok"))
    with engines["owner"].connect() as c:
        cols = {
            r[0]
            for r in c.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'auth_audit_event'"
                )
            )
        }
    assert cols == {"id", "at", "event", "user_id", "ip_hash", "outcome"}


# --- erasure and purge ---------------------------------------------------------------------


def test_erase_user_removes_everything_but_the_audit_row(
    engines: dict[str, Engine], store: PgAuthStore
) -> None:
    p, other = ph(), ph()
    user = run(store.get_or_create_user(p, None))
    keeper = run(store.get_or_create_user(other, None))
    new_challenge(store, p)
    new_challenge(store, other)
    th = "th_" + uuid.uuid4().hex
    run(store.create_session(user.id, th, times(), "ip"))
    keep_th = "th_" + uuid.uuid4().hex
    run(store.create_session(keeper.id, keep_th, times(), "ip"))

    run(store.erase_user(user.id, now=T0))
    run(store.erase_user(user.id, now=T0))  # idempotent

    with engines["owner"].connect() as ow:
        audit = ow.execute(
            text(
                "SELECT count(*) FROM auth_audit_event "
                "WHERE user_id = :u AND event = 'account_deleted'"
            ),
            {"u": user.id},
        ).scalar_one()
    assert audit >= 1
    with engines["auth"].connect() as c:
        q = lambda sql, **k: c.execute(text(sql), k).scalar_one()  # noqa: E731
        assert q("SELECT count(*) FROM app_user WHERE id = :u", u=user.id) == 0
        assert q("SELECT count(*) FROM auth_session WHERE user_id = :u", u=user.id) == 0
        assert q("SELECT count(*) FROM otp_challenge WHERE phone_hash = :p", p=p) == 0
        assert q("SELECT count(*) FROM otp_challenge WHERE phone_hash = :p", p=other) == 1
    assert run(store.resolve_session(keep_th, T0)) is not None


def test_session_fk_cascades_on_user_delete(engines: dict[str, Engine], store: PgAuthStore) -> None:
    uid, _, th = make_session(store)
    with engines["auth"].begin() as c:
        c.execute(text("DELETE FROM app_user WHERE id = :u"), {"u": uid})
    assert run(store.resolve_session(th, T0)) is None


def test_purge_expired(store: PgAuthStore) -> None:
    old_p, fresh_p = ph(), ph()
    new_challenge(store, old_p, now=T0 - timedelta(days=3))
    new_challenge(store, fresh_p, now=T0 - timedelta(minutes=1))
    user = run(store.get_or_create_user(ph(), None))
    live = "th_" + uuid.uuid4().hex
    dead = "th_" + uuid.uuid4().hex
    revoked = "th_" + uuid.uuid4().hex
    run(store.create_session(user.id, live, times(T0), "ip"))
    run(store.create_session(user.id, dead, times(T0 - timedelta(days=3), idle_h=1), "ip"))
    rid = run(store.create_session(user.id, revoked, times(T0), "ip"))
    run(store.revoke_session(rid, now=T0))
    res = run(store.purge_expired(T0))
    assert res.challenges >= 1
    assert res.sessions >= 2
    assert run(store.resolve_session(live, T0)) is not None
    assert run(store.verify_challenge(old_p, checker("123456"), T0)) is VerifyOutcome.BAD
    assert run(store.verify_challenge(fresh_p, checker("123456"), T0)) is VerifyOutcome.OK


# --- migration round trip ------------------------------------------------------------------


def test_migration_round_trip(fresh_db: tuple[str, str]) -> None:
    owner, _ = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "downgrade", "0003")
    e = make_engine(owner)
    with e.connect() as c:
        left = c.execute(
            text("SELECT count(*) FROM pg_tables WHERE tablename = ANY(:t)"), {"t": list(IDENTITY)}
        ).scalar_one()
    assert left == 0
    run_migrations(owner, "upgrade", "head")
    with e.connect() as c:
        n = c.execute(
            text("SELECT count(*) FROM pg_tables WHERE tablename = ANY(:t)"), {"t": list(IDENTITY)}
        ).scalar_one()
    assert n == 4
    e.dispose()
