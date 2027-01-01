"""The regulatory library: preparation, two-person review, staff accounts (library app only).

Every write is one call to a ``library_*`` database function (migration 0008), which checks the
account, the state and the two-person rule and writes the audit row. This module cannot publish
anything the database would not. Failures are ``LibraryError(code)``; the code is the only content,
so no document text can reach a log through an exception.

Engines: ``library_engine()`` for ``PgLibraryStore`` and ``PgStaffStore``; the worker engine for
``PgLibraryJobQueue``; an owner engine for ``create_staff_user`` / ``disable_staff_user``.

The caller must have authenticated ``staff_id``: the database cannot know who is at the keyboard.
"""

import asyncio
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, OperationalError

from guidance_db.knowledge_store import vector_literal
from guidance_db.session import make_engine
from guidance_db.urls import get_library_database_url

Row = dict[str, Any]

_DOCUMENT_KEYS = frozenset(
    ("id", "title", "publisher", "kind", "temporal_basis", "line_of_business")
)
_VERSION_KEYS = frozenset(
    ("id", "reference_no", "issued_on", "language", "source_url", "licence_basis",
     "supersedes_version_id")
)  # fmt: skip
_PASSAGE_KEYS = frozenset(
    ("id", "clause_ref", "page", "heading", "text", "text_source", "quality", "included",
     "amendment_pending", "effective_from", "embedding")
)  # fmt: skip
_EDIT_KEYS = _PASSAGE_KEYS - {"id", "text_source", "quality"}

_VERSION_SELECT = (
    "SELECT id, document_id, reference_no, issued_on, effective_from, declared_effective_to, "
    "effective_to, commencement_quote, commencement_page, language, source_url, licence_basis, "
    "file_sha256, blob_key, state, revision, content_hash, prepared_by, approved_by, "
    "restore_pending, created_at, submitted_at, approved_at, withdrawn_at, review_due, "
    "supersedes_version_id FROM library_version"
)
_PASSAGE_SELECT = (
    "SELECT id, version_id, position, clause_ref, page, heading, text, reading_text, text_source, "
    "quality, included, amendment_pending, effective_from, embedding IS NULL AS embedding_missing, "
    "edited_by, checked_by FROM library_passage"
)
_AUDIT_SELECT = (
    "SELECT id, at, staff_id, action, document_id, version_id, content_hash, reason_code "
    "FROM library_audit"
)


