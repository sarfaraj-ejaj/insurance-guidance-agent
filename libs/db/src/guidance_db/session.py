from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, TextClause, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from guidance_db.urls import get_app_database_url

_SET_USER = text("SELECT set_config('app.current_user_id', :uid, true)")


def set_user_statement(user_id: str) -> tuple[TextClause, dict[str, Any]]:
    """Parameterised equivalent of ``SET LOCAL app.current_user_id = <id>``.

    ``SET LOCAL`` cannot take bind parameters; ``set_config(..., true)`` is the same
    transaction-local setting and keeps the id out of the SQL text.
    """
    return _SET_USER, {"uid": user_id}


def make_engine(url: str | None = None) -> Engine:
    # hide_parameters: bound values (document text, field values) never appear in errors or logs.
    return create_engine(url or get_app_database_url(), pool_pre_ping=True, hide_parameters=True)


@lru_cache
def get_engine() -> Engine:
    return make_engine()


@contextmanager
def session_scope(user_id: str | None, *, engine: Engine | None = None) -> Iterator[Session]:
    """One transaction scoped to ``user_id``. With ``None`` no user is set: RLS shows no rows."""
    factory = sessionmaker(bind=engine or get_engine(), expire_on_commit=False)
    with factory() as session:
        try:
            if user_id is not None:
                stmt, params = set_user_statement(user_id)
                session.execute(stmt, params)
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
