import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from guidance_db.knowledge_store import KnowledgeFilters, PgPassageStore
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine
from guidance_db.urls import derive_public_url
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError

pytestmark = pytest.mark.db


def vec(i: int) -> list[float]:
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def row(cid: str, parent: str, source: str, body: str, parent_text: str, i: int, **kw: Any) -> dict:
    return {
        "id": cid, "parent_id": parent, "source_id": source, "title": f"T {source}",
        "section": "1", "version": "v1", "language": "en", "line_of_business": "health",
        "source_type": "regulation", "text": body, "parent_text": parent_text,
        "content_hash": f"h-{cid}", "embedding": vec(i), **kw,
    }  # fmt: skip


@pytest.fixture
def engines(migrated_db: tuple[str, str]) -> Iterator[tuple[Engine, Engine]]:
    owner, app = migrated_db
    app_e = make_engine(app)
    pub_e = make_engine(derive_public_url(owner))
    with app_e.begin() as c:
        c.execute(text("DELETE FROM knowledge_passage"))
    yield app_e, pub_e
    app_e.dispose()
    pub_e.dispose()


def seed(store: PgPassageStore) -> None:
    asyncio.run(
        store.upsert(
            [
                row("a1", "pa", "src1", "cashless hospitalisation approval", "PARENT A full", 0),
                row("a2", "pa", "src1", "cashless network hospital list", "PARENT A full", 1),
                row("b1", "pb", "src2", "motor accident claim survey", "PARENT B full", 2,
                    line_of_business="motor", source_type="public_info", language="hi"),
            ]
        )
    )  # fmt: skip


def test_round_trip_and_idempotent(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    store = PgPassageStore(app_e)
    seed(store)
    seed(store)
    with app_e.connect() as c:
        assert c.execute(text("SELECT count(*) FROM knowledge_passage")).scalar_one() == 3
    asyncio.run(store.upsert([row("a1", "pa", "src1", "changed cashless text", "PARENT A v2", 0)]))
    hits = asyncio.run(PgPassageStore(pub_e).fulltext("changed", None, 5))
    assert [h.passage.id for h in hits] == ["pa"]
    assert hits[0].passage.text == "PARENT A v2"


def test_fulltext_collapses_to_parent(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    seed(PgPassageStore(app_e))
    hits = asyncio.run(PgPassageStore(pub_e).fulltext("cashless", None, 10))
    assert [h.passage.id for h in hits] == ["pa"]
    assert hits[0].passage.text == "PARENT A full"
    assert hits[0].rank_score > 0 and hits[0].passage.source_id == "src1"


def test_fulltext_filters(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    seed(PgPassageStore(app_e))
    s = PgPassageStore(pub_e)
    assert [
        h.passage.id
        for h in asyncio.run(s.fulltext("claim", KnowledgeFilters(line_of_business="motor"), 5))
    ] == ["pb"]
    assert asyncio.run(s.fulltext("claim", KnowledgeFilters(line_of_business="health"), 5)) == []
    assert asyncio.run(s.fulltext("claim", KnowledgeFilters(language="en"), 5)) == []
    assert (
        len(asyncio.run(s.fulltext("claim", KnowledgeFilters(source_types=["public_info"]), 5)))
        == 1
    )
    assert asyncio.run(s.fulltext("claim", KnowledgeFilters(source_types=["regulation"]), 5)) == []


def test_vector_search_and_filters(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    seed(PgPassageStore(app_e))
    s = PgPassageStore(pub_e)
    hits = asyncio.run(s.vector(vec(2), None, 5))
    assert hits[0].passage.id == "pb" and hits[0].rank_score == pytest.approx(1.0)
    hits = asyncio.run(s.vector(vec(1), None, 5))
    assert hits[0].passage.id == "pa" and hits[0].passage.text == "PARENT A full"
    assert len([h for h in hits if h.passage.id == "pa"]) == 1  # collapsed
    only_health = asyncio.run(s.vector(vec(2), KnowledgeFilters(line_of_business="health"), 5))
    assert [h.passage.id for h in only_health] == ["pa"]
    assert len(asyncio.run(s.vector(vec(0), None, 1))) == 1


def test_delete_source(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    store = PgPassageStore(app_e)
    seed(store)
    assert asyncio.run(store.delete_source("src1")) == 2
    assert asyncio.run(PgPassageStore(pub_e).fulltext("cashless", None, 5)) == []
    assert len(asyncio.run(PgPassageStore(pub_e).fulltext("claim", None, 5))) == 1


def test_public_role_is_select_only(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    seed(PgPassageStore(app_e))
    with pub_e.connect() as c:
        assert c.execute(text("SELECT current_user")).scalar_one() == "guidance_public"
        assert c.execute(text("SELECT count(*) FROM knowledge_passage")).scalar_one() == 3
    statements = [
        "INSERT INTO knowledge_passage (id, parent_id, source_id, title, source_type, text,"
        " parent_text, content_hash) VALUES ('x','x','x','x','x','x','x','x')",
        "UPDATE knowledge_passage SET title = 'hacked'",
        "DELETE FROM knowledge_passage",
        "SELECT * FROM rls_probe",
        "INSERT INTO rls_probe (owner_user_id) VALUES ('u')",
        "CREATE TABLE evil (a int)",
    ]
    for stmt in statements:
        with pytest.raises(ProgrammingError), pub_e.begin() as c:
            c.execute(text(stmt))
    with pub_e.connect() as c:
        grants = c.execute(
            text(
                "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
                "WHERE grantee = 'guidance_public' AND table_schema = 'public'"
            )
        ).all()
    assert {(g[0], g[1]) for g in grants} == {
        ("knowledge_passage", "SELECT"),
        ("regulation_passage", "SELECT"),  # published, not withdrawn (0008)
    }


def test_public_role_flags(engines: tuple[Engine, Engine]) -> None:
    app_e, _ = engines
    with app_e.connect() as c:
        r = c.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles "
                "WHERE rolname = 'guidance_public'"
            )
        ).one()
    assert tuple(r) == (False, False, False, False)


def test_migration_0002_repeatable(fresh_db: tuple[str, str]) -> None:
    owner, _ = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "downgrade", "0001")
    run_migrations(owner, "upgrade", "head")
    eng = make_engine(owner)
    with eng.connect() as c:
        assert c.execute(text("SELECT to_regclass('knowledge_passage')")).scalar_one() is not None
    eng.dispose()


def test_content_hashes(engines: tuple[Engine, Engine]) -> None:
    app_e, pub_e = engines
    store = PgPassageStore(app_e)
    assert asyncio.run(store.content_hashes("src1")) == {}
    seed(store)
    assert asyncio.run(store.content_hashes("src1")) == {"a1": "h-a1", "a2": "h-a2"}
    assert asyncio.run(PgPassageStore(pub_e).content_hashes("src2")) == {"b1": "h-b1"}
    asyncio.run(store.delete_source("src1"))
    assert asyncio.run(store.content_hashes("src1")) == {}
