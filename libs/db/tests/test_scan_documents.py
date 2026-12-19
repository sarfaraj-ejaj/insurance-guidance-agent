"""Migration 0006: scanned pages, field provenance, confirmations and stale-job reclaim."""

import asyncio
import logging
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import pytest
from guidance_db import JobAlreadyOpen, VersionConflict
from guidance_db.claim_store import PgClaimStore
from guidance_db.document_store import PgDocumentStore, PgJobQueue, PgPrivatePassageStore
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine, session_scope
from guidance_db.urls import derive_auth_url, derive_public_url, derive_worker_url
from sqlalchemy import CursorResult, Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

PAGE = "document_page"
CONF = "document_field_confirmation"
NEW_TABLES = (PAGE, CONF)
VERBS = ("SELECT", "INSERT", "UPDATE", "DELETE")
GRANTS: dict[str, dict[str, set[str]]] = {
    PAGE: {
        "guidance_app": {"SELECT"},
        "guidance_worker": {"SELECT", "INSERT", "DELETE"},
        "guidance_public": set(),
        "guidance_auth": set(),
    },
    CONF: {
        "guidance_app": {"SELECT", "INSERT"},
        "guidance_worker": set(),
        "guidance_public": set(),
        "guidance_auth": set(),
    },
}
NEW_COLUMNS = {
    "document_field": {"text_source", "confidence", "bbox"},
    "private_passage": {"text_source", "quality"},
    "claim_item": {"text_source"},
}
INSERT = {
    PAGE: "INSERT INTO document_page (document_id, owner_user_id, page, text_source, quality) "
    "VALUES (:doc, :owner, 9, 'ocr', 'good')",
    CONF: "INSERT INTO document_field_confirmation (id, document_id, owner_user_id, name, "
    "version, action, value) VALUES (:n, :doc, :owner, 'sum_insured', 9, 'corrected', 'x')",
}
UPDATE = {PAGE: "quality = 'poor'", CONF: "value = 'changed'"}


def uid(prefix: str = "u") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def doc_dict() -> dict[str, Any]:
    return {
        "kind": "policy", "content_type": "image/png", "size_bytes": 10,
        "page_count": 2, "sha256": "ab" * 32, "blob_key": "ab" * 32,
    }  # fmt: skip


@pytest.fixture(scope="module")
def engines(migrated_db: tuple[str, str]) -> Iterator[dict[str, Engine]]:
    owner, app = migrated_db
    out = {
        "app": make_engine(app),
        "worker": make_engine(derive_worker_url(owner)),
        "public": make_engine(derive_public_url(owner)),
        "auth": make_engine(derive_auth_url(owner)),
    }
    yield out
    for e in out.values():
        e.dispose()


def new_doc(app: Engine, user: str) -> str:
    return asyncio.run(PgDocumentStore(app).create(user, doc_dict()))["id"]


def seed(engines: dict[str, Engine], user: str) -> str:
    """A document with one page, one scanned field and one confirmation."""
    doc = new_doc(engines["app"], user)
    worker = PgDocumentStore(engines["worker"])
    app = PgDocumentStore(engines["app"])

    async def go() -> None:
        await worker.replace_pages(
            user, doc, [{"page": 1, "text_source": "ocr", "quality": "good", "confidence": 91.5}]
        )
        await worker.save_fields(
            user,
            doc,
            [{"name": "sum_insured", "value": "FAKE-500000", "page": 1, "text_source": "ocr"}],
        )
        await app.add_confirmation(user, doc, "sum_insured", "confirmed", "FAKE-500000", 0)

    asyncio.run(go())
    return doc


def count(engine: Engine, user: str | None, table: str, where: str = "true", **p: Any) -> int:
    with session_scope(user, engine=engine) as s:
        return s.execute(text(f"SELECT count(*) FROM {table} WHERE {where}"), p).scalar_one()  # noqa: S608


def rowcount(engine: Engine, user: str | None, sql: str, **p: Any) -> int:
    with session_scope(user, engine=engine) as s:
        return cast("CursorResult[Any]", s.execute(text(sql), p)).rowcount


# ---- schema and grants --------------------------------------------------------------------


