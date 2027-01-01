"""Regulatory library (migration 0008). Every publisher, title and clause here is invented."""

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from guidance_db.claim_store import PgClaimStore
from guidance_db.document_store import PgDocumentStore
from guidance_db.library_store import (
    LibraryError,
    PgLibraryJobQueue,
    PgLibraryStore,
    PgStaffStore,
    create_staff_user,
    disable_staff_user,
)
from guidance_db.migrate import run_migrations
from guidance_db.regulation_store import PgRegulationStore
from guidance_db.session import make_engine
from guidance_db.urls import derive_library_url, derive_public_url, derive_worker_url
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

CANARY = "zebrafinch"
STAGING = (
    "library_document",
    "library_version",
    "library_passage",
    "library_editor",
    "library_job",
    "library_audit",
)
TABLES = (*STAGING, "staff_user", "staff_session", "regulation_passage")
ROLES = ("guidance_app", "guidance_public", "guidance_worker", "guidance_auth", "guidance_library")


def run[T](coro: Any) -> Any:
    return asyncio.run(coro)


@dataclass
class Lib:
    owner: Engine
    app: Engine
    public: Engine
    worker: Engine
    library: Engine
    store: PgLibraryStore
    jobs: PgLibraryJobQueue
    staff: PgStaffStore
    reg: PgRegulationStore
    preparer: str
    approver: str

    def person(self, role: str) -> str:
        return create_staff_user(
            self.owner,
            username=f"u-{uuid.uuid4().hex[:10]}",
            display_name="Invented Person",
            role=role,
            password_hash="scrypt$fake",  # noqa: S106
            totp_secret="FAKESECRET",  # noqa: S106
        )

    def set_role(self, staff_id: str, role: str) -> None:
        with self.owner.begin() as c:
            c.execute(
                text("UPDATE staff_user SET role = :r WHERE id = :i"), {"r": role, "i": staff_id}
            )

    def document(self, **over: Any) -> str:
        doc = {
            "title": "Invented Circular on Lanterns",
            "publisher": "Fictional Insurance Authority",
            "kind": "circular",
            "temporal_basis": "event_date",
        } | over
        return run(self.store.create_document(self.preparer, doc))

    def version(
        self,
        document_id: str,
        start: date | None = date(2025, 1, 1),
        *,
        end: date | None = None,
        rows: list[dict[str, Any]] | None = None,
        word: str = "lantern",
        **meta: Any,
    ) -> str:
        """A version prepared up to ``in_preparation``."""
        vid = run(
            self.store.create_version(
                self.preparer,
                document_id,
                {"source_url": "https://example.test/fia/1", "licence_basis": "invented"} | meta,
            )
        )
        run(self.store.set_file(self.preparer, vid, "a" * 64, f"lib/{vid}"))
        job = run(self.jobs.claim("w1"))
        assert job is not None and job["version_id"] == vid
        if rows is None:
            rows = [
                {
                    "id": f"{vid}.1.0",
                    "clause_ref": "1",
                    "page": 2,
                    "heading": "Lanterns",
                    "text": f"An insurer is to light the {word} within 7 days.",
                    "embedding": [1.0] + [0.0] * 1023,
                }
            ]
        run(self.jobs.add_passages(job["id"], "w1", rows))
        run(self.jobs.complete(job["id"], "w1"))
        if start is not None:
            self.dates(vid, start, end)
        return vid

    def dates(self, vid: str, start: date, end: date | None = None) -> None:
        run(
            self.store.set_dates(
                self.preparer,
                vid,
                effective_from=start,
                effective_to=end,
                commencement_quote="This comes into force on the stated day.",
                commencement_page=1,
            )
        )

    def submit(self, vid: str) -> str:
        v = run(self.store.get_version(self.preparer, vid))
        digest = uuid.uuid4().hex
        run(self.store.submit(self.preparer, vid, digest, v["revision"]))
        return digest

    def check(self, vid: str, approver: str | None = None) -> None:
        who = approver or self.approver
        ids = [p["id"] for p in run(self.store.list_passages(who, vid))]
        run(self.store.mark_checked(who, vid, ids))

    def publish(self, vid: str) -> str:
        digest = self.submit(vid)
        self.check(vid)
        run(self.store.publish(self.approver, vid, digest))
        return digest

    def get(self, vid: str) -> dict[str, Any]:
        return run(self.store.get_version(self.preparer, vid))

    def hits(
        self, word: str, as_of: date | None = None, *, engine: Engine | None = None
    ) -> list[str]:
        store = PgRegulationStore(engine) if engine else self.reg
        found = run(store.fulltext(word, as_of=as_of, limit=20))
        return [h.passage.version for h in found]


