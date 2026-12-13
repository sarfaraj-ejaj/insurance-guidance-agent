import pytest
from guidance_db import urls
from guidance_db.knowledge_store import (
    KnowledgeFilters,
    _normalise,
    build_fulltext_sql,
    build_vector_sql,
    vector_literal,
)


def test_derive_public_url_swaps_credentials_only() -> None:
    out = urls.derive_public_url("postgresql+psycopg://guidance:guidance@h:5433/g")
    assert out == "postgresql+psycopg://guidance_public:guidance_public@h:5433/g"


def test_public_url_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_PUBLIC_DATABASE_URL", "postgresql+psycopg://a:b@h:1/d")
    assert urls.get_public_database_url() == "postgresql+psycopg://a:b@h:1/d"


def test_sql_without_filters_has_no_filter_clauses() -> None:
    for sql, params in (build_fulltext_sql(None), build_vector_sql(None)):
        assert "line_of_business =" not in sql
        assert "DISTINCT ON (parent_id)" in sql
        assert params == {}


def test_fulltext_sql_uses_websearch_and_ts_rank_cd() -> None:
    sql, _ = build_fulltext_sql(None)
    assert "websearch_to_tsquery('english', :query)" in sql
    assert "ts_rank_cd" in sql


def test_vector_sql_uses_cosine_distance() -> None:
    sql, _ = build_vector_sql(None)
    assert "<=>" in sql


def test_filters_are_bound_not_inlined() -> None:
    f = KnowledgeFilters(
        line_of_business="health'; DROP", language="en", source_types=["regulation"]
    )
    sql, params = build_fulltext_sql(f)
    assert "DROP" not in sql
    assert params == {"lob": "health'; DROP", "language": "en", "source_types": ["regulation"]}


def test_vector_literal() -> None:
    assert vector_literal([1, 0.5]) == "[1.0,0.5]"


def test_normalise_applies_defaults_and_requires_fields() -> None:
    row = {
        "id": "c1", "parent_id": "p1", "source_id": "s", "title": "t", "source_type": "regulation",
        "text": "x", "parent_text": "X", "content_hash": "h",
    }  # fmt: skip
    out = _normalise(row)
    assert out["language"] == "en" and out["status"] == "synthetic" and out["embedding"] is None
    with pytest.raises(ValueError):
        _normalise({**row, "title": None})
