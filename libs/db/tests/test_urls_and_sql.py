import pytest
from guidance_db import urls
from guidance_db.session import set_user_statement


def test_derive_app_url_swaps_credentials_only() -> None:
    owner = "postgresql+psycopg://guidance:guidance@guidance-postgres:5432/guidance"
    out = urls.derive_app_url(owner)
    assert out == "postgresql+psycopg://guidance_app:guidance_app@guidance-postgres:5432/guidance"


def test_derive_app_url_keeps_port_and_database() -> None:
    out = urls.derive_app_url("postgresql+psycopg://x:y@localhost:5433/other")
    assert "@localhost:5433/other" in out
    assert out.startswith("postgresql+psycopg://guidance_app:")


def test_app_url_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_APP_DATABASE_URL", "postgresql+psycopg://a:b@h:1/d")
    assert urls.get_app_database_url() == "postgresql+psycopg://a:b@h:1/d"


def test_app_url_derived_when_env_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from guidance_core.settings import get_settings

    monkeypatch.delenv("GUIDANCE_APP_DATABASE_URL", raising=False)
    monkeypatch.setenv("GUIDANCE_DATABASE_URL", "postgresql+psycopg://guidance:guidance@db:5432/g")
    get_settings.cache_clear()
    try:
        assert (
            urls.get_app_database_url()
            == "postgresql+psycopg://guidance_app:guidance_app@db:5432/g"
        )
    finally:
        get_settings.cache_clear()


def test_set_user_statement_is_parameterised() -> None:
    hostile = "x'); DROP TABLE rls_probe; --"
    stmt, params = set_user_statement(hostile)
    assert hostile not in str(stmt)
    assert params == {"uid": hostile}
    assert "set_config" in str(stmt)
    assert "true" in str(stmt)  # transaction-local, like SET LOCAL


def test_derive_worker_url_swaps_credentials_only() -> None:
    owner = "postgresql+psycopg://guidance:guidance@guidance-postgres:5432/guidance"
    assert (
        urls.derive_worker_url(owner)
        == "postgresql+psycopg://guidance_worker:guidance_worker@guidance-postgres:5432/guidance"
    )


def test_worker_url_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_WORKER_DATABASE_URL", "postgresql+psycopg://w:x@h:1/d")
    assert urls.get_worker_database_url() == "postgresql+psycopg://w:x@h:1/d"


def test_worker_url_derived_when_env_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from guidance_core.settings import get_settings

    monkeypatch.delenv("GUIDANCE_WORKER_DATABASE_URL", raising=False)
    monkeypatch.setenv("GUIDANCE_DATABASE_URL", "postgresql+psycopg://guidance:guidance@db:5432/g")
    get_settings.cache_clear()
    try:
        assert (
            urls.get_worker_database_url()
            == "postgresql+psycopg://guidance_worker:guidance_worker@db:5432/g"
        )
    finally:
        get_settings.cache_clear()


def test_derive_auth_url_swaps_credentials_only() -> None:
    owner = "postgresql+psycopg://guidance:guidance@guidance-postgres:5432/guidance"
    assert (
        urls.derive_auth_url(owner)
        == "postgresql+psycopg://guidance_auth:guidance_auth@guidance-postgres:5432/guidance"
    )


def test_auth_url_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_AUTH_DATABASE_URL", "postgresql+psycopg://x:y@h:1/d")
    assert urls.get_auth_database_url() == "postgresql+psycopg://x:y@h:1/d"


def test_auth_url_derived_when_env_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from guidance_core.settings import get_settings

    monkeypatch.delenv("GUIDANCE_AUTH_DATABASE_URL", raising=False)
    monkeypatch.setenv("GUIDANCE_DATABASE_URL", "postgresql+psycopg://guidance:guidance@db:5432/g")
    get_settings.cache_clear()
    try:
        assert (
            urls.get_auth_database_url()
            == "postgresql+psycopg://guidance_auth:guidance_auth@db:5432/g"
        )
    finally:
        get_settings.cache_clear()