@pytest.fixture(scope="module")
def engines(migrated_db: tuple[str, str]) -> Iterator[dict[str, Engine]]:
    owner, app = migrated_db
    out = {
        "owner": make_engine(owner),
        "app": make_engine(app),
        "public": make_engine(derive_public_url(owner)),
        "worker": make_engine(derive_worker_url(owner)),
        "library": make_engine(derive_library_url(owner)),
        "auth": make_engine(
            make_url(owner)
            .set(username="guidance_auth", password="guidance_auth")  # noqa: S106
            .render_as_string(hide_password=False)
        ),
    }
    yield out
    for engine in out.values():
        engine.dispose()


@pytest.fixture
def lib(engines: dict[str, Engine]) -> Lib:
    with engines["owner"].begin() as c:  # leftover jobs would be claimed by the next test
        c.execute(text("UPDATE library_job SET state = 'failed' WHERE state <> 'done'"))
    env = Lib(
        owner=engines["owner"],
        app=engines["app"],
        public=engines["public"],
        worker=engines["worker"],
        library=engines["library"],
        store=PgLibraryStore(engines["library"]),
        jobs=PgLibraryJobQueue(engines["worker"]),
        staff=PgStaffStore(engines["library"]),
        reg=PgRegulationStore(engines["public"]),
        preparer="",
        approver="",
    )
    env.preparer = env.person("preparer")
    env.approver = env.person("approver")
    return env


def word() -> str:
    return "q" + uuid.uuid4().hex[:10]


def refused(code: str, coro: Any) -> None:
    with pytest.raises(LibraryError) as err:
        run(coro)
    assert err.value.code == code


def blocked(engine: Engine, sql: str, params: dict[str, Any] | None = None) -> None:
    with pytest.raises(DBAPIError), engine.begin() as c:
        c.execute(text(sql), params or {})


# ---- review cannot be skipped -----------------------------------------------------------------


def test_only_reviewed_text_is_served(lib: Lib) -> None:
    w = word()
    doc = lib.document()
    vid = lib.version(doc, word=w, reference_no="FIA/1", issued_on=date(2024, 12, 1))
    assert lib.hits(w) == []
    digest = lib.submit(vid)
    lib.check(vid)
    assert lib.hits(w) == [] and lib.hits(w, engine=lib.app) == []
    run(lib.store.publish(lib.approver, vid, digest))

    hit = run(lib.reg.fulltext(w, as_of=None, limit=5))[0].passage
    assert (hit.source_id, hit.version, hit.clause_ref, hit.page) == (doc, vid, "1", 2)
    assert hit.source_type == "regulation" and hit.publisher == "Fictional Insurance Authority"
    assert hit.reference_no == "FIA/1" and hit.issued_on == date(2024, 12, 1)
    assert hit.effective_from == date(2025, 1, 1) and hit.effective_to is None
    assert hit.source_url == "https://example.test/fia/1"
    assert lib.hits(w, engine=lib.app) == [vid]
    vec = run(lib.reg.vector([1.0] + [0.0] * 1023, as_of=None, limit=50))
    assert vid in [h.passage.version for h in vec]
    assert run(lib.reg.get(hit.id, vid)) is not None
    v = lib.get(vid)
    assert v["state"] == "approved" and v["approved_by"] == lib.approver
    assert v["review_due"] is not None


def test_end_user_roles_cannot_read_staging(lib: Lib) -> None:
    lib.version(lib.document(), word=CANARY)
    for engine in (lib.app, lib.public, lib.worker):
        for table in ("library_passage", "library_version", "staff_user", "staff_session"):
            blocked(engine, f"SELECT * FROM {table}")  # noqa: S608
    assert lib.hits(CANARY) == []