@pytest.mark.parametrize("table", NEW_TABLES)
def test_rls_is_enabled_and_forced(engines: dict[str, Engine], table: str) -> None:
    with engines["app"].connect() as c:
        flags = c.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": table},
        ).one()
    assert flags == (True, True)


@pytest.mark.parametrize("table", NEW_TABLES)
def test_grant_matrix_is_exact(engines: dict[str, Engine], table: str) -> None:
    with engines["app"].connect() as c:
        for role, allowed in GRANTS[table].items():
            for verb in (*VERBS, "TRUNCATE", "REFERENCES", "TRIGGER"):
                got = c.execute(
                    text("SELECT has_table_privilege(:r, :t, :p)"),
                    {"r": role, "t": table, "p": verb},
                ).scalar_one()
                assert got == (verb in allowed), (role, table, verb)


@pytest.mark.parametrize("table", NEW_TABLES)
@pytest.mark.parametrize("role", ["app", "worker", "public", "auth"])
def test_every_verb_for_every_role(engines: dict[str, Engine], table: str, role: str) -> None:
    """Run the statements for real: denied verbs raise, allowed ones succeed."""
    a = uid("a")
    doc = seed(engines, a)
    allowed = GRANTS[table][f"guidance_{role}"]
    statements = {
        "SELECT": f"SELECT * FROM {table}",  # noqa: S608
        "INSERT": INSERT[table],
        "UPDATE": f"UPDATE {table} SET {UPDATE[table]}",  # noqa: S608
        "DELETE": f"DELETE FROM {table}",  # noqa: S608
    }
    for verb, sql in statements.items():
        params = {"doc": doc, "owner": a, "n": uid()} if verb == "INSERT" else {}
        if verb in allowed:
            with session_scope(a, engine=engines[role]) as s:
                s.execute(text(sql), params)
        else:
            with pytest.raises(DBAPIError), session_scope(a, engine=engines[role]) as s:
                s.execute(text(sql), params)


@pytest.mark.parametrize("table", NEW_TABLES)
def test_users_are_isolated(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    doc_a, doc_b = seed(engines, a), seed(engines, b)
    with session_scope(a, engine=app) as s:
        owners = {r[0] for r in s.execute(text(f"SELECT owner_user_id FROM {table}"))}  # noqa: S608
    assert owners == {a}
    assert count(app, None, table) == 0
    assert count(app, "", table) == 0
    writer = engines["worker" if table == PAGE else "app"]
    # owner = B while acting as A, and A as owner of a child of B's document (composite key)
    for owner, doc in ((b, doc_b), (b, doc_a), (a, doc_b)):
        with pytest.raises(DBAPIError), session_scope(a, engine=writer) as s:
            s.execute(text(INSERT[table]), {"doc": doc, "owner": owner, "n": uid()})
    with pytest.raises(DBAPIError), session_scope(None, engine=writer) as s:
        s.execute(text(INSERT[table]), {"doc": doc_a, "owner": a, "n": uid()})
    assert count(app, b, table) == 1


def test_worker_cannot_delete_another_users_pages(engines: dict[str, Engine]) -> None:
    a, b = uid("a"), uid("b")
    seed(engines, a)
    seed(engines, b)
    assert rowcount(engines["worker"], a, "DELETE FROM document_page") == 1
    assert rowcount(engines["worker"], None, "DELETE FROM document_page") == 0
    assert count(engines["app"], b, PAGE) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO document_page (document_id, owner_user_id, page, text_source, quality) "
        "VALUES (:doc, :u, 2, 'vision', 'good')",
        "INSERT INTO document_page (document_id, owner_user_id, page, text_source, quality) "
        "VALUES (:doc, :u, 2, 'ocr', 'fine')",
        "INSERT INTO document_page (document_id, owner_user_id, page, text_source, quality, "
        "confidence) VALUES (:doc, :u, 2, 'ocr', 'good', 101)",
        "INSERT INTO document_field (document_id, owner_user_id, name, text_source) "
        "VALUES (:doc, :u, 'x', 'vision')",
        "INSERT INTO private_passage (id, document_id, owner_user_id, text, quality) "
        "VALUES (:doc || 'x', :doc, :u, 't', 'fine')",
    ],
)
def test_worker_written_checks(engines: dict[str, Engine], sql: str) -> None:
    a = uid("a")
    doc = new_doc(engines["app"], a)
    with pytest.raises(DBAPIError), session_scope(a, engine=engines["worker"]) as s:
        s.execute(text(sql), {"doc": doc, "u": a})