class LibraryError(Exception):
    """``code`` is one of: not_allowed, not_found, wrong_state, same_person, stale_content,
    unchecked_pages, missing_effective_date, overlap, no_passages, invalid."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def library_engine(url: str | None = None) -> Engine:
    """Engine for the ``guidance_library`` role."""
    return make_engine(url or get_library_database_url())


def _new_id() -> str:
    return uuid.uuid4().hex


def _translate(exc: DBAPIError) -> LibraryError | None:
    diag = getattr(exc.orig, "diag", None)
    if getattr(exc.orig, "sqlstate", None) == "P9001":
        return LibraryError(str(getattr(diag, "message_primary", "invalid")))
    if getattr(diag, "constraint_name", None) == "library_version_no_overlap":
        return LibraryError("overlap")
    if isinstance(exc, IntegrityError | DataError):
        return LibraryError("invalid")  # the driver's detail may quote the row
    return None


def _write(engine: Engine, sql: str, params: Mapping[str, Any]) -> list[Row]:
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql), params)
            return [dict(r) for r in result.mappings().all()] if result.returns_rows else []
    except OperationalError:
        raise
    except DBAPIError as exc:
        mapped = _translate(exc)
        if mapped is None:
            raise
        raise mapped from None


def _rows(engine: Engine, sql: str, params: Mapping[str, Any]) -> list[Row]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def _payload(data: Mapping[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    """A misspelt ``amendment_pending`` must not silently publish a clause."""
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"unknown keys: {sorted(unknown)}")
    out = dict(data)
    if out.get("embedding") is not None:
        out["embedding"] = vector_literal(out["embedding"])
    for key, value in out.items():
        if isinstance(value, date):
            out[key] = value.isoformat()
    return out


def _passages_json(rows: Sequence[Mapping[str, Any]]) -> str:
    data = [_payload(r, _PASSAGE_KEYS) for r in rows]
    for row in data:
        row["id"] = row.get("id") or _new_id()
    return json.dumps(data)


class PgLibraryStore:
    """Library work for staff. ``staff_id`` is always first; errors are ``LibraryError``."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def _call(self, sql: str, params: Mapping[str, Any]) -> None:
        await asyncio.to_thread(_write, self._engine, sql, params)

    def _read(self, staff_id: str, sql: str, params: Mapping[str, Any]) -> list[Row]:
        staff = "SELECT 1 FROM staff_user WHERE id = :s AND disabled_at IS NULL"
        if not _rows(self._engine, staff, {"s": staff_id}):
            raise LibraryError("not_allowed")
        return _rows(self._engine, sql, params)

    async def _select(self, staff_id: str, sql: str, params: Mapping[str, Any]) -> list[Row]:
        return await asyncio.to_thread(self._read, staff_id, sql, params)

    # ---- preparer ----------------------------------------------------------------------------

    async def create_document(self, staff_id: str, document: Mapping[str, Any]) -> str:
        """Keys: ``title, publisher, kind, temporal_basis``; optional ``id, line_of_business``."""
        data = _payload(document, _DOCUMENT_KEYS)
        document_id = str(data.pop("id", None) or _new_id())
        await self._call(
            "SELECT library_create_document(:s, :id, CAST(:p AS jsonb))",
            {"s": staff_id, "id": document_id, "p": json.dumps(data)},
        )
        return document_id

    async def create_version(
        self, staff_id: str, document_id: str, version: Mapping[str, Any]
    ) -> str:
        """Optional keys: ``id, reference_no, issued_on, language, source_url, licence_basis,
        supersedes_version_id`` (a version of another document)."""
        data = _payload(version, _VERSION_KEYS)
        version_id = str(data.pop("id", None) or _new_id())
        await self._call(
            "SELECT library_create_version(:s, :d, :id, CAST(:p AS jsonb))",
            {"s": staff_id, "d": document_id, "id": version_id, "p": json.dumps(data)},
        )
        return version_id

    async def update_version(
        self, staff_id: str, version_id: str, changes: Mapping[str, Any]
    ) -> None:
        """Change the keys present (those of ``create_version`` except ``id``)."""
        data = _payload(changes, _VERSION_KEYS - {"id"})
        await self._call(
            "SELECT library_update_version(:s, :v, CAST(:p AS jsonb))",
            {"s": staff_id, "v": version_id, "p": json.dumps(data)},
        )

    async def set_dates(
        self,
        staff_id: str,
        version_id: str,
        *,
        effective_from: date | None,
        effective_to: date | None,
        commencement_quote: str | None,
        commencement_page: int | None,
    ) -> None:
        """``effective_to`` is exclusive; a start date needs the quote and page that state it."""
        await self._call(
            "SELECT library_set_dates(:s, :v, :f, :t, :q, CAST(:p AS integer))",
            {
                "s": staff_id,
                "v": version_id,
                "f": effective_from,
                "t": effective_to,
                "q": commencement_quote,
                "p": commencement_page,
            },
        )

    async def set_file(
        self, staff_id: str, version_id: str, file_sha256: str, blob_key: str
    ) -> str:
        """Record the uploaded file, drop staged passages, queue a job. Returns the job id."""
        job_id = _new_id()
        await self._call(
            "SELECT library_set_file(:s, :v, :h, :b, :j)",
            {"s": staff_id, "v": version_id, "h": file_sha256, "b": blob_key, "j": job_id},
        )
        return job_id

    async def add_passages(
        self, staff_id: str, version_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Append passages. Keys: ``text`` (required), ``id, clause_ref, page, heading,
        text_source, quality, included, amendment_pending, effective_from, embedding``."""
        await self._call(
            "SELECT library_add_passages(:s, :v, CAST(:r AS jsonb))",
            {"s": staff_id, "v": version_id, "r": _passages_json(rows)},
        )

    async def edit_passage(
        self, staff_id: str, version_id: str, passage_id: str, changes: Mapping[str, Any]
    ) -> None:
        """Keys: ``clause_ref, page, heading, text, included, amendment_pending, effective_from,
        embedding``. New ``text`` without ``embedding`` clears the vector."""
        data = _payload(changes, _EDIT_KEYS)
        await self._call(
            "SELECT library_edit_passage(:s, :v, :id, CAST(:p AS jsonb))",
            {"s": staff_id, "v": version_id, "id": passage_id, "p": json.dumps(data)},
        )

    async def submit(
        self, staff_id: str, version_id: str, content_hash: str, revision: int
    ) -> None:
        """``revision`` is the one read BEFORE reading what ``content_hash`` was computed from;
        a change in between raises ``stale_content``."""
        await self._call(
            "SELECT library_submit(:s, :v, :h, CAST(:r AS integer))",
            {"s": staff_id, "v": version_id, "h": content_hash, "r": revision},
        )

    async def restore(self, staff_id: str, version_id: str) -> None:
        """Preparer asks to restore a withdrawn version unchanged. It becomes ``submitted``; an
        approver must ``mark_checked`` and ``publish`` it (or ``return_version``)."""
        await self._call("SELECT library_restore(:s, :v)", {"s": staff_id, "v": version_id})

    # ---- approver ----------------------------------------------------------------------------

    async def mark_checked(
        self, staff_id: str, version_id: str, passage_ids: Sequence[str], checked: bool = True
    ) -> None:
        await self._call(
            "SELECT library_mark_checked(:s, :v, CAST(:ids AS text[]), :c)",
            {"s": staff_id, "v": version_id, "ids": list(passage_ids), "c": checked},
        )

    async def return_version(self, staff_id: str, version_id: str, reason_code: str) -> None:
        await self._call(
            "SELECT library_return_version(:s, :v, :r)",
            {"s": staff_id, "v": version_id, "r": reason_code},
        )

    async def publish(self, staff_id: str, version_id: str, content_hash: str) -> None:
        await self._call(
            "SELECT library_publish(:s, :v, :h)",
            {"s": staff_id, "v": version_id, "h": content_hash},
        )

    async def withdraw(self, staff_id: str, version_id: str, reason_code: str) -> None:
        await self._call(
            "SELECT library_withdraw(:s, :v, :r)",
            {"s": staff_id, "v": version_id, "r": reason_code},
        )

    # ---- reads (any active staff account) ----------------------------------------------------

    async def list_documents(self, staff_id: str) -> list[Row]:
        return await self._select(
            staff_id,
            "SELECT id, title, publisher, kind, temporal_basis, line_of_business, created_by, "
            "created_at FROM library_document ORDER BY title, id",
            {},
        )

    async def list_versions(self, staff_id: str, document_id: str) -> list[Row]:
        return await self._select(
            staff_id,
            _VERSION_SELECT + " WHERE document_id = :d ORDER BY created_at, id",
            {"d": document_id},
        )

    async def queue(self, staff_id: str, states: Sequence[str]) -> list[Row]:
        """Versions in any of ``states``, oldest first."""
        return await self._select(
            staff_id,
            _VERSION_SELECT + " WHERE state = ANY(CAST(:st AS text[])) ORDER BY created_at, id",
            {"st": [str(s) for s in states]},
        )

    async def overdue_reviews(self, staff_id: str) -> list[Row]:
        """Published versions past ``review_due`` (still served)."""
        return await self._select(
            staff_id,
            _VERSION_SELECT + " WHERE state IN ('approved', 'superseded') AND review_due < "
            "(now() AT TIME ZONE 'Asia/Kolkata')::date ORDER BY review_due, id",
            {},
        )

    async def get_version(self, staff_id: str, version_id: str) -> Row | None:
        rows = await self._select(staff_id, _VERSION_SELECT + " WHERE id = :v", {"v": version_id})
        return rows[0] if rows else None

    async def list_passages(self, staff_id: str, version_id: str) -> list[Row]:
        return await self._select(
            staff_id,
            _PASSAGE_SELECT + " WHERE version_id = :v ORDER BY position, id",
            {"v": version_id},
        )

    async def get_passage(self, staff_id: str, version_id: str, passage_id: str) -> Row | None:
        rows = await self._select(
            staff_id,
            _PASSAGE_SELECT + " WHERE version_id = :v AND id = :id",
            {"v": version_id, "id": passage_id},
        )
        return rows[0] if rows else None

    async def history(self, staff_id: str, document_id: str) -> Row:
        """``{"versions": [...], "events": [...]}``, both oldest first."""
        events = await self._select(
            staff_id, _AUDIT_SELECT + " WHERE document_id = :d ORDER BY id", {"d": document_id}
        )
        return {"versions": await self.list_versions(staff_id, document_id), "events": events}

    async def audit(
        self, staff_id: str, *, limit: int = 100, before_id: int | None = None
    ) -> list[Row]:
        """Newest first."""
        return await self._select(
            staff_id,
            _AUDIT_SELECT + " WHERE CAST(:b AS bigint) IS NULL OR id < :b "
            "ORDER BY id DESC LIMIT :n",
            {"b": before_id, "n": limit},
        )


class PgLibraryJobQueue:
    """Ingestion jobs for the worker role. It can read and write nothing else in the library."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def claim(self, worker_id: str) -> Row | None:
        """``id, version_id, attempts, blob_key, file_sha256``, or None. A job locked for more
        than 90 minutes is claimed again; the caller decides when attempts are too many."""
        rows = await asyncio.to_thread(
            _write, self._engine, "SELECT * FROM library_claim_job(:w)", {"w": worker_id}
        )
        return rows[0] if rows else None

    async def add_passages(
        self, job_id: str, worker_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Replace the version's staged passages (keys as ``PgLibraryStore.add_passages``)."""
        await asyncio.to_thread(
            _write,
            self._engine,
            "SELECT library_job_add_passages(:j, :w, CAST(:r AS jsonb))",
            {"j": job_id, "w": worker_id, "r": _passages_json(rows)},
        )

    async def complete(self, job_id: str, worker_id: str) -> None:
        await asyncio.to_thread(
            _write,
            self._engine,
            "SELECT library_job_complete(:j, :w)",
            {"j": job_id, "w": worker_id},
        )

    async def fail(
        self, job_id: str, worker_id: str, error_code: str, retry_at: datetime | None = None
    ) -> None:
        """With ``retry_at`` the job is requeued; else it is final and the version is a draft."""
        await asyncio.to_thread(
            _write,
            self._engine,
            "SELECT library_job_fail(:j, :w, :e, CAST(:r AS timestamptz))",
            {"j": job_id, "w": worker_id, "e": error_code, "r": retry_at},
        )


class PgStaffStore:
    """Staff login state and sessions (``guidance_library``). Hashing and TOTP are the caller's."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def _one(self, sql: str, params: Mapping[str, Any]) -> Row | None:
        rows = await asyncio.to_thread(_write, self._engine, sql, params)
        return rows[0] if rows else None

    async def get_by_username(self, username: str) -> Row | None:
        """Includes ``password_hash`` and ``totp_secret``; disabled accounts are not returned."""
        return await self._one(
            "SELECT id, username, display_name, role, password_hash, totp_secret, totp_last_step, "
            "failed_attempts, locked_until FROM staff_user "
            "WHERE username = :u AND disabled_at IS NULL",
            {"u": username},
        )

    async def record_failure(
        self, staff_id: str, *, lock_after: int, lock_until: datetime
    ) -> datetime | None:
        """Count a failed login; returns ``locked_until`` once ``lock_after`` is reached."""
        row = await self._one(
            "UPDATE staff_user SET failed_attempts = failed_attempts + 1, locked_until = CASE "
            "WHEN failed_attempts + 1 >= :n THEN CAST(:u AS timestamptz) ELSE locked_until END "
            "WHERE id = :s RETURNING locked_until",
            {"s": staff_id, "n": lock_after, "u": lock_until},
        )
        return None if row is None else row["locked_until"]

    async def record_success(self, staff_id: str) -> None:
        await self._one(
            "UPDATE staff_user SET failed_attempts = 0, locked_until = NULL WHERE id = :s",
            {"s": staff_id},
        )

    async def accept_totp_step(self, staff_id: str, step: int) -> bool:
        """Atomically use a TOTP time step; False if it or a later one was already used."""
        row = await self._one(
            "UPDATE staff_user SET totp_last_step = :t WHERE id = :s "
            "AND (totp_last_step IS NULL OR totp_last_step < :t) RETURNING id",
            {"s": staff_id, "t": step},
        )
        return row is not None

    async def record_login(self, staff_id: str | None, outcome: str) -> None:
        """Audit ``login_ok``, ``login_failed``, ``login_locked`` or ``logout``."""
        await self._one("SELECT library_record_login(:s, :o)", {"s": staff_id, "o": outcome})

    async def create_session(
        self,
        staff_id: str,
        token_hash: str,
        *,
        idle_expires_at: datetime,
        absolute_expires_at: datetime,
    ) -> str:
        session_id = _new_id()
        await self._one(
            "INSERT INTO staff_session (id, staff_id, token_hash, idle_expires_at, "
            "absolute_expires_at) VALUES (:id, :s, :t, :i, :a)",
            {
                "id": session_id,
                "s": staff_id,
                "t": token_hash,
                "i": idle_expires_at,
                "a": absolute_expires_at,
            },
        )
        return session_id

    async def resolve_session(self, token_hash: str, now: datetime) -> Row | None:
        """A live session of an active account: ``id, staff_id, role, display_name,
        idle_expires_at, absolute_expires_at``."""
        return await self._one(
            "SELECT s.id, s.staff_id, u.role, u.display_name, s.idle_expires_at, "
            "s.absolute_expires_at FROM staff_session s JOIN staff_user u ON u.id = s.staff_id "
            "WHERE s.token_hash = :t AND s.revoked_at IS NULL AND u.disabled_at IS NULL "
            "AND s.idle_expires_at > :now AND s.absolute_expires_at > :now",
            {"t": token_hash, "now": now},
        )

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None:
        await self._one(
            "UPDATE staff_session SET last_seen_at = :now, idle_expires_at = :i "
            "WHERE id = :id AND revoked_at IS NULL",
            {"id": session_id, "now": now, "i": idle_expires_at},
        )

    async def revoke_session(self, session_id: str, now: datetime) -> None:
        await self._one(
            "UPDATE staff_session SET revoked_at = :now WHERE id = :id AND revoked_at IS NULL",
            {"id": session_id, "now": now},
        )


_STAFF_AUDIT = text("SELECT library_log(:s, :a, NULL, NULL, NULL, NULL)")


def create_staff_user(
    engine: Engine,
    *,
    username: str,
    display_name: str,
    role: str,
    password_hash: str,
    totp_secret: str,
) -> str:
    """Create an account (OWNER engine: a command on the server). Returns the staff id."""
    staff_id = _new_id()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO staff_user (id, username, display_name, role, password_hash, "
                    "totp_secret) VALUES (:id, :u, :d, :r, :p, :t)"
                ),
                {
                    "id": staff_id,
                    "u": username,
                    "d": display_name,
                    "r": role,
                    "p": password_hash,
                    "t": totp_secret,
                },
            )
            conn.execute(_STAFF_AUDIT, {"s": staff_id, "a": "staff_created"})
    except IntegrityError:
        raise LibraryError("invalid") from None  # the detail would quote the row, hashes included
    return staff_id


def disable_staff_user(engine: Engine, staff_id: str) -> None:
    """Disable an account and revoke its sessions (OWNER engine)."""
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE staff_user SET disabled_at = now() WHERE id = :s"), {"s": staff_id}
        )
        conn.execute(
            text(
                "UPDATE staff_session SET revoked_at = now() "
                "WHERE staff_id = :s AND revoked_at IS NULL"
            ),
            {"s": staff_id},
        )
        conn.execute(_STAFF_AUDIT, {"s": staff_id, "a": "staff_disabled"})
