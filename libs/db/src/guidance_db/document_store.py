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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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
STALE_JOB_MINUTES = 20  # must stay above the worker's per-document time limit
_DOC_REQUIRED = ("kind", "content_type", "size_bytes", "sha256", "blob_key")


_FIELD_NAMES = frozenset(
    ("sum_insured", "policy_start_date", "policy_end_date", "insured_name", "policy_number",
     "product_name")
)  # fmt: skip
_ACTIONS = ("confirmed", "corrected", "rejected")
_PAGE_KEYS = frozenset(("page", "text_source", "quality", "confidence", "reasons", "engine"))
_FIELD_KEYS = frozenset(("name", "value", "page", "quote", "text_source", "confidence", "bbox"))
_PASSAGE_KEYS = frozenset(
    ("id", "page", "heading", "text", "embedding", "text_source", "quality")
)  # fmt: skip
# Reading and latest confirmation per field name. FULL JOIN: a user's answer is never hidden,
# even if a later reading has no row for that name.
_STATE_SELECT = (
    "SELECT name, f.value AS read_value, COALESCE(f.text_source, 'text_layer') AS read_by, "
    "f.confidence, f.page, f.quote, f.bbox, c.action, c.value AS user_value, "
    "COALESCE(c.version, 0) AS version, c.read_value AS confirmed_read_value, "
    "c.created_at AS confirmed_at "
    "FROM (SELECT * FROM document_field WHERE document_id = :id) f "
    "FULL JOIN (SELECT DISTINCT ON (name) * FROM document_field_confirmation "
    "WHERE document_id = :id ORDER BY name, version DESC) c USING (name) "
)


class VersionConflict(Exception):  # noqa: N818 (a condition, not an error class by name)
    """``expected_version`` is not the field's current version; nothing was stored."""


class JobAlreadyOpen(Exception):  # noqa: N818 (a condition, not an error class by name)
    """The document already has a queued or running job; nothing was stored."""


def _only_keys(row: Mapping[str, Any], allowed: frozenset[str]) -> None:
    """A misspelt ``text_source`` must not silently store a scan as a text layer."""
    unknown = set(row) - allowed
    if unknown:
        raise ValueError(f"unknown keys: {sorted(unknown)}")