@pytest.mark.parametrize(
    ("name", "version", "action", "value"),
    [
        ("shoe_size", 1, "corrected", "x"),
        ("sum_insured", 0, "corrected", "x"),
        ("sum_insured", 1, "maybe", "x"),
        ("sum_insured", 1, "rejected", "x"),
        ("sum_insured", 1, "confirmed", None),
    ],
)
def test_confirmation_checks(
    engines: dict[str, Engine], name: str, version: int, action: str, value: str | None
) -> None:
    a = uid("a")
    doc = new_doc(engines["app"], a)
    with pytest.raises(DBAPIError), session_scope(a, engine=engines["app"]) as s:
        s.execute(
            text(
                "INSERT INTO document_field_confirmation (id, document_id, owner_user_id, name, "
                "version, action, value) VALUES (:i, :d, :u, :n, :v, :a, :val)"
            ),
            {"i": uid(), "d": doc, "u": a, "n": name, "v": version, "a": action, "val": value},
        )


# ---- stores -------------------------------------------------------------------------------


def test_pages_round_trip_and_replace(engines: dict[str, Engine]) -> None:
    worker, app = PgDocumentStore(engines["worker"]), PgDocumentStore(engines["app"])
    a, b = uid("a"), uid("b")
    doc = new_doc(engines["app"], a)

    async def go() -> None:
        await worker.replace_pages(a, doc, [{"page": 7, "text_source": "ocr", "quality": "poor"}])
        await worker.replace_pages(
            a,
            doc,
            [
                {"page": 2, "text_source": "ocr", "quality": "unreadable",
                 "confidence": 12.5, "reasons": ("blurry", "dark"), "engine": "fake 1 eng"},
                {"page": 1, "text_source": "text_layer", "quality": "good"},
            ],
        )  # fmt: skip
        assert await app.get_pages(a, doc) == [
            {"page": 1, "text_source": "text_layer", "quality": "good",
             "confidence": None, "reasons": [], "engine": None},
            {"page": 2, "text_source": "ocr", "quality": "unreadable",
             "confidence": 12.5, "reasons": ["blurry", "dark"], "engine": "fake 1 eng"},
        ]  # fmt: skip
        assert await app.get_pages(b, doc) == []
        with pytest.raises(LookupError):
            await worker.replace_pages(b, doc, [])
        # failure mid-way (duplicate page) keeps the old pages
        row = {"page": 1, "text_source": "ocr", "quality": "good"}
        with pytest.raises(DBAPIError):
            await worker.replace_pages(a, doc, [row, row])
        assert len(await app.get_pages(a, doc)) == 2
        with pytest.raises(ValueError):
            await worker.replace_pages(a, doc, [{**row, "words": []}])
        await worker.replace_pages(a, doc, [])
        assert await app.get_pages(a, doc) == []

    asyncio.run(go())