def test_preparer_cannot_publish(lib: Lib) -> None:
    vid = lib.version(lib.document())
    digest = lib.submit(vid)
    lib.check(vid)
    refused("not_allowed", lib.store.publish(lib.preparer, vid, digest))
    lib.set_role(lib.preparer, "approver")  # an admin changes the role: still the same person
    refused("same_person", lib.store.publish(lib.preparer, vid, digest))
    refused("same_person", lib.store.mark_checked(lib.preparer, vid, [f"{vid}.1.0"]))


def test_no_editor_can_publish(lib: Lib) -> None:
    vid = lib.version(lib.document())
    second = lib.person("preparer")
    run(lib.store.edit_passage(second, vid, f"{vid}.1.0", {"heading": "Edited"}))
    digest = lib.submit(vid)
    lib.check(vid)
    lib.set_role(second, "approver")
    refused("same_person", lib.store.publish(second, vid, digest))


def test_table_refuses_one_person_even_for_the_owner(lib: Lib) -> None:
    vid = lib.version(lib.document())
    sql = "UPDATE library_version SET approved_by = prepared_by WHERE id = :v"
    blocked(lib.owner, sql, {"v": vid})


def test_admin_unknown_and_disabled_accounts_can_do_nothing(lib: Lib) -> None:
    vid = lib.version(lib.document())
    digest = lib.submit(vid)
    lib.check(vid)
    admin = lib.person("admin")
    for who in (admin, "nobody"):
        refused("not_allowed", lib.store.publish(who, vid, digest))
        refused("not_allowed", lib.store.withdraw(who, vid, "error"))
        refused("not_allowed", lib.store.create_document(who, {}))
    disable_staff_user(lib.owner, lib.approver)
    refused("not_allowed", lib.store.publish(lib.approver, vid, digest))
    refused("not_allowed", lib.store.list_documents(lib.approver))


def test_stale_hash_unchecked_and_wrong_state(lib: Lib) -> None:
    vid = lib.version(lib.document())
    refused("wrong_state", lib.store.publish(lib.approver, vid, "x"))
    v = lib.get(vid)
    refused("stale_content", lib.store.submit(lib.preparer, vid, "x", v["revision"] - 1))
    digest = lib.submit(vid)
    refused("unchecked_pages", lib.store.publish(lib.approver, vid, digest))
    lib.check(vid)
    refused("stale_content", lib.store.publish(lib.approver, vid, "other"))
    other = lib.person("approver")  # ticks must be the publishing approver's own
    refused("unchecked_pages", lib.store.publish(other, vid, digest))
    run(lib.store.publish(lib.approver, vid, digest))
    refused("wrong_state", lib.store.publish(lib.approver, vid, digest))


def test_missing_effective_date(lib: Lib) -> None:
    vid = lib.version(lib.document(), start=None)
    digest = lib.submit(vid)
    lib.check(vid)
    refused("missing_effective_date", lib.store.publish(lib.approver, vid, digest))


def test_nothing_to_serve(lib: Lib) -> None:
    vid = lib.version(lib.document())
    run(lib.store.edit_passage(lib.preparer, vid, f"{vid}.1.0", {"included": False}))
    digest = lib.submit(vid)
    refused("no_passages", lib.store.publish(lib.approver, vid, digest))


@pytest.mark.parametrize("change", ["passage", "add", "meta", "dates"])
def test_any_change_voids_the_submission(lib: Lib, change: str) -> None:
    vid = lib.version(lib.document())
    digest = lib.submit(vid)
    lib.check(vid)
    if change == "passage":
        run(lib.store.edit_passage(lib.preparer, vid, f"{vid}.1.0", {"text": "Changed words."}))
    elif change == "add":
        run(lib.store.add_passages(lib.preparer, vid, [{"id": f"{vid}.2.0", "text": "More."}]))
    elif change == "meta":
        run(lib.store.update_version(lib.preparer, vid, {"reference_no": "FIA/9"}))
    else:
        lib.dates(vid, date(2025, 2, 1))
    v = lib.get(vid)
    assert v["state"] == "in_preparation" and v["content_hash"] is None
    assert all(p["checked_by"] is None for p in run(lib.store.list_passages(lib.preparer, vid)))
    refused("wrong_state", lib.store.publish(lib.approver, vid, digest))