def _require_document(s: Session, doc_id: str) -> None:
    if s.execute(text("SELECT 1 FROM document WHERE id = :id"), {"id": doc_id}).first() is None:
        raise LookupError("document not found")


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
        for f in fields:
            _only_keys(f, _FIELD_KEYS)
        rows = [
            {
                "doc": doc_id,
                "uid": user_id,
                "name": f["name"],
                "value": f.get("value"),
                "page": f.get("page"),
                "quote": f.get("quote"),
                "source": str(f.get("text_source") or "text_layer"),
                "confidence": f.get("confidence"),
                "bbox": None if f.get("bbox") is None else list(f["bbox"]),
            }
            for f in fields
        ]
        with session_scope(user_id, engine=self._engine) as s:
            _require_document(s, doc_id)
            if rows:
                s.execute(
                    text(
                        "INSERT INTO document_field (document_id, owner_user_id, name, value, "
                        "page, quote, text_source, confidence, bbox) VALUES (:doc, :uid, :name, "
                        ":value, :page, :quote, :source, :confidence, CAST(:bbox AS real[])) "
                        "ON CONFLICT (document_id, name) DO UPDATE SET value = EXCLUDED.value, "
                        "page = EXCLUDED.page, quote = EXCLUDED.quote, "
                        "text_source = EXCLUDED.text_source, "
                        "confidence = EXCLUDED.confidence, bbox = EXCLUDED.bbox"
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

    def _replace_pages(self, user_id: str, doc_id: str, pages: Sequence[Mapping[str, Any]]) -> None:
        for p in pages:
            _only_keys(p, _PAGE_KEYS)
        rows = [
            {
                "doc": doc_id,
                "uid": user_id,
                "page": p["page"],
                "source": str(p["text_source"]),
                "quality": str(p["quality"]),
                "confidence": p.get("confidence"),
                "reasons": [str(r) for r in p.get("reasons") or ()],
                "engine": p.get("engine"),
            }
            for p in pages
        ]
        with session_scope(user_id, engine=self._engine) as s:
            _require_document(s, doc_id)
            s.execute(text("DELETE FROM document_page WHERE document_id = :id"), {"id": doc_id})
            if rows:
                s.execute(
                    text(
                        "INSERT INTO document_page (document_id, owner_user_id, page, "
                        "text_source, quality, confidence, reasons, engine) VALUES (:doc, :uid, "
                        ":page, :source, :quality, :confidence, CAST(:reasons AS text[]), :engine)"
                    ),
                    rows,
                )

    def _get_pages(self, user_id: str, doc_id: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = (
                s.execute(
                    text(
                        "SELECT page, text_source, quality, confidence, reasons, engine "
                        "FROM document_page WHERE document_id = :id ORDER BY page"
                    ),
                    {"id": doc_id},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def _page_text(self, user_id: str, doc_id: str, page: int) -> str | None:
        with session_scope(user_id, engine=self._engine) as s:
            rows = s.execute(
                text(
                    "SELECT text FROM private_passage WHERE document_id = :id AND page = :page "
                    "ORDER BY id"
                ),
                {"id": doc_id, "page": page},
            ).all()
        return "\n\n".join(r[0] for r in rows) if rows else None

    def _get_field_states(self, user_id: str, doc_id: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = s.execute(text(_STATE_SELECT + "ORDER BY name"), {"id": doc_id}).mappings().all()
        return [dict(r) for r in rows]

    def _add_confirmation(
        self,
        user_id: str,
        doc_id: str,
        name: str,
        action: str,
        value: str | None,
        expected_version: int,
    ) -> dict[str, Any]:
        # Checked here so that a refused value never reaches a database error message.
        if name not in _FIELD_NAMES:
            raise ValueError("unknown field name")
        if action not in _ACTIONS:
            raise ValueError("unknown action")
        if (action == "rejected") != (value is None):
            raise ValueError("a value is required unless the action is 'rejected'")
        key = {"doc": doc_id, "name": name}
        try:
            with session_scope(user_id, engine=self._engine) as s:
                _require_document(s, doc_id)
                current = s.execute(
                    text(
                        "SELECT COALESCE(max(version), 0) FROM document_field_confirmation "
                        "WHERE document_id = :doc AND name = :name"
                    ),
                    key,
                ).scalar_one()
                if current != expected_version:
                    raise VersionConflict
                s.execute(
                    text(
                        "INSERT INTO document_field_confirmation (id, document_id, "
                        "owner_user_id, name, version, action, value, read_value) VALUES (:id, "
                        ":doc, :uid, :name, :version, :action, :value, (SELECT value FROM "
                        "document_field WHERE document_id = :doc AND name = :name))"
                    ),
                    {
                        **key,
                        "id": _new_id(),
                        "uid": user_id,
                        "version": current + 1,
                        "action": str(action),
                        "value": value,
                    },
                )
                state = (
                    s.execute(
                        text(_STATE_SELECT + "WHERE name = :name"), {"id": doc_id, "name": name}
                    )
                    .mappings()
                    .one()
                )
                return dict(state)
        except IntegrityError as exc:
            # A concurrent writer took this version first. ``from None``: keep the row out of logs.
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise VersionConflict from None
            raise

    def _get_history(self, user_id: str, doc_id: str, name: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = (
                s.execute(
                    text(
                        "SELECT version, action, value, read_value, created_at "
                        "FROM document_field_confirmation "
                        "WHERE document_id = :doc AND name = :name ORDER BY version DESC"
                    ),
                    {"doc": doc_id, "name": name},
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
        """Delete the document; everything that belongs to it cascades. False if not the user's."""
        return await asyncio.to_thread(self._delete, user_id, doc_id)

    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None:
        """Upsert readings: ``name``, ``value``, ``page``, ``quote``, ``text_source`` (default
        ``text_layer``), ``confidence``, ``bbox`` (4 numbers). None stays NULL. Unknown keys raise
        ``ValueError``. Confirmations are never touched."""
        await asyncio.to_thread(self._save_fields, user_id, doc_id, fields)

    async def get_fields(self, user_id: str, doc_id: str) -> Rows:
        """Machine readings only; use ``get_field_states`` to decide what is usable."""
        return await asyncio.to_thread(self._get_fields, user_id, doc_id)

    async def replace_pages(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Replace all page rows of the document (worker role).

        Rows: ``page``, ``text_source``, ``quality`` (required), ``confidence``, ``reasons``,
        ``engine``. Raises ``LookupError`` when the document is not the user's.
        """
        await asyncio.to_thread(self._replace_pages, user_id, doc_id, rows)

    async def get_pages(self, user_id: str, doc_id: str) -> Rows:
        return await asyncio.to_thread(self._get_pages, user_id, doc_id)

    async def page_text(self, user_id: str, doc_id: str, page: int) -> str | None:
        """Passages of one page of the user's own document, joined by a blank line in passage
        (id) order. None when the document is not the user's, does not exist, or has no text on
        that page: the three cases are indistinguishable by design."""
        return await asyncio.to_thread(self._page_text, user_id, doc_id, page)

    async def get_field_states(self, user_id: str, doc_id: str) -> Rows:
        """Per field: ``name, read_value, read_by, confidence, page, quote, bbox`` (the reading)
        and ``action, user_value, version, confirmed_read_value, confirmed_at`` (the latest
        confirmation; version 0 and None when there is none). Empty if not the user's."""
        return await asyncio.to_thread(self._get_field_states, user_id, doc_id)

    async def add_confirmation(
        self,
        user_id: str,
        doc_id: str,
        name: str,
        action: str,
        value: str | None,
        expected_version: int,
    ) -> dict[str, Any]:
        """Append one version (app role); returns the new field state (``get_field_states`` shape).

        ``expected_version`` is 0 for the first one. Raises ``VersionConflict``, ``LookupError``
        (not the user's document) or ``ValueError`` (bad name, action or value). The value is
        stored as given: shape checks, and that ``confirmed`` equals the reading, are the caller's.
        """
        return await asyncio.to_thread(
            self._add_confirmation, user_id, doc_id, name, action, value, expected_version
        )

    async def get_history(self, user_id: str, doc_id: str, name: str) -> Rows:
        """``version, action, value, read_value, created_at``, newest first."""
        return await asyncio.to_thread(self._get_history, user_id, doc_id, name)


class PgJobQueue:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _enqueue(self, user_id: str, doc_id: str, mark_queued: bool) -> str:
        job_id = _new_id()
        try:
            with session_scope(user_id, engine=self._engine) as s:
                s.execute(
                    text(
                        "INSERT INTO ingest_job (id, document_id, owner_user_id) "
                        "VALUES (:id, :doc, :uid)"
                    ),
                    {"id": job_id, "doc": doc_id, "uid": user_id},
                )
                if mark_queued:  # same transaction: the worker cannot have claimed the job yet
                    s.execute(
                        text(
                            "UPDATE document SET status = 'queued', error_code = NULL, "
                            "updated_at = now() WHERE id = :doc"
                        ),
                        {"doc": doc_id},
                    )
        except IntegrityError as exc:
            diag = getattr(exc.orig, "diag", None)
            if getattr(diag, "constraint_name", None) == "ingest_job_open_document_key":
                raise JobAlreadyOpen from None
            raise
        return job_id

    def _has_open_job(self, user_id: str, doc_id: str) -> bool:
        with session_scope(user_id, engine=self._engine) as s:
            return (
                s.execute(
                    text(
                        "SELECT 1 FROM ingest_job WHERE document_id = :doc "
                        "AND state IN ('queued', 'running') LIMIT 1"
                    ),
                    {"doc": doc_id},
                ).first()
                is not None
            )

    def _claim(self, worker_id: str) -> dict[str, Any] | None:
        # No user: the worker role's extra ingest_job policy is what makes the row visible.
        with session_scope(None, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "UPDATE ingest_job SET state = 'running', attempts = attempts + 1, "
                        "locked_by = :w, locked_at = now() WHERE id = ("
                        "SELECT id FROM ingest_job "
                        "WHERE (state = 'queued' AND run_after <= now()) OR (state = 'running' "
                        "AND locked_at < now() - make_interval(mins => :stale)) "
                        "ORDER BY run_after, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) "
                        "RETURNING id, document_id, owner_user_id, attempts"
                    ),
                    {"w": worker_id, "stale": STALE_JOB_MINUTES},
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

    async def enqueue(self, user_id: str, doc_id: str, *, mark_queued: bool = False) -> str:
        """Queue a job for the user's own document (app role). Returns the job id.

        Raises ``JobAlreadyOpen`` when a job is already queued or running for it. With
        ``mark_queued`` the document becomes ``queued`` (error cleared) in the same transaction.
        """
        return await asyncio.to_thread(self._enqueue, user_id, doc_id, mark_queued)

    async def has_open_job(self, user_id: str, doc_id: str) -> bool:
        """True while a job for the user's document is queued or running (app role)."""
        return await asyncio.to_thread(self._has_open_job, user_id, doc_id)

    async def claim(self, worker_id: str) -> dict[str, Any] | None:
        """Claim the next due job (worker role): ``id, document_id, owner_user_id, attempts``.

        A ``running`` job locked more than ``STALE_JOB_MINUTES`` ago is claimed again and counts
        as another attempt; the caller decides when there have been too many.
        """
        return await asyncio.to_thread(self._claim, worker_id)

    async def complete(self, job_id: str) -> None:
        await asyncio.to_thread(self._complete, job_id)

    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None:
        """Fail the job; with ``retry_at`` (datetime) it is requeued to run then, else final."""
        await asyncio.to_thread(self._fail, job_id, error_code, retry_at)


_PASSAGE_SELECT = "SELECT id, document_id, page, heading, text, text_source, quality, "


class PgPrivatePassageStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _replace(self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]) -> None:
        data = []
        for i, r in enumerate(rows):
            _only_keys(r, _PASSAGE_KEYS)
            emb = r.get("embedding")
            data.append(
                {
                    "id": r.get("id") or f"{doc_id}:{i:06d}:{_new_id()[:8]}",  # sorts in order
                    "doc": doc_id,
                    "uid": user_id,
                    "page": r.get("page"),
                    "heading": r.get("heading"),
                    "text": r["text"],
                    "emb": None if emb is None else vector_literal(emb),
                    "source": str(r.get("text_source") or "text_layer"),
                    "quality": str(r.get("quality") or "good"),
                }
            )
        with session_scope(user_id, engine=self._engine) as s:
            _require_document(s, doc_id)
            s.execute(text("DELETE FROM private_passage WHERE document_id = :id"), {"id": doc_id})
            if data:
                s.execute(
                    text(
                        "INSERT INTO private_passage (id, document_id, owner_user_id, page, "
                        "heading, text, embedding, text_source, quality) VALUES (:id, :doc, :uid, "
                        ":page, :heading, :text, CAST(:emb AS vector), :source, :quality)"
                    ),
                    data,
                )

    def _list_document(self, user_id: str, doc_id: str) -> Rows:
        with session_scope(user_id, engine=self._engine) as s:
            rows = (
                s.execute(
                    text(
                        "SELECT id, document_id, page, heading, text, text_source, quality "
                        "FROM private_passage WHERE document_id = :id ORDER BY id"
                    ),
                    {"id": doc_id},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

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

        Input rows: ``text`` (required), ``page``, ``heading``, ``embedding`` (1024 floats), ``id``,
        ``text_source`` (default ``text_layer``), ``quality`` (default ``good``). Search results
        carry ``text_source`` and ``quality``.
        Raises ``LookupError`` when the document is not the user's; nothing changes then.
        """
        await asyncio.to_thread(self._replace, user_id, doc_id, rows)

    async def list_document(self, user_id: str, document_id: str) -> Rows:
        """Every passage of one of the user's own documents, in passage (id) order, no limit.

        Empty when the document is not the user's, does not exist, or has no passages.
        """
        return await asyncio.to_thread(self._list_document, user_id, document_id)

    async def fulltext(self, user_id: str, query: str, limit: int) -> Rows:
        return await asyncio.to_thread(self._fulltext, user_id, query, limit)

    async def vector(self, user_id: str, embedding: Sequence[float], limit: int) -> Rows:
        return await asyncio.to_thread(self._vector, user_id, embedding, limit)