def test_field_states_and_history(engines: dict[str, Engine]) -> None:
    worker, app = PgDocumentStore(engines["worker"]), PgDocumentStore(engines["app"])
    a, b = uid("a"), uid("b")
    doc = new_doc(engines["app"], a)
    reading = {
        "name": "sum_insured", "value": "FAKE-7500000", "page": 1, "quote": "FAKE-7500000",
        "text_source": "ocr", "confidence": 88.0, "bbox": (1.0, 2.0, 3.0, 4.0),
    }  # fmt: skip

    async def go() -> None:
        await worker.save_fields(a, doc, [reading, {"name": "insured_name", "value": "Test P"}])
        states = {f["name"]: f for f in await app.get_field_states(a, doc)}
        assert states["sum_insured"] == {
            "name": "sum_insured", "read_value": "FAKE-7500000", "read_by": "ocr",
            "confidence": 88.0, "page": 1, "quote": "FAKE-7500000", "bbox": [1.0, 2.0, 3.0, 4.0],
            "action": None, "user_value": None, "version": 0,
            "confirmed_read_value": None, "confirmed_at": None,
        }  # fmt: skip
        assert states["insured_name"]["read_by"] == "text_layer"
        assert states["insured_name"]["bbox"] is None

        first = await app.add_confirmation(
            a, doc, "sum_insured", "corrected", "FAKE-500000", expected_version=0
        )
        assert first["version"] == 1 and first["user_value"] == "FAKE-500000"
        assert first["confirmed_read_value"] == "FAKE-7500000"
        for stale in (0, 2):
            with pytest.raises(VersionConflict):
                await app.add_confirmation(a, doc, "sum_insured", "rejected", None, stale)
        second = await app.add_confirmation(a, doc, "sum_insured", "rejected", None, 1)
        assert (second["version"], second["action"], second["user_value"]) == (2, "rejected", None)

        # reprocessing changes the reading, never what the user said
        await worker.save_fields(
            a, doc, [{"name": "sum_insured", "value": None, "text_source": "ocr"}]
        )
        state = {f["name"]: f for f in await app.get_field_states(a, doc)}["sum_insured"]
        assert (state["read_value"], state["confidence"], state["bbox"]) == (None, None, None)
        assert (state["version"], state["action"]) == (2, "rejected")

        history = await app.get_history(a, doc, "sum_insured")
        assert [(h["version"], h["action"], h["value"], h["read_value"]) for h in history] == [
            (2, "rejected", None, "FAKE-7500000"),
            (1, "corrected", "FAKE-500000", "FAKE-7500000"),
        ]
        assert await app.get_history(a, doc, "insured_name") == []
        assert await app.get_history(b, doc, "sum_insured") == []
        assert await app.get_field_states(b, doc) == []
        with pytest.raises(LookupError):
            await app.add_confirmation(b, doc, "sum_insured", "corrected", "x", 2)
        # a confirmation with no reading row is still shown
        await app.add_confirmation(a, doc, "policy_number", "corrected", "FAKE-9", 0)
        state = {f["name"]: f for f in await app.get_field_states(a, doc)}["policy_number"]
        assert (state["read_value"], state["read_by"], state["user_value"]) == (
            None,
            "text_layer",
            "FAKE-9",
        )

    asyncio.run(go())


def test_store_refusals_never_echo_values(
    engines: dict[str, Engine], caplog: pytest.LogCaptureFixture
) -> None:
    app = PgDocumentStore(engines["app"])
    a = uid("a")
    doc = new_doc(engines["app"], a)
    secret = "FAKE-SECRET-VALUE"
    bad = [
        ("shoe_size", "corrected", secret),
        ("sum_insured", "maybe", secret),
        ("sum_insured", "rejected", secret),
        ("sum_insured", "corrected", None),
    ]
    caplog.set_level(logging.DEBUG)
    for name, action, value in bad:
        with pytest.raises(ValueError) as err:
            asyncio.run(app.add_confirmation(a, doc, name, action, value, 0))
        assert secret not in str(err.value)
    with pytest.raises(ValueError) as err:
        asyncio.run(app.save_fields(a, doc, [{"name": "x", "value": secret, "read_by": "ocr"}]))
    assert secret not in str(err.value)
    with pytest.raises(DBAPIError) as dberr:  # engine must not print bound parameters
        asyncio.run(app.save_fields(a, doc, [{"name": "x", "value": secret, "text_source": "no"}]))
    assert "parameters hidden" in str(dberr.value)
    assert secret not in caplog.text


def test_concurrent_confirmations_have_one_winner(engines: dict[str, Engine]) -> None:
    app = PgDocumentStore(engines["app"])
    a = uid("a")
    for _ in range(5):
        doc = new_doc(engines["app"], a)

        def go(value: str, doc: str = doc) -> str:
            try:
                asyncio.run(app.add_confirmation(a, doc, "sum_insured", "corrected", value, 0))
            except VersionConflict:
                return "conflict"
            return "ok"

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = sorted(pool.map(go, ["1", "2", "3", "4"]))
        assert results == ["conflict", "conflict", "conflict", "ok"]
        assert len(asyncio.run(app.get_history(a, doc, "sum_insured"))) == 1


def test_document_delete_cascades_pages_and_confirmations(engines: dict[str, Engine]) -> None:
    a = uid("a")
    doc = seed(engines, a)
    for table in NEW_TABLES:
        assert count(engines["app"], a, table) == 1
    assert asyncio.run(PgDocumentStore(engines["app"]).delete(a, doc))
    for table in NEW_TABLES:
        assert count(engines["app"], a, table) == 0