def test_edit_keeps_the_original_reading(lib: Lib) -> None:
    vid = lib.version(lib.document())
    before = run(lib.store.get_passage(lib.preparer, vid, f"{vid}.1.0"))
    run(lib.store.edit_passage(lib.preparer, vid, f"{vid}.1.0", {"text": "Corrected."}))
    run(lib.store.edit_passage(lib.preparer, vid, f"{vid}.1.0", {"text": "Corrected again."}))
    after = run(lib.store.get_passage(lib.preparer, vid, f"{vid}.1.0"))
    assert after["reading_text"] == before["text"] and after["text"] == "Corrected again."
    assert after["edited_by"] == lib.preparer and after["embedding_missing"] is True


def test_published_version_is_immutable(lib: Lib) -> None:
    vid = lib.version(lib.document())
    lib.publish(vid)
    p, s = lib.preparer, lib.store
    refused("wrong_state", s.edit_passage(p, vid, f"{vid}.1.0", {"text": "Changed."}))
    refused("wrong_state", s.add_passages(p, vid, [{"id": f"{vid}.9.0", "text": "New."}]))
    refused("wrong_state", s.update_version(p, vid, {"reference_no": "X"}))
    refused("wrong_state", s.set_file(p, vid, "b" * 64, "lib/other"))
    refused("wrong_state", s.submit(p, vid, "x", lib.get(vid)["revision"]))
    refused("wrong_state", s.return_version(lib.approver, vid, "typo"))
    with pytest.raises(LibraryError):
        lib.dates(vid, date(2020, 1, 1))


def test_return_then_resubmit(lib: Lib) -> None:
    vid = lib.version(lib.document())
    lib.submit(vid)
    lib.check(vid)
    refused("invalid", lib.store.return_version(lib.approver, vid, "Free text is not a code"))
    run(lib.store.return_version(lib.approver, vid, "misread"))
    assert lib.get(vid)["state"] == "returned"
    lib.publish(vid)
    assert lib.get(vid)["state"] == "approved"


# ---- intervals --------------------------------------------------------------------------------


def test_supersede_withdraw_restore(lib: Lib) -> None:
    w = word()
    doc = lib.document()
    old = lib.version(doc, date(2024, 1, 1), word=w)
    lib.publish(old)
    new = lib.version(doc, date(2025, 6, 1), word=w)
    lib.publish(new)
    assert lib.get(old)["state"] == "superseded"
    assert lib.get(old)["effective_to"] == date(2025, 6, 1)
    assert lib.hits(w, date(2023, 12, 31)) == []
    assert lib.hits(w, date(2024, 1, 1)) == [old]
    assert lib.hits(w, date(2025, 5, 31)) == [old]
    assert lib.hits(w, date(2025, 6, 1)) == [new]
    assert run(lib.reg.current_versions([doc])) == {doc: new}

    run(lib.store.withdraw(lib.approver, new, "wrong_text"))
    assert lib.hits(w, date(2025, 7, 1)) == [old]
    assert lib.get(old)["effective_to"] is None and lib.get(old)["state"] == "approved"
    assert run(lib.reg.withdrawn_versions([old, new])) == {new}
    assert run(PgRegulationStore(lib.app).withdrawn_versions([new])) == {new}
    for engine in (lib.app, lib.public):  # hidden by the database, not only by the query
        with engine.connect() as c:
            n = c.execute(
                text("SELECT count(*) FROM regulation_passage WHERE version_id = :v"), {"v": new}
            ).scalar_one()
        assert n == 0

    refused("not_allowed", lib.store.restore(lib.approver, new))
    second = lib.person("preparer")
    run(lib.store.restore(second, new))
    assert lib.hits(w, date(2025, 7, 1)) == [old]  # a request serves nothing
    refused("wrong_state", lib.store.edit_passage(second, new, f"{new}.1.0", {"text": "No."}))
    digest = lib.get(new)["content_hash"]
    refused("unchecked_pages", lib.store.publish(lib.approver, new, digest))
    lib.check(new)
    lib.set_role(second, "approver")
    refused("same_person", lib.store.publish(second, new, digest))
    run(lib.store.publish(lib.approver, new, digest))
    assert lib.hits(w, date(2025, 7, 1)) == [new]
    assert run(lib.reg.withdrawn_versions([new])) == set()
    assert lib.get(old)["effective_to"] == date(2025, 6, 1)


