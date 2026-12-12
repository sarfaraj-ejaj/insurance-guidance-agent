from collections.abc import Iterator
from typing import Any, cast

import pytest
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine, session_scope
from sqlalchemy import CursorResult, Engine, text

pytestmark = pytest.mark.db


@pytest.fixture
def app_engine(migrated_db: tuple[str, str]) -> Iterator[Engine]:
    owner, app = migrated_db
    engine = make_engine(app)
    # clean slate through the owner (owner is subject to FORCE RLS too, so use a user scope)
    yield engine
    engine.dispose()


def _insert(engine: Engine, user: str, note: str) -> None:
    with session_scope(user, engine=engine) as s:
        s.execute(
            text("INSERT INTO rls_probe (owner_user_id, note) VALUES (:u, :n)"),
            {"u": user, "n": note},
        )


def _notes(engine: Engine, user: str | None) -> list[str]:
    with session_scope(user, engine=engine) as s:
        rows = s.execute(text("SELECT note FROM rls_probe ORDER BY note")).all()
    return [r[0] for r in rows]


def test_user_cannot_select_other_users_rows(app_engine: Engine) -> None:
    _insert(app_engine, "sel_a", "a-sel")
    _insert(app_engine, "sel_b", "b-sel")
    # SELECT * with no WHERE
    with session_scope("sel_a", engine=app_engine) as s:
        rows = s.execute(text("SELECT * FROM rls_probe")).mappings().all()
    assert {r["owner_user_id"] for r in rows} == {"sel_a"}
    assert "b-sel" not in _notes(app_engine, "sel_a")


def test_user_cannot_update_other_users_rows(app_engine: Engine) -> None:
    _insert(app_engine, "upd_b", "b-upd")
    with session_scope("upd_a", engine=app_engine) as s:
        res = s.execute(text("UPDATE rls_probe SET note = 'hacked'"))
        assert cast("CursorResult[Any]", res).rowcount == 0
    assert _notes(app_engine, "upd_b") == ["b-upd"]


def test_user_cannot_delete_other_users_rows(app_engine: Engine) -> None:
    _insert(app_engine, "del_b", "b-del")
    with session_scope("del_a", engine=app_engine) as s:
        res = s.execute(text("DELETE FROM rls_probe"))
        assert cast("CursorResult[Any]", res).rowcount == 0
    assert _notes(app_engine, "del_b") == ["b-del"]


def test_user_cannot_insert_row_owned_by_other_user(app_engine: Engine) -> None:
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError), session_scope("ins_a", engine=app_engine) as s:
        s.execute(
            text("INSERT INTO rls_probe (owner_user_id, note) VALUES ('ins_b', 'x')"),
        )


def test_user_cannot_reassign_row_to_other_user(app_engine: Engine) -> None:
    from sqlalchemy.exc import DBAPIError

    _insert(app_engine, "mv_a", "mine")
    with pytest.raises(DBAPIError), session_scope("mv_a", engine=app_engine) as s:
        s.execute(text("UPDATE rls_probe SET owner_user_id = 'mv_b'"))


def test_no_user_sees_zero_rows_and_cannot_write(app_engine: Engine) -> None:
    from sqlalchemy.exc import DBAPIError

    _insert(app_engine, "nu_a", "a-nu")
    assert _notes(app_engine, None) == []
    with pytest.raises(DBAPIError), session_scope(None, engine=app_engine) as s:
        s.execute(text("INSERT INTO rls_probe (owner_user_id, note) VALUES ('', 'x')"))


def test_empty_string_user_sees_nothing_even_after_set_local(app_engine: Engine) -> None:
    # After SET LOCAL ends, the GUC may read as '' on a reused connection; must not match ''.
    _insert(app_engine, "es_a", "a-es")
    with app_engine.connect() as conn:
        conn.execute(text("SELECT set_config('app.current_user_id', 'es_a', true)"))
        conn.commit()
        assert conn.execute(text("SELECT count(*) FROM rls_probe")).scalar_one() == 0
        conn.rollback()
    assert _notes(app_engine, "") == []


def test_context_does_not_leak_between_transactions(app_engine: Engine) -> None:
    _insert(app_engine, "lk_a", "a-lk")
    assert _notes(app_engine, "lk_a") == ["a-lk"]
    assert _notes(app_engine, None) == []


def test_hostile_user_id_is_just_a_value(app_engine: Engine) -> None:
    hostile = "x'; DROP TABLE rls_probe; --"
    assert _notes(app_engine, hostile) == []
    _insert(app_engine, hostile, "weird")
    assert _notes(app_engine, hostile) == ["weird"]


def test_app_role_cannot_bypass_rls(migrated_db: tuple[str, str], app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        role = conn.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
        assert role == (False, False, False, False)
        assert conn.execute(text("SELECT current_user")).scalar_one() == "guidance_app"
        owner = conn.execute(
            text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = 'rls_probe'")
        ).scalar_one()
        assert owner != "guidance_app"
        flags = conn.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'rls_probe'"
            )
        ).one()
        assert flags == (True, True)
        # cannot switch RLS off
        from sqlalchemy.exc import ProgrammingError

        with pytest.raises(ProgrammingError):
            conn.execute(text("ALTER TABLE rls_probe DISABLE ROW LEVEL SECURITY"))


def test_migration_is_repeatable(fresh_db: tuple[str, str]) -> None:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "upgrade", "head")  # no-op
    run_migrations(owner, "downgrade", "base")
    run_migrations(owner, "upgrade", "head")
    engine = make_engine(app)
    try:
        _insert(engine, "rep_a", "ok")
        assert _notes(engine, "rep_a") == ["ok"]
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()