def test_passages_carry_source_and_quality(engines: dict[str, Engine]) -> None:
    passages = PgPrivatePassageStore(engines["worker"])
    reader = PgPrivatePassageStore(engines["app"])
    a = uid("a")
    doc = new_doc(engines["app"], a)
    vector = [1.0] + [0.0] * 1023

    async def go() -> None:
        await passages.replace_document(
            a,
            doc,
            [
                {"id": f"{doc}-1", "text": "waiting period one", "embedding": vector,
                 "text_source": "ocr", "quality": "poor"},
                {"id": f"{doc}-2", "text": "waiting period two", "embedding": vector},
            ],
        )  # fmt: skip
        expected = {f"{doc}-1": ("ocr", "poor"), f"{doc}-2": ("text_layer", "good")}
        for hits in (
            await reader.fulltext(a, "waiting period", 5),
            await reader.vector(a, vector, 5),
        ):
            assert {h["id"]: (h["text_source"], h["quality"]) for h in hits} == expected
        with pytest.raises(ValueError):
            await passages.replace_document(a, doc, [{"text": "t", "read_by": "ocr"}])

    asyncio.run(go())


def test_claim_items_keep_text_source(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    store = PgClaimStore(app)
    a = uid("a")
    doc = new_doc(app, a)
    case = {
        "claim_type": "cashless", "policy_document_id": doc,
        "generator_version": "g", "catalogue_version": "c",
    }  # fmt: skip
    item = {"category": "step", "found": False, "label_code": "l"}
    created = asyncio.run(
        store.create_case(
            a, case, [{**item, "item_code": "x", "text_source": "ocr"}, {**item, "item_code": "y"}]
        )
    )
    assert [i["text_source"] for i in created["items"]] == ["ocr", None]


def test_has_open_job(engines: dict[str, Engine]) -> None:
    jobs, worker = PgJobQueue(engines["app"]), PgJobQueue(engines["worker"])
    a, b = uid("a"), uid("b")
    doc = new_doc(engines["app"], a)

    async def go() -> None:
        assert not await jobs.has_open_job(a, doc)
        job = await jobs.enqueue(a, doc)
        assert await jobs.has_open_job(a, doc)
        assert not await jobs.has_open_job(b, doc)
        with session_scope(None, engine=engines["worker"]) as s:
            s.execute(text("UPDATE ingest_job SET state = 'running' WHERE id = :i"), {"i": job})
        assert await jobs.has_open_job(a, doc)
        await worker.complete(job)
        assert not await jobs.has_open_job(a, doc)
        await jobs.enqueue(a, doc)
        with session_scope(None, engine=engines["worker"]) as s:
            s.execute(text("UPDATE ingest_job SET state = 'failed'"))
        assert not await jobs.has_open_job(a, doc)

    asyncio.run(go())


# ---- one open job per document -------------------------------------------------------------


def test_second_open_job_is_refused(engines: dict[str, Engine]) -> None:
    jobs, worker = PgJobQueue(engines["app"]), PgJobQueue(engines["worker"])
    docs = PgDocumentStore(engines["app"])
    a, b = uid("a"), uid("b")
    doc = new_doc(engines["app"], a)

    async def status() -> tuple[str, str | None]:
        row = await docs.get(a, doc)
        assert row
        return row["status"], row["error_code"]

    async def go() -> None:
        job = await jobs.enqueue(a, doc)
        await docs.set_status(a, doc, "needs_review", "x")
        for mark in (False, True):
            with pytest.raises(JobAlreadyOpen):
                await jobs.enqueue(a, doc, mark_queued=mark)
        assert await status() == ("needs_review", "x")  # a refused enqueue changes nothing
        with session_scope(None, engine=engines["worker"]) as s:
            s.execute(text("UPDATE ingest_job SET state = 'running' WHERE id = :i"), {"i": job})
        with pytest.raises(JobAlreadyOpen):
            await jobs.enqueue(a, doc)
        # another user learns nothing about A's open job: same error as for a closed one
        with pytest.raises(DBAPIError):
            await jobs.enqueue(b, doc)
        await worker.complete(job)
        second = await jobs.enqueue(a, doc, mark_queued=True)
        assert await status() == ("queued", None)
        await worker.fail(second, "boom")
        await jobs.enqueue(a, doc)
        assert count(engines["app"], a, "ingest_job") == 3

    asyncio.run(go())


def test_concurrent_enqueues_have_one_winner(engines: dict[str, Engine]) -> None:
    jobs = PgJobQueue(engines["app"])
    a = uid("a")
    for _ in range(5):
        doc = new_doc(engines["app"], a)

        def go(_: int, doc: str = doc) -> bool:
            try:
                asyncio.run(jobs.enqueue(a, doc, mark_queued=True))
            except JobAlreadyOpen:
                return False
            return True

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sorted(pool.map(go, range(4))) == [False, False, False, True]


# ---- stale job reclaim --------------------------------------------------------------------


def _age_lock(worker: Engine, job: str, minutes: int) -> None:
    with session_scope(None, engine=worker) as s:
        s.execute(
            text(
                "UPDATE ingest_job SET locked_at = now() - make_interval(mins => :m) WHERE id = :i"
            ),
            {"m": minutes, "i": job},
        )


@pytest.fixture
def queue_env(fresh_db: tuple[str, str]) -> Iterator[tuple[Engine, Engine]]:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    app_e, worker_e = make_engine(app), make_engine(derive_worker_url(owner))
    yield app_e, worker_e
    app_e.dispose()
    worker_e.dispose()


def test_stale_running_job_is_reclaimed_once(queue_env: tuple[Engine, Engine]) -> None:
    app, worker = queue_env
    q = PgJobQueue(worker)
    a = uid("a")
    job = asyncio.run(PgJobQueue(app).enqueue(a, new_doc(app, a)))
    first = asyncio.run(q.claim("w1"))
    assert first and first["attempts"] == 1
    _age_lock(worker, job, 19)
    assert asyncio.run(q.claim("w2")) is None  # still live
    _age_lock(worker, job, 21)
    with ThreadPoolExecutor(max_workers=4) as pool:
        got = [j for j in pool.map(lambda n: asyncio.run(q.claim(n)), "abcd") if j]
    assert [(j["id"], j["attempts"]) for j in got] == [(job, 2)]
    _age_lock(worker, job, 21)
    asyncio.run(q.complete(job))
    assert asyncio.run(q.claim("w3")) is None  # finished jobs are never reclaimed


# ---- migration ----------------------------------------------------------------------------


def _columns(engine: Engine, table: str) -> set[str]:
    with engine.connect() as c:
        return set(
            c.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
                {"t": table},
            ).scalars()
        )