def test_returned_restore_stays_withdrawn(lib: Lib) -> None:
    vid = lib.version(lib.document())
    lib.publish(vid)
    run(lib.store.withdraw(lib.approver, vid, "wrong_text"))
    run(lib.store.restore(lib.preparer, vid))
    run(lib.store.return_version(lib.approver, vid, "still_wrong"))
    assert lib.get(vid)["state"] == "withdrawn"


def test_older_version_loaded_later(lib: Lib) -> None:
    w = word()
    doc = lib.document()
    new = lib.version(doc, date(2025, 1, 1), word=w)
    lib.publish(new)
    old = lib.version(doc, date(2024, 1, 1), word=w)
    lib.publish(old)
    older = lib.get(old)
    assert (older["effective_to"], older["state"]) == (date(2025, 1, 1), "superseded")
    assert lib.hits(w, date(2024, 6, 1)) == [old] and lib.hits(w, date(2025, 6, 1)) == [new]


def test_overlap(lib: Lib) -> None:
    doc = lib.document()
    lib.publish(lib.version(doc, date(2025, 1, 1)))
    for start, end in ((date(2025, 1, 1), None), (date(2024, 1, 1), date(2025, 2, 1))):
        vid = lib.version(doc, start, end=end)
        digest = lib.submit(vid)
        lib.check(vid)
        refused("overlap", lib.store.publish(lib.approver, vid, digest))


def test_concurrent_publishes(lib: Lib) -> None:
    w = word()
    doc = lib.document()
    ready = []
    for _ in range(2):
        vid = lib.version(doc, date(2025, 1, 1), word=w)
        digest = lib.submit(vid)
        lib.check(vid)
        ready.append((vid, digest))

    async def both() -> list[Any]:
        return await asyncio.gather(
            *(lib.store.publish(lib.approver, v, d) for v, d in ready), return_exceptions=True
        )

    results = run(both())
    assert [r.code for r in results if isinstance(r, LibraryError)] == ["overlap"]
    assert len(lib.hits(w)) == 1


def test_other_document_supersedes(lib: Lib) -> None:
    w, w2 = word(), word()
    old_doc = lib.document()
    old = lib.version(old_doc, date(2024, 1, 1), word=w)
    lib.publish(old)
    new = lib.version(lib.document(), date(2025, 3, 1), word=w2, supersedes_version_id=old)
    assert lib.get(old)["effective_to"] is None  # nothing closes before approval
    lib.publish(new)
    assert lib.hits(w, date(2025, 2, 28)) == [old] and lib.hits(w, date(2025, 3, 1)) == []
    run(lib.store.withdraw(lib.approver, new, "wrong_text"))
    assert lib.hits(w, date(2025, 3, 1)) == [old]


def test_excluded_and_amendment_pending_are_not_published(lib: Lib) -> None:
    w = word()
    rows = [
        {"id": f"{w}.{n}", "clause_ref": str(n), "text": f"{w} clause {n}", **extra}
        for n, extra in enumerate(
            [
                {},
                {"included": False},
                {"amendment_pending": True},
                {"effective_from": date(2025, 9, 1)},
            ]
        )
    ]
    vid = lib.version(lib.document(), rows=rows)
    lib.publish(vid)
    clauses = lambda d: sorted(  # noqa: E731
        h.passage.clause_ref for h in run(lib.reg.fulltext(w, as_of=d, limit=20))
    )
    assert clauses(date(2025, 8, 31)) == ["0"]
    assert clauses(date(2025, 9, 1)) == ["0", "3"]
    with lib.owner.connect() as c:
        ids = c.execute(
            text("SELECT passage_id FROM regulation_passage WHERE version_id = :v"), {"v": vid}
        ).scalars()
        assert sorted(ids) == [f"{w}.0", f"{w}.3"]


def test_clause_start_before_version_start_is_refused(lib: Lib) -> None:
    w = word()
    rows = [{"id": f"{w}.0", "text": w, "effective_from": date(2020, 1, 1)}]
    vid = lib.version(lib.document(), rows=rows)
    digest = lib.submit(vid)
    lib.check(vid)
    refused("overlap", lib.store.publish(lib.approver, vid, digest))


