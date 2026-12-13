"""Isolation and behaviour of the private document tables (migration 0003)."""

import asyncio
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from guidance_db.document_store import PgDocumentStore, PgJobQueue, PgPrivatePassageStore
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine, session_scope
from guidance_db.urls import derive_public_url, derive_worker_url
from sqlalchemy import CursorResult, Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

TABLES = ("document", "document_field", "private_passage", "ingest_job")


def vec(i: int) -> list[float]:
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def uid(prefix: str = "u") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def doc_dict(**kw: Any) -> dict[str, Any]:
    return {
        "kind": "policy", "content_type": "application/pdf", "size_bytes": 10,
        "page_count": 2, "sha256": "ab" * 32, "blob_key": "ab" * 32, **kw,
    }  # fmt: skip


@pytest.fixture(scope="module")
def engines(migrated_db: tuple[str, str]) -> Iterator[dict[str, Engine]]:
    owner, app = migrated_db
    out = {
        "app": make_engine(app),
        "worker": make_engine(derive_worker_url(owner)),
        "public": make_engine(derive_public_url(owner)),
    }
    yield out
    for e in out.values():
        e.dispose()


def seed_user(app: Engine, user: str) -> dict[str, str]:
    """One document with a field, a passage and a job for ``user``; returns the ids."""
    ids = {"doc": f"d_{uuid.uuid4().hex[:8]}", "passage": f"p_{uuid.uuid4().hex[:8]}",
           "job": f"j_{uuid.uuid4().hex[:8]}"}  # fmt: skip
    with session_scope(user, engine=app) as s:
        s.execute(
            text(
                "INSERT INTO document (id, owner_user_id, kind, content_type, size_bytes, "
                "sha256, blob_key) VALUES (:d, :u, 'policy', 'application/pdf', 1, 'h', 'k')"
            ),
            {"d": ids["doc"], "u": user},
        )
        s.execute(
            text(
                "INSERT INTO document_field (document_id, owner_user_id, name, value) "
                "VALUES (:d, :u, 'policy_number', 'FAKE-1')"
            ),
            {"d": ids["doc"], "u": user},
        )
        s.execute(
            text(
                "INSERT INTO private_passage (id, document_id, owner_user_id, text) "
                "VALUES (:p, :d, :u, 'secret clause')"
            ),
            {"p": ids["passage"], "d": ids["doc"], "u": user},
        )
        s.execute(
            text("INSERT INTO ingest_job (id, document_id, owner_user_id) VALUES (:j, :d, :u)"),
            {"j": ids["job"], "d": ids["doc"], "u": user},
        )
    return ids


# (table, id column, id key in seed ids, harmless update, insert-as-owner template)
SPEC: dict[str, dict[str, str]] = {
    "document": {
        "idcol": "id", "key": "doc", "set": "error_code = 'x'",
        "insert": "INSERT INTO document (id, owner_user_id, kind, content_type, size_bytes, "
        "sha256, blob_key) VALUES ('new_' || :n, :owner, 'policy', 'a', 1, 'h', 'k')",
    },
    "document_field": {
        "idcol": "document_id", "key": "doc", "set": "value = 'x'",
        "insert": "INSERT INTO document_field (document_id, owner_user_id, name) "
        "VALUES (:doc, :owner, 'insured_name')",
    },
    "private_passage": {
        "idcol": "id", "key": "passage", "set": "heading = 'x'",
        "insert": "INSERT INTO private_passage (id, document_id, owner_user_id, text) "
        "VALUES ('new_' || :n, :doc, :owner, 't')",
    },
    "ingest_job": {
        "idcol": "id", "key": "job", "set": "error_code = 'x'",
        "insert": "INSERT INTO ingest_job (id, document_id, owner_user_id) "
        "VALUES ('new_' || :n, :doc, :owner)",
    },
}  # fmt: skip


def count(app: Engine, user: str | None, table: str, where: str = "true", **p: Any) -> int:
    with session_scope(user, engine=app) as s:
        return s.execute(text(f"SELECT count(*) FROM {table} WHERE {where}"), p).scalar_one()  # noqa: S608


@pytest.mark.parametrize("table", TABLES)
def test_rls_is_enabled_and_forced(engines: dict[str, Engine], table: str) -> None:
    with engines["app"].connect() as c:
        flags = c.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": table},
        ).one()
        owner = c.execute(
            text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = :t"), {"t": table}
        ).scalar_one()
    assert flags == (True, True)
    assert owner != "guidance_app"


