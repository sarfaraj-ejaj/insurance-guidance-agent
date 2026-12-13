"""Private documents, extracted fields and the ingest job queue (all under row level security).

Every method that takes ``user_id`` runs inside ``session_scope(user_id)``, so RLS applies.
Engines are synchronous; async methods use ``asyncio.to_thread`` like ``knowledge_store``.

Use the ``guidance_app`` engine for ``PgDocumentStore``, ``PgPrivatePassageStore`` and
``PgJobQueue.enqueue``; the ``guidance_worker`` engine (``worker_engine()``) for
``PgJobQueue.claim/complete/fail``. After ``claim`` the worker acts for the job owner by passing
``owner_user_id`` as ``user_id`` to the stores (its role has no access to private rows otherwise).
"""

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Engine, text

from guidance_db.knowledge_store import vector_literal
from guidance_db.session import make_engine, session_scope
from guidance_db.urls import get_worker_database_url

Rows = list[dict[str, Any]]  # defined before the classes: PgDocumentStore.list shadows the builtin

_DOC_COLUMNS = (
    "id",
    "owner_user_id",
    "kind",
    "content_type",
    "size_bytes",
    "page_count",
    "sha256",
    "blob_key",
    "status",
    "error_code",
    "created_at",
    "updated_at",
)
_DOC_SELECT = "SELECT " + ", ".join(_DOC_COLUMNS) + " FROM document"  # noqa: S608
_DOC_REQUIRED = ("kind", "content_type", "size_bytes", "sha256", "blob_key")


def worker_engine(url: str | None = None) -> Engine:
    """Engine for the ``guidance_worker`` role (claims jobs; private rows need a user)."""
    return make_engine(url or get_worker_database_url())


def _new_id() -> str:
    return uuid.uuid4().hex


class PgDocumentStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _create(self, user_id: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        for col in _DOC_REQUIRED:
            if doc.get(col) is None:
                raise ValueError(f"document is missing {col!r}")
        params = {
            "id": doc.get("id") or _new_id(),
            "uid": user_id,
            "kind": str(doc["kind"]),
            "content_type": doc["content_type"],
            "size_bytes": doc["size_bytes"],
            "page_count": doc.get("page_count"),
            "sha256": doc["sha256"],
            "blob_key": doc["blob_key"],
            "status": str(doc.get("status") or "queued"),
            "error_code": doc.get("error_code"),
        }
        with session_scope(user_id, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "INSERT INTO document (id, owner_user_id, kind, content_type, size_bytes, "  # noqa: S608 (fixed fragments and column names; values are bound)
                        "page_count, sha256, blob_key, status, error_code) VALUES (:id, :uid, "
                        ":kind, :content_type, :size_bytes, :page_count, :sha256, :blob_key, "
                        ":status, :error_code) RETURNING " + ", ".join(_DOC_COLUMNS)
                    ),
                    params,
                )
                .mappings()
                .one()
            )
        return dict(row)

    def _get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        with session_scope(user_id, engine=self._engine) as s:
            row = (
                s.execute(text(_DOC_SELECT + " WHERE id = :id"), {"id": doc_id}).mappings().first()
            )
        return None if row is None else dict(row)

    def _list(self, user_id: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = s.execute(text(_DOC_SELECT + " ORDER BY created_at DESC, id")).mappings().all()
        return [dict(r) for r in rows]

    def _set_status(self, user_id: str, doc_id: str, status: str, error_code: str | None) -> bool:
        with session_scope(user_id, engine=self._engine) as s:
            res = s.execute(
                text(
                    "UPDATE document SET status = :status, error_code = :err, updated_at = now() "
                    "WHERE id = :id RETURNING id"
                ),
                {"status": str(status), "err": error_code, "id": doc_id},
            )
            return res.first() is not None

    def _delete(self, user_id: str, doc_id: str) -> bool:
        with session_scope(user_id, engine=self._engine) as s:
            res = s.execute(
                text("DELETE FROM document WHERE id = :id RETURNING id"), {"id": doc_id}
            )
            return res.first() is not None

    def _save_fields(self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]) -> None:
        rows = [
            {
                "doc": doc_id,
                "uid": user_id,
                "name": f["name"],
                "value": f.get("value"),
                "page": f.get("page"),
                "quote": f.get("quote"),
            }
            for f in fields
        ]
        with session_scope(user_id, engine=self._engine) as s:
            if (
                s.execute(text("SELECT 1 FROM document WHERE id = :id"), {"id": doc_id}).first()
                is None
            ):
                raise LookupError("document not found")
            if rows:
                s.execute(
                    text(
                        "INSERT INTO document_field (document_id, owner_user_id, name, value, "
                        "page, quote) VALUES (:doc, :uid, :name, :value, :page, :quote) "
                        "ON CONFLICT (document_id, name) DO UPDATE SET value = EXCLUDED.value, "
                        "page = EXCLUDED.page, quote = EXCLUDED.quote"
                    ),
                    rows,
                )

    def _get_fields(self, user_id: str, doc_id: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = (
                s.execute(
                    text(
                        "SELECT name, value, page, quote FROM document_field "
                        "WHERE document_id = :id ORDER BY name"
                    ),
                    {"id": doc_id},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    async def create(self, user_id: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a document owned by ``user_id`` (any ``owner_user_id`` in ``doc`` is ignored)."""
        return await asyncio.to_thread(self._create, user_id, doc)

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._get, user_id, doc_id)

    async def list(self, user_id: str) -> Rows:
        return await asyncio.to_thread(self._list, user_id)

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        """Returns False when the document does not exist for this user."""
        return await asyncio.to_thread(self._set_status, user_id, doc_id, status, error_code)

    async def delete(self, user_id: str, doc_id: str) -> bool:
        """Delete the document; fields, passages and jobs cascade. False if not the user's."""
        return await asyncio.to_thread(self._delete, user_id, doc_id)

    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None:
        """Upsert fields (``name``, ``value``, ``page``, ``quote``); None stays NULL."""
        await asyncio.to_thread(self._save_fields, user_id, doc_id, fields)

    async def get_fields(self, user_id: str, doc_id: str) -> Rows:
        return await asyncio.to_thread(self._get_fields, user_id, doc_id)


class PgJobQueue:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _enqueue(self, user_id: str, doc_id: str) -> str:
        job_id = _new_id()
        with session_scope(user_id, engine=self._engine) as s:
            s.execute(
                text(
                    "INSERT INTO ingest_job (id, document_id, owner_user_id) "
                    "VALUES (:id, :doc, :uid)"
                ),
                {"id": job_id, "doc": doc_id, "uid": user_id},
            )
        return job_id

    def _claim(self, worker_id: str) -> dict[str, Any] | None:
        # No user: the worker role's extra ingest_job policy is what makes the row visible.
        with session_scope(None, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "UPDATE ingest_job SET state = 'running', attempts = attempts + 1, "
                        "locked_by = :w, locked_at = now() WHERE id = ("
                        "SELECT id FROM ingest_job WHERE state = 'queued' AND run_after <= now() "
                        "ORDER BY run_after, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) "
                        "RETURNING id, document_id, owner_user_id, attempts"
                    ),
                    {"w": worker_id},
                )
                .mappings()
                .first()
            )
        return None if row is None else dict(row)

    def _complete(self, job_id: str) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "UPDATE ingest_job SET state = 'done', error_code = NULL, locked_by = NULL, "
                    "locked_at = NULL WHERE id = :id"
                ),
                {"id": job_id},
            )

    def _fail(self, job_id: str, error_code: str, retry_at: Any) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "UPDATE ingest_job SET state = CASE WHEN CAST(:retry AS timestamptz) IS NULL "
                    "THEN 'failed' ELSE 'queued' END, error_code = :err, "
                    "run_after = COALESCE(CAST(:retry AS timestamptz), run_after), "
                    "locked_by = NULL, locked_at = NULL WHERE id = :id"
                ),
                {"id": job_id, "err": error_code, "retry": retry_at},
            )

    async def enqueue(self, user_id: str, doc_id: str) -> str:
        """Queue a job for the user's own document (app role). Returns the job id."""
        return await asyncio.to_thread(self._enqueue, user_id, doc_id)

    async def claim(self, worker_id: str) -> dict[str, Any] | None:
        """Claim the next due job (worker role): ``id, document_id, owner_user_id, attempts``."""
        return await asyncio.to_thread(self._claim, worker_id)

    async def complete(self, job_id: str) -> None:
        await asyncio.to_thread(self._complete, job_id)

    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None:
        """Fail the job; with ``retry_at`` (datetime) it is requeued to run then, else final."""
        await asyncio.to_thread(self._fail, job_id, error_code, retry_at)