def test_current_basis_ignores_a_past_date_and_one_hit_per_clause(lib: Lib) -> None:
    w = word()
    doc = lib.document(temporal_basis="current", line_of_business="health")
    rows = [{"id": f"{w}.{n}", "clause_ref": "5", "text": f"{w} part {n}"} for n in range(2)]
    vid = lib.version(doc, date(2025, 1, 1), rows=rows)
    lib.publish(vid)
    assert lib.hits(w, date(2001, 1, 1)) == [vid]
    search = lambda **kw: run(lib.reg.fulltext(w, as_of=None, limit=9, **kw))  # noqa: E731
    assert len(search(line_of_business="health")) == 1
    assert search(line_of_business="motor") == []
    assert search(temporal_basis="event_date") == []


# ---- grants, RLS, audit -----------------------------------------------------------------------


def test_table_privileges(lib: Lib) -> None:
    readers = ("guidance_app", "guidance_public", "guidance_library")
    select = {(r, "regulation_passage") for r in readers}
    select |= {("guidance_library", t) for t in TABLES}
    allowed = {(r, t, "SELECT") for r, t in select}
    allowed |= {("guidance_library", "staff_session", "INSERT")}
    columns = {("guidance_library", "staff_user"), ("guidance_library", "staff_session")}
    with lib.owner.connect() as c:
        for role in ROLES:
            for table in TABLES:
                for verb in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES"):
                    got = c.execute(
                        text("SELECT has_table_privilege(:r, :t, :v)"),
                        {"r": role, "t": table, "v": verb},
                    ).scalar_one()
                    assert got == ((role, table, verb) in allowed), (role, table, verb)
                for verb in ("INSERT", "UPDATE"):
                    got = c.execute(
                        text("SELECT has_any_column_privilege(:r, :t, :v)"),
                        {"r": role, "t": table, "v": verb},
                    ).scalar_one()
                    want = (role, table, verb) in allowed or (
                        verb == "UPDATE" and (role, table) in columns
                    )
                    assert got == want, (role, table, verb)


def test_forced_rls_and_safe_functions(lib: Lib) -> None:
    with lib.owner.connect() as c:
        for table in TABLES:
            flags = c.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE oid = CAST(:t AS regclass)"
                ),
                {"t": table},
            ).one()
            assert flags == (True, True), table
        functions = c.execute(
            text(
                "SELECT p.proname, p.prosecdef, p.proconfig, "
                "ARRAY(SELECT r FROM unnest(CAST(:roles AS text[])) r "
                "      WHERE has_function_privilege(r, p.oid, 'EXECUTE')) AS who, "
                "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, "
                "        acldefault('f', p.proowner))) a WHERE a.grantee = 0) AS anyone "
                "FROM pg_proc p WHERE p.proname LIKE 'library\\_%'"
            ),
            {"roles": list(ROLES)},
        ).all()
    who = {f.proname: set(f.who) for f in functions}
    for f in functions:
        assert not f.anyone, f.proname
        assert any(s.startswith("search_path=") for s in f.proconfig or []), f.proname
    assert who["library_publish"] == {"guidance_library"}
    assert who["library_withdraw"] == {"guidance_library"}
    assert who["library_restore"] == {"guidance_library"}
    assert who["library_claim_job"] == {"guidance_worker"}
    assert who["library_recompute"] == set()
    assert who["library_withdrawn_versions"] == {
        "guidance_app",
        "guidance_public",
        "guidance_library",
    }


@pytest.mark.parametrize("role", ["app", "public", "worker", "auth", "library"])
def test_no_role_can_write_published_text(lib: Lib, engines: dict[str, Engine], role: str) -> None:
    w = word()
    vid = lib.version(lib.document(), word=w)
    lib.publish(vid)
    engine = engines[role]
    blocked(
        engine,
        "INSERT INTO regulation_passage (passage_id, document_id, version_id, title, publisher, "
        "kind, temporal_basis, effective_from, language, text, text_source, quality) VALUES "
        "('x','d','v','t','p','circular','current','2025-01-01','en','x','text_layer','good')",
    )
    blocked(engine, "UPDATE regulation_passage SET text = 'changed'")
    blocked(engine, "DELETE FROM regulation_passage")
    blocked(engine, "TRUNCATE regulation_passage")
    blocked(engine, "ALTER TABLE regulation_passage DISABLE ROW LEVEL SECURITY")
    assert lib.hits(w) == [vid]