@pytest.mark.parametrize("table", TABLES)
def test_select_sees_only_own_rows(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    seed_user(app, b)
    with session_scope(a, engine=app) as s:
        owners = {r[0] for r in s.execute(text(f"SELECT owner_user_id FROM {table}"))}  # noqa: S608
    assert owners == {a}


@pytest.mark.parametrize("table", TABLES)
def test_update_cannot_touch_other_users_rows(engines: dict[str, Engine], table: str) -> None:
    app, spec = engines["app"], SPEC[table]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    ids_b = seed_user(app, b)
    with session_scope(a, engine=app) as s:
        res = s.execute(
            text(f"UPDATE {table} SET {spec['set']} WHERE {spec['idcol']} = :i"),  # noqa: S608
            {"i": ids_b[spec["key"]]},
        )
        assert cast("CursorResult[Any]", res).rowcount == 0
        # and an unconditional update only reaches A's own rows
        res = s.execute(text(f"UPDATE {table} SET {spec['set']}"))  # noqa: S608
        assert cast("CursorResult[Any]", res).rowcount == 1
    changed = spec["set"]
    assert count(app, b, table, changed) == 0


@pytest.mark.parametrize("table", TABLES)
def test_delete_cannot_touch_other_users_rows(engines: dict[str, Engine], table: str) -> None:
    app, spec = engines["app"], SPEC[table]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    ids_b = seed_user(app, b)
    with session_scope(a, engine=app) as s:
        res = s.execute(
            text(f"DELETE FROM {table} WHERE {spec['idcol']} = :i"),  # noqa: S608
            {"i": ids_b[spec["key"]]},
        )
        assert cast("CursorResult[Any]", res).rowcount == 0
        res = s.execute(text(f"DELETE FROM {table}"))  # noqa: S608
        assert cast("CursorResult[Any]", res).rowcount == 1
    assert count(app, b, table) == 1


@pytest.mark.parametrize("table", TABLES)
def test_insert_for_other_user_is_rejected(engines: dict[str, Engine], table: str) -> None:
    app, spec = engines["app"], SPEC[table]
    a, b = uid("a"), uid("b")
    ids_a = seed_user(app, a)
    ids_b = seed_user(app, b)
    # owner = B while acting as A: against B's own document (RLS) and against A's (FK)
    for target in (ids_b, ids_a):
        with (
            pytest.raises(DBAPIError),
            session_scope(a, engine=app) as s,
        ):
            s.execute(text(spec["insert"]), {"n": uid(), "owner": b, "doc": target["doc"]})
    assert count(app, b, table) == 1


@pytest.mark.parametrize("table", ["document_field", "private_passage", "ingest_job"])
def test_child_cannot_attach_to_other_users_document(
    engines: dict[str, Engine], table: str
) -> None:
    app, spec = engines["app"], SPEC[table]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    ids_b = seed_user(app, b)
    with pytest.raises(DBAPIError), session_scope(a, engine=app) as s:
        s.execute(text(spec["insert"]), {"n": uid(), "owner": a, "doc": ids_b["doc"]})


@pytest.mark.parametrize("table", TABLES)
def test_cannot_reassign_owner(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    seed_user(app, b)
    with pytest.raises(DBAPIError), session_scope(a, engine=app) as s:
        s.execute(text(f"UPDATE {table} SET owner_user_id = :b"), {"b": b})  # noqa: S608
    # also cannot pull B's row to A
    with session_scope(a, engine=app) as s:
        res = s.execute(
            text(f"UPDATE {table} SET owner_user_id = :a WHERE owner_user_id = :b"),  # noqa: S608
            {"a": a, "b": b},
        )
        assert cast("CursorResult[Any]", res).rowcount == 0


@pytest.mark.parametrize("table", TABLES)
def test_no_user_sees_nothing_and_cannot_write(engines: dict[str, Engine], table: str) -> None:
    app, spec = engines["app"], SPEC[table]
    a = uid("a")
    ids = seed_user(app, a)
    assert count(app, None, table) == 0
    assert count(app, "", table) == 0
    with pytest.raises(DBAPIError), session_scope(None, engine=app) as s:
        s.execute(text(spec["insert"]), {"n": uid(), "owner": "", "doc": ids["doc"]})
    with session_scope(None, engine=app) as s:
        assert cast("CursorResult[Any]", s.execute(text(f"DELETE FROM {table}"))).rowcount == 0  # noqa: S608


# ---- guidance_worker ----------------------------------------------------------------------


@pytest.mark.parametrize("table", ["document", "document_field", "private_passage"])
def test_worker_sees_private_rows_only_with_a_user(engines: dict[str, Engine], table: str) -> None:
    app, worker = engines["app"], engines["worker"]
    a, b = uid("a"), uid("b")
    seed_user(app, a)
    seed_user(app, b)
    assert count(worker, None, table) == 0
    assert count(worker, a, table) == 1
    assert count(worker, "", table) == 0


def test_worker_sees_all_jobs_without_user_but_cannot_reassign_or_insert(
    engines: dict[str, Engine],
) -> None:
    app, worker = engines["app"], engines["worker"]
    a, b = uid("a"), uid("b")
    ids_a = seed_user(app, a)
    ids_b = seed_user(app, b)
    with session_scope(None, engine=worker) as s:
        seen = {r[0] for r in s.execute(text("SELECT owner_user_id FROM ingest_job"))}
    assert {a, b} <= seen
    # bookkeeping columns are writable ...
    with session_scope(None, engine=worker) as s:
        res = s.execute(
            text("UPDATE ingest_job SET locked_by = 'w' WHERE id = :i"), {"i": ids_a["job"]}
        )
        assert cast("CursorResult[Any]", res).rowcount == 1
    # ... ownership is not, and the worker cannot insert or delete jobs
    with pytest.raises(DBAPIError), session_scope(None, engine=worker) as s:
        s.execute(text("UPDATE ingest_job SET owner_user_id = :a WHERE id = :i"),
                  {"a": a, "i": ids_b["job"]})  # fmt: skip
    with pytest.raises(DBAPIError), session_scope(None, engine=worker) as s:
        s.execute(text("DELETE FROM ingest_job"))
    with pytest.raises(DBAPIError), session_scope(a, engine=worker) as s:
        s.execute(SPEC_INSERT_JOB, {"n": uid(), "owner": a, "doc": ids_a["doc"]})


SPEC_INSERT_JOB = text(SPEC["ingest_job"]["insert"])


def test_worker_role_is_not_privileged(engines: dict[str, Engine]) -> None:
    with engines["worker"].connect() as c:
        role = c.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
        assert c.execute(text("SELECT current_user")).scalar_one() == "guidance_worker"
    assert role == (False, False, False, False, False)


# ---- guidance_public ----------------------------------------------------------------------


@pytest.mark.parametrize("table", TABLES)
def test_public_role_has_no_access(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    seed_user(app, uid("a"))
    with app.connect() as c:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "REFERENCES", "TRIGGER"):
            assert not c.execute(
                text("SELECT has_table_privilege('guidance_public', :t, :p)"),
                {"t": table, "p": priv},
            ).scalar_one()
    with pytest.raises(DBAPIError), engines["public"].connect() as c:
        c.execute(text(f"SELECT * FROM {table}"))  # noqa: S608


# ---- stores -------------------------------------------------------------------------------


def test_document_store_round_trip_and_isolation(engines: dict[str, Engine]) -> None:
    store = PgDocumentStore(engines["app"])
    a, b = uid("a"), uid("b")

    async def go() -> None:
        created = await store.create(a, doc_dict(owner_user_id=b))  # owner arg is ignored
        assert created["owner_user_id"] == a
        did = created["id"]
        assert created["status"] == "queued"
        assert (await store.get(a, did) or {})["sha256"] == "ab" * 32
        assert await store.get(b, did) is None
        assert await store.list(b) == []
        assert [d["id"] for d in await store.list(a)] == [did]
        assert not await store.set_status(b, did, "failed", "x")
        assert await store.set_status(a, did, "needs_review", "ocr_not_supported")
        got = await store.get(a, did)
        assert got and got["status"] == "needs_review" and got["error_code"] == "ocr_not_supported"
        assert got["updated_at"] >= got["created_at"]
        with pytest.raises(LookupError):
            await store.save_fields(b, did, [{"name": "insured_name", "value": "x"}])
        await store.save_fields(
            a,
            did,
            [
                {"name": "policy_number", "value": "FAKE-0001", "page": 1, "quote": "FAKE-0001"},
                {"name": "insured_name", "value": None},
            ],
        )
        await store.save_fields(
            a, did, [{"name": "insured_name", "value": "Test Person", "page": 1}]
        )
        fields = {f["name"]: f for f in await store.get_fields(a, did)}
        assert fields["policy_number"]["quote"] == "FAKE-0001"
        assert fields["insured_name"]["value"] == "Test Person"
        assert await store.get_fields(b, did) == []
        assert not await store.delete(b, did)
        assert await store.get(a, did) is not None
        assert await store.delete(a, did)
        assert not await store.delete(a, did)
        assert await store.get(a, did) is None

    asyncio.run(go())


def test_document_store_rejects_bad_values(engines: dict[str, Engine]) -> None:
    store = PgDocumentStore(engines["app"])
    with pytest.raises(ValueError):
        asyncio.run(store.create(uid(), {"kind": "policy"}))
    with pytest.raises(DBAPIError):
        asyncio.run(store.create(uid(), doc_dict(status="bogus")))


def test_cascade_delete_removes_fields_passages_and_jobs(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    docs, jobs, passages = PgDocumentStore(app), PgJobQueue(app), PgPrivatePassageStore(app)
    a = uid("a")

    async def go() -> str:
        did = (await docs.create(a, doc_dict()))["id"]
        await docs.save_fields(a, did, [{"name": "policy_number", "value": "FAKE-1"}])
        await passages.replace_document(a, did, [{"text": "waiting period", "embedding": vec(1)}])
        await jobs.enqueue(a, did)
        for t in ("document_field", "private_passage", "ingest_job"):
            assert count(app, a, t) == 1
        assert await docs.delete(a, did)
        return did

    did = asyncio.run(go())
    for t in TABLES:
        assert count(app, a, t) == 0, t
    assert did


def test_passage_replace_is_atomic_and_scoped(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    docs, passages = PgDocumentStore(app), PgPrivatePassageStore(app)
    a, b = uid("a"), uid("b")

    async def go() -> None:
        did = (await docs.create(a, doc_dict()))["id"]
        await passages.replace_document(a, did, [{"text": f"old {i}"} for i in range(3)])
        assert count(app, a, "private_passage") == 3
        await passages.replace_document(a, did, [{"text": "new one", "page": 2, "heading": "H"}])
        assert count(app, a, "private_passage") == 1
        with session_scope(a, engine=app) as s:
            assert s.execute(text("SELECT text FROM private_passage")).scalar_one() == "new one"
        # failure mid-way (duplicate ids) rolls back: the old passage survives
        with pytest.raises(DBAPIError):
            await passages.replace_document(
                a, did, [{"id": "dup", "text": "x"}, {"id": "dup", "text": "y"}]
            )
        assert count(app, a, "private_passage") == 1
        # another user cannot replace (or probe) a document that is not theirs
        with pytest.raises(LookupError):
            await passages.replace_document(b, did, [{"text": "evil"}])
        assert count(app, a, "private_passage") == 1
        await passages.replace_document(a, did, [])
        assert count(app, a, "private_passage") == 0

    asyncio.run(go())


def test_search_returns_only_callers_passages(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    docs, passages = PgDocumentStore(app), PgPrivatePassageStore(app)
    a, b = uid("a"), uid("b")

    async def go() -> None:
        da = (await docs.create(a, doc_dict()))["id"]
        db_ = (await docs.create(b, doc_dict()))["id"]
        await passages.replace_document(
            a, da, [{"id": f"{da}-1", "text": "waiting period of thirty days", "embedding": vec(5)}]
        )
        await passages.replace_document(
            b,
            db_,
            [
                {"id": f"{db_}-1", "text": "waiting period of ninety days", "embedding": vec(5)},
                {"id": f"{db_}-2", "text": "unrelated exclusion", "embedding": vec(6)},
            ],
        )
        ft_a = await passages.fulltext(a, "waiting period", 10)
        assert [h["id"] for h in ft_a] == [f"{da}-1"]
        assert ft_a[0]["document_id"] == da and ft_a[0]["score"] > 0
        assert {h["id"] for h in await passages.fulltext(b, "waiting period", 10)} == {f"{db_}-1"}
        assert await passages.fulltext(uid("c"), "waiting period", 10) == []
        # B has an identical vector, yet A only ever gets A's passage
        assert [h["id"] for h in await passages.vector(a, vec(5), 10)] == [f"{da}-1"]
        assert {h["id"] for h in await passages.vector(b, vec(5), 10)} == {f"{db_}-1", f"{db_}-2"}
        assert await passages.vector(uid("c"), vec(5), 10) == []

    asyncio.run(go())


# ---- job queue ----------------------------------------------------------------------------


@pytest.fixture
def queue_env(fresh_db: tuple[str, str]) -> Iterator[tuple[Engine, Engine, str]]:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    app_e, worker_e = make_engine(app), make_engine(derive_worker_url(owner))
    yield app_e, worker_e, owner
    app_e.dispose()
    worker_e.dispose()


def _enqueue_many(app: Engine, user: str, n: int) -> list[str]:
    docs, jobs = PgDocumentStore(app), PgJobQueue(app)

    async def go() -> list[str]:
        out = []
        for _ in range(n):
            did = (await docs.create(user, doc_dict()))["id"]
            out.append(await jobs.enqueue(user, did))
        return out

    return asyncio.run(go())


def test_claim_lifecycle_and_run_after(queue_env: tuple[Engine, Engine, str]) -> None:
    app, worker, _ = queue_env
    q_worker = PgJobQueue(worker)
    a = uid("a")
    (job_id,) = _enqueue_many(app, a, 1)

    claimed = asyncio.run(q_worker.claim("w1"))
    assert claimed and claimed["id"] == job_id and claimed["owner_user_id"] == a
    assert claimed["attempts"] == 1
    assert asyncio.run(q_worker.claim("w2")) is None  # running jobs are not handed out again

    future = datetime.now(UTC) + timedelta(hours=1)
    asyncio.run(q_worker.fail(job_id, "boom", retry_at=future))
    assert asyncio.run(q_worker.claim("w1")) is None  # run_after in the future
    asyncio.run(q_worker.fail(job_id, "boom", retry_at=datetime.now(UTC) - timedelta(seconds=1)))
    again = asyncio.run(q_worker.claim("w1"))
    assert again and again["id"] == job_id and again["attempts"] == 2

    asyncio.run(q_worker.fail(job_id, "gave_up"))
    assert asyncio.run(q_worker.claim("w1")) is None
    with session_scope(a, engine=app) as s:
        row = s.execute(text("SELECT state, error_code FROM ingest_job")).one()
    assert tuple(row) == ("failed", "gave_up")

    (job2,) = _enqueue_many(app, a, 1)
    got = asyncio.run(q_worker.claim("w1"))
    assert got and got["id"] == job2
    asyncio.run(q_worker.complete(job2))
    with session_scope(a, engine=app) as s:
        states = {r[0] for r in s.execute(text("SELECT state FROM ingest_job"))}
    assert states == {"failed", "done"}


def test_claim_skips_rows_locked_by_another_transaction(
    queue_env: tuple[Engine, Engine, str],
) -> None:
    app, worker, owner = queue_env
    (job_id,) = _enqueue_many(app, uid("a"), 1)
    other = make_engine(derive_worker_url(owner))
    try:
        with other.connect() as c:
            c.execute(text("SELECT id FROM ingest_job WHERE id = :i FOR UPDATE"), {"i": job_id})
            assert asyncio.run(PgJobQueue(worker).claim("w1")) is None  # skipped, not blocked
            c.rollback()
        assert asyncio.run(PgJobQueue(worker).claim("w1")) is not None
    finally:
        other.dispose()


def test_concurrent_claims_never_return_the_same_job(
    queue_env: tuple[Engine, Engine, str],
) -> None:
    app, worker, _ = queue_env
    queued = set(_enqueue_many(app, uid("a"), 12))
    q = PgJobQueue(worker)

    def drain(name: str) -> list[str]:
        got: list[str] = []
        while (job := asyncio.run(q.claim(name))) is not None:
            got.append(job["id"])
        return got

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(drain, [f"w{i}" for i in range(4)]))
    flat = [j for r in results for j in r]
    assert len(flat) == len(set(flat)) == 12
    assert set(flat) == queued


def test_two_simultaneous_claims_for_one_job(queue_env: tuple[Engine, Engine, str]) -> None:
    app, worker, _ = queue_env
    _enqueue_many(app, uid("a"), 1)
    q = PgJobQueue(worker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        got = list(pool.map(lambda n: asyncio.run(q.claim(n)), ["w1", "w2"]))
    assert sum(g is not None for g in got) == 1


# ---- migration ----------------------------------------------------------------------------


def test_migration_0003_is_repeatable(fresh_db: tuple[str, str]) -> None:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "downgrade", "0002")
    app_e = make_engine(app)
    try:
        with app_e.connect() as c:
            assert all(
                c.execute(text("SELECT to_regclass(:t)"), {"t": t}).scalar_one() is None
                for t in TABLES
            )
            # earlier slices remain intact
            assert c.execute(text("SELECT count(*) FROM knowledge_passage")).scalar_one() == 0
        run_migrations(owner, "upgrade", "head")
        run_migrations(owner, "upgrade", "head")
        a = uid("a")
        seed_user(app_e, a)
        assert count(app_e, a, "document") == 1
        assert count(app_e, a, "private_passage") == 1
    finally:
        app_e.dispose()