_PASSAGE_SELECT = "SELECT id, document_id, page, heading, text, "


class PgPrivatePassageStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _replace(self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]) -> None:
        data = []
        for i, r in enumerate(rows):
            emb = r.get("embedding")
            data.append(
                {
                    "id": r.get("id") or f"{doc_id}:{i}:{_new_id()[:8]}",
                    "doc": doc_id,
                    "uid": user_id,
                    "page": r.get("page"),
                    "heading": r.get("heading"),
                    "text": r["text"],
                    "emb": None if emb is None else vector_literal(emb),
                }
            )
        with session_scope(user_id, engine=self._engine) as s:
            if (
                s.execute(text("SELECT 1 FROM document WHERE id = :id"), {"id": doc_id}).first()
                is None
            ):
                raise LookupError("document not found")
            s.execute(text("DELETE FROM private_passage WHERE document_id = :id"), {"id": doc_id})
            if data:
                s.execute(
                    text(
                        "INSERT INTO private_passage (id, document_id, owner_user_id, page, "
                        "heading, text, embedding) VALUES (:id, :doc, :uid, :page, :heading, "
                        ":text, CAST(:emb AS vector))"
                    ),
                    data,
                )

    def _fulltext(self, user_id: str, query: str, limit: int) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = (
                s.execute(
                    text(
                        _PASSAGE_SELECT + "ts_rank_cd(tsv, q)::float8 AS score "
                        "FROM private_passage, websearch_to_tsquery('english', :query) AS q "
                        "WHERE tsv @@ q ORDER BY score DESC, id LIMIT :limit"
                    ),
                    {"query": query, "limit": limit},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def _vector(self, user_id: str, embedding: Sequence[float], limit: int) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            # RLS filters after the HNSW scan; iterative scan keeps scanning until enough of
            # THIS user's rows are found (pgvector >= 0.8; ignored as a custom setting before).
            s.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))
            rows = (
                s.execute(
                    text(
                        _PASSAGE_SELECT
                        + "(1 - (embedding <=> CAST(:emb AS vector)))::float8 AS score "
                        "FROM private_passage WHERE embedding IS NOT NULL "
                        "ORDER BY embedding <=> CAST(:emb AS vector), id LIMIT :limit"
                    ),
                    {"emb": vector_literal(embedding), "limit": limit},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    async def replace_document(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Replace ALL passages of a document in one transaction.

        Input rows: ``text`` (required), ``page``, ``heading``, ``embedding`` (1024 floats), ``id``.
        Raises ``LookupError`` when the document is not the user's; nothing changes then.
        """
        await asyncio.to_thread(self._replace, user_id, doc_id, rows)

    async def fulltext(self, user_id: str, query: str, limit: int) -> Rows:
        return await asyncio.to_thread(self._fulltext, user_id, query, limit)

    async def vector(self, user_id: str, embedding: Sequence[float], limit: int) -> Rows:
        return await asyncio.to_thread(self._vector, user_id, embedding, limit)