def test_library_role_cannot_bypass_review_by_hand(lib: Lib) -> None:
    vid = lib.version(lib.document())
    for sql in (
        "UPDATE library_version SET state = 'approved'",
        "UPDATE library_version SET prepared_by = 'x'",
        "UPDATE library_passage SET checked_by = 'x'",
        "UPDATE library_passage SET text = 'x'",
        "DELETE FROM library_editor",
        "INSERT INTO library_editor (version_id, staff_id) VALUES ('a', 'b')",
        "UPDATE staff_user SET role = 'approver'",
        "UPDATE staff_user SET password_hash = 'x'",
        "INSERT INTO staff_user (id, username, display_name, role, password_hash, totp_secret) "
        "VALUES ('x','x','x','approver','x','x')",
        f"SELECT library_recompute('{vid}')",
        "CREATE TABLE library_shadow (id int)",
    ):
        blocked(lib.library, sql)
    blocked(lib.app, "SELECT library_publish('a', 'b', 'c')")
    blocked(lib.worker, "SELECT library_publish('a', 'b', 'c')")


def test_audit_is_recorded_and_cannot_change(lib: Lib) -> None:
    doc = lib.document()
    vid = lib.version(doc, word=CANARY + word())
    lib.publish(vid)
    run(lib.store.withdraw(lib.approver, vid, "wrong_text"))
    history = run(lib.store.history(lib.approver, doc))
    actions = [e["action"] for e in history["events"]]
    for action in ("document_created", "version_created", "submitted", "published", "withdrawn"):
        assert action in actions
    published = next(e for e in history["events"] if e["action"] == "published")
    assert published["staff_id"] == lib.approver and published["content_hash"]
    assert [v["id"] for v in history["versions"]] == [vid]
    assert CANARY not in str(run(lib.store.audit(lib.approver, limit=1000)))
    for engine in (lib.library, lib.owner):
        blocked(engine, "UPDATE library_audit SET action = 'published'")
        blocked(engine, "DELETE FROM library_audit")
        blocked(engine, "TRUNCATE library_audit")
    blocked(lib.library, "INSERT INTO library_audit (action) VALUES ('published')")


def test_errors_carry_no_document_text(lib: Lib) -> None:
    vid = lib.version(lib.document())
    for rows in (
        [{"id": f"{vid}.1.0", "text": CANARY}],  # duplicate id
        [{"id": f"{vid}.7.0", "text": CANARY, "quality": "splendid"}],
        [{"id": f"{vid}.8.0", "text": CANARY, "page": "not a number"}],
    ):
        with pytest.raises(LibraryError) as err:
            run(lib.store.add_passages(lib.preparer, vid, rows))
        assert err.value.code == "invalid"
        assert CANARY not in str(err.value) and err.value.__suppress_context__


# ---- jobs and staff accounts ------------------------------------------------------------------


def test_job_belongs_to_the_worker_that_claimed_it(lib: Lib) -> None:
    doc = lib.document()
    vid = run(lib.store.create_version(lib.preparer, doc, {}))
    run(lib.store.set_file(lib.preparer, vid, "c" * 64, "lib/c"))
    job = run(lib.jobs.claim("w1"))
    assert job is not None and job["blob_key"] == "lib/c"
    assert run(lib.jobs.claim("w2")) is None
    row = [{"id": f"{vid}.1.0", "text": "x"}]
    refused("wrong_state", lib.jobs.add_passages(job["id"], "w2", row))
    run(lib.jobs.add_passages(job["id"], "w1", row))
    run(lib.jobs.add_passages(job["id"], "w1", row))  # a retry replaces
    run(lib.jobs.fail(job["id"], "w1", "ocr_failed"))
    assert lib.get(vid)["state"] == "draft"
    refused("wrong_state", lib.jobs.add_passages(job["id"], "w1", row))