def test_migration_0006_round_trip(fresh_db: tuple[str, str]) -> None:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "0005")
    app_e = make_engine(app)
    try:
        a = uid("a")
        doc = f"d_{uuid.uuid4().hex[:8]}"
        with session_scope(a, engine=app_e) as s:  # rows written before 0006
            s.execute(
                text(
                    "INSERT INTO document (id, owner_user_id, kind, content_type, size_bytes, "
                    "sha256, blob_key) VALUES (:d, :u, 'policy', 'a', 1, 'h', 'k')"
                ),
                {"d": doc, "u": a},
            )
            s.execute(
                text(
                    "INSERT INTO document_field (document_id, owner_user_id, name, value) "
                    "VALUES (:d, :u, 'sum_insured', 'FAKE-1')"
                ),
                {"d": doc, "u": a},
            )
        run_migrations(owner, "upgrade", "head")
        state = asyncio.run(PgDocumentStore(app_e).get_field_states(a, doc))
        assert [(f["read_value"], f["read_by"]) for f in state] == [("FAKE-1", "text_layer")]
        index = text("SELECT to_regclass('ingest_job_open_document_key')")
        with app_e.connect() as c:
            assert c.execute(index).scalar_one() is not None
        run_migrations(owner, "downgrade", "0005")
        with app_e.connect() as c:
            assert c.execute(index).scalar_one() is None
            for table in NEW_TABLES:
                assert c.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar_one() is None
        for table, columns in NEW_COLUMNS.items():
            assert not columns & _columns(app_e, table)
        assert count(app_e, a, "document_field") == 1  # earlier data survives
        run_migrations(owner, "upgrade", "head")
        for table, columns in NEW_COLUMNS.items():
            assert columns <= _columns(app_e, table)
    finally:
        app_e.dispose()