def test_staff_login_state(lib: Lib) -> None:
    with lib.owner.connect() as c:
        name = c.execute(
            text("SELECT username FROM staff_user WHERE id = :i"), {"i": lib.preparer}
        ).scalar_one()
    user = run(lib.staff.get_by_username(name))
    assert user["id"] == lib.preparer and user["password_hash"] == "scrypt$fake"
    until = datetime.now(UTC) + timedelta(minutes=30)
    assert run(lib.staff.record_failure(lib.preparer, lock_after=2, lock_until=until)) is None
    assert run(lib.staff.record_failure(lib.preparer, lock_after=2, lock_until=until)) == until
    run(lib.staff.record_success(lib.preparer))
    assert run(lib.staff.get_by_username(name))["failed_attempts"] == 0
    assert run(lib.staff.accept_totp_step(lib.preparer, 100)) is True
    assert run(lib.staff.accept_totp_step(lib.preparer, 100)) is False
    assert run(lib.staff.accept_totp_step(lib.preparer, 99)) is False

    now = datetime.now(UTC)
    token = uuid.uuid4().hex
    sid = run(
        lib.staff.create_session(
            lib.preparer,
            token,
            idle_expires_at=now + timedelta(minutes=30),
            absolute_expires_at=now + timedelta(hours=8),
        )
    )
    assert run(lib.staff.resolve_session(token, now))["staff_id"] == lib.preparer
    assert run(lib.staff.resolve_session(token, now + timedelta(hours=1))) is None
    run(lib.staff.touch_session(sid, now, now + timedelta(hours=2)))
    assert run(lib.staff.resolve_session(token, now + timedelta(hours=1))) is not None
    disable_staff_user(lib.owner, lib.preparer)
    assert run(lib.staff.resolve_session(token, now)) is None


# ---- migration --------------------------------------------------------------------------------


def test_downgrade_refused_while_published_then_round_trips(
    fresh_db: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _ = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "downgrade", "0007")
    run_migrations(owner, "upgrade", "head")
    engine = make_engine(owner)
    try:
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO regulation_passage (passage_id, document_id, version_id, title, "
                    "publisher, kind, temporal_basis, effective_from, language, text, "
                    "text_source, quality) VALUES ('x','d','v','t','p','circular','current',"
                    "'2025-01-01','en','x','text_layer','good')"
                )
            )
        monkeypatch.delenv("GUIDANCE_FORCE_LIBRARY_DOWNGRADE", raising=False)
        with pytest.raises(RuntimeError, match="published"):
            run_migrations(owner, "downgrade", "0007")
        monkeypatch.setenv("GUIDANCE_FORCE_LIBRARY_DOWNGRADE", "1")
        run_migrations(owner, "downgrade", "0007")
        run_migrations(owner, "upgrade", "head")
    finally:
        engine.dispose()


# ---- claim checklist ---------------------------------------------------------------------------


def test_claim_item_may_cite_a_regulation(lib: Lib) -> None:
    user = f"u_{uuid.uuid4().hex[:10]}"
    doc = run(
        PgDocumentStore(lib.app).create(
            user,
            {
                "kind": "policy",
                "content_type": "application/pdf",
                "size_bytes": 1,
                "sha256": "ab" * 32,
                "blob_key": "k",
                "status": "ready",
            },
        )
    )
    claims = PgClaimStore(lib.app)
    case = {
        "claim_type": "reimbursement",
        "policy_document_id": doc["id"],
        "generator_version": "g1",
        "catalogue_version": "c1",
        "generated_at": datetime.now(UTC),
    }
    item = {
        "item_code": "grievance_route",
        "category": "escalation",
        "found": True,
        "label_code": "escalation.grievance_route",
        "basis": "regulation_says",
        "quote": "An insurer is to acknowledge a grievance.",
        "knowledge_passage_id": "d.v.1.0",
        "regulation_version_id": "v1",
    }
    stored = run(claims.create_case(user, case, [item]))
    assert stored["items"][0]["regulation_version_id"] == "v1"
    for bad in (
        {"quote": None},
        {"regulation_version_id": None},
        {"knowledge_passage_id": None},
        {"document_id": doc["id"]},
        {"due_date": date(2027, 1, 1)},
        {"basis": "general_information", "knowledge_version": "v1"},
    ):
        with pytest.raises(DBAPIError):
            run(claims.create_case(user, case, [item | bad]))
