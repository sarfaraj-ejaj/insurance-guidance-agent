"""Claim checklists: ``claim_case`` and ``claim_item`` (private, row level security).

Every method takes ``user_id`` first and runs inside ``session_scope(user_id)``, so RLS applies.
Methods return plain dicts (dates stay ``date`` / ``datetime``, ``rule`` stays a dict). Engines are
synchronous; async methods use ``asyncio.to_thread`` like ``document_store``. Use the
``guidance_app`` engine: no other role has any privilege on these tables.

Nothing here logs. Quotes and dates are returned to the caller and written to the database only.
"""

import asyncio
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from guidance_db.session import session_scope

Row = dict[str, Any]

STALE_MINUTES = 15
CASE_STATUSES = ("generating", "ready", "failed")

_CASE_COLUMNS = (
    "id",
    "owner_user_id",
    "claim_type",
    "policy_document_id",
    "admission_date",
    "discharge_date",
    "event_date",
    "generator_version",
    "catalogue_version",
    "generated_at",
    "created_at",
    "updated_at",
    # A generation that has not touched the row for STALE_MINUTES reads as failed (no job needed).
    "CASE WHEN status = 'generating' AND updated_at < now() - make_interval(mins => "
    f"{STALE_MINUTES}) THEN 'failed' ELSE status END AS status",
    "progress_done",
    "progress_total",
)
_CASE_SELECT = "SELECT " + ", ".join(_CASE_COLUMNS) + " FROM claim_case"  # noqa: S608
_CASE_REQUIRED = ("claim_type", "policy_document_id", "generator_version", "catalogue_version")
_DATE_KEYS = ("admission_date", "discharge_date", "event_date")

_ITEM_COLUMNS = (
    "id",
    "case_id",
    "position",
    "item_code",
    "category",
    "found",
    "label_code",
    "basis",
    "document_id",
    "page",
    "quote",
    "document_sha256",
    "knowledge_passage_id",
    "knowledge_version",
    "rule",
    "due_date",
    "conflict",
    "state",
    "done_at",
    "text_source",
    "regulation_version_id",
)
_ITEM_SELECT = "SELECT " + ", ".join(_ITEM_COLUMNS) + " FROM claim_item"  # noqa: S608
_ITEM_REQUIRED = ("item_code", "category", "found", "label_code")
_ITEM_INSERT = (
    "INSERT INTO claim_item (id, case_id, owner_user_id, position, item_code, category, found, "  # noqa: S608 (fixed fragments; values are bound)
    "label_code, basis, document_id, page, quote, document_sha256, knowledge_passage_id, "
    "knowledge_version, rule, due_date, conflict, state, done_at, text_source, "
    "regulation_version_id) "
    "VALUES (:id, :case_id, :uid, "
    ":position, :item_code, :category, :found, :label_code, :basis, :document_id, :page, :quote, "
    ":document_sha256, :knowledge_passage_id, :knowledge_version, CAST(:rule AS jsonb), "
    ":due_date, :conflict, :state, :done_at, :text_source, "
    ":regulation_version_id)"
)
_STATES = ("todo", "done", "not_applicable")


class ClaimLimitExceeded(Exception):  # noqa: N818 (a condition, not an error class by name)
    """``create_case`` would exceed ``max_open`` cases for the user; nothing was stored."""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _item_params(
    user_id: str, case_id: str, position: int, item: Mapping[str, Any], state: str, done_at: Any
) -> dict[str, Any]:
    for col in _ITEM_REQUIRED:
        if item.get(col) is None:
            raise ValueError(f"claim item is missing {col!r}")
    rule = item.get("rule")
    return {
        "id": item.get("id") or _new_id("itm"),
        "case_id": case_id,
        "uid": user_id,
        "position": position,
        "item_code": item["item_code"],
        "category": str(item["category"]),
        "found": bool(item["found"]),
        "label_code": item["label_code"],
        "basis": _opt_str(item.get("basis")),
        "document_id": item.get("document_id"),
        "page": item.get("page"),
        "quote": item.get("quote"),
        "document_sha256": item.get("document_sha256"),
        "knowledge_passage_id": item.get("knowledge_passage_id"),
        "knowledge_version": item.get("knowledge_version"),
        "rule": None if rule is None else json.dumps(rule, sort_keys=True),
        "due_date": item.get("due_date"),
        "conflict": bool(item.get("conflict", False)),
        "state": state,
        "done_at": done_at,
        "text_source": _opt_str(item.get("text_source")),
        "regulation_version_id": item.get("regulation_version_id"),
    }


def _initial_state(item: Mapping[str, Any]) -> tuple[str, Any]:
    state = str(item.get("state") or "todo")
    return state, item.get("done_at") if state == "done" else None


def _load_items(s: Session, case_id: str) -> list[Row]:
    rows = (
        s.execute(text(_ITEM_SELECT + " WHERE case_id = :c ORDER BY position, id"), {"c": case_id})
        .mappings()
        .all()
    )
    return [dict(r) for r in rows]


def _with_progress(case: Row) -> Row:
    done, total = case.pop("progress_done"), case.pop("progress_total")
    case["progress"] = None if done is None else {"done": done, "total": total}
    return case


def _check_status(status: str) -> str:
    if status not in CASE_STATUSES:
        raise ValueError(f"unknown claim status {status!r}")
    return status


def _load_case(s: Session, case_id: str) -> Row | None:
    row = s.execute(text(_CASE_SELECT + " WHERE id = :c"), {"c": case_id}).mappings().first()
    if row is None:
        return None
    case = _with_progress(dict(row))
    case["items"] = _load_items(s, case_id)
    return case


class PgClaimStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # ---- sync implementations ----------------------------------------------------------------

    def _create_case(
        self,
        user_id: str,
        case: Mapping[str, Any],
        items: Sequence[Mapping[str, Any]],
        max_open: int | None,
        status: str,
    ) -> Row:
        _check_status(status)
        for col in _CASE_REQUIRED:
            if case.get(col) is None:
                raise ValueError(f"claim case is missing {col!r}")
        case_id = case.get("id") or _new_id("clm")
        params = {
            "id": case_id,
            "uid": user_id,
            "claim_type": str(case["claim_type"]),
            "doc": case["policy_document_id"],
            "admission": case.get("admission_date"),
            "discharge": case.get("discharge_date"),
            "event": case.get("event_date"),
            "gen": case["generator_version"],
            "cat": case["catalogue_version"],
            "generated_at": case.get("generated_at"),
            "status": status,
        }
        item_rows = [
            _item_params(user_id, case_id, i, it, *_initial_state(it)) for i, it in enumerate(items)
        ]
        with session_scope(user_id, engine=self._engine) as s:
            if max_open is not None:
                # Serialise concurrent creates of ONE user so the count below cannot be raced.
                s.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": f"claim_case:{user_id}"},
                )
                if s.execute(text("SELECT count(*) FROM claim_case")).scalar_one() >= max_open:
                    raise ClaimLimitExceeded
            s.execute(
                text(
                    "INSERT INTO claim_case (id, owner_user_id, claim_type, policy_document_id, "  # noqa: S608
                    "admission_date, discharge_date, event_date, generator_version, "
                    "catalogue_version, generated_at, status) "
                    "VALUES (:id, :uid, :claim_type, :doc, "
                    ":admission, :discharge, :event, :gen, :cat, COALESCE(:generated_at, now()), "
                    ":status)"
                ),
                params,
            )
            if item_rows:
                s.execute(text(_ITEM_INSERT), item_rows)
            created = _load_case(s, case_id)
        assert created is not None
        return created

    def _get_case(self, user_id: str, case_id: str) -> Row | None:
        with session_scope(user_id, engine=self._engine) as s:
            return _load_case(s, case_id)

    def _list_cases(self, user_id: str) -> list[Row]:
        with session_scope(user_id, engine=self._engine) as s:
            cases = [
                _with_progress(dict(r))
                for r in s.execute(text(_CASE_SELECT + " ORDER BY created_at DESC, id"))
                .mappings()
                .all()
            ]
            counts = s.execute(
                text("SELECT case_id, state, count(*) AS n FROM claim_item GROUP BY case_id, state")
            ).all()
        by_case: dict[str, dict[str, int]] = {}
        for case_id, state, n in counts:
            by_case.setdefault(case_id, dict.fromkeys(_STATES, 0))[state] = int(n)
        for case in cases:
            by_state = by_case.get(case["id"], dict.fromkeys(_STATES, 0))
            case["counts"] = {**by_state, "total": sum(by_state.values())}
        return cases

    def _set_progress(self, user_id: str, case_id: str, done: int, total: int) -> Row | None:
        if not 0 <= done <= total:
            raise ValueError("progress needs 0 <= done <= total")
        with session_scope(user_id, engine=self._engine) as s:
            updated = s.execute(
                text(
                    "UPDATE claim_case SET progress_done = :d, progress_total = :t, "
                    "updated_at = now() WHERE id = :id RETURNING id"
                ),
                {"d": done, "t": total, "id": case_id},
            ).first()
            return None if updated is None else _load_case(s, case_id)

    def _set_status(self, user_id: str, case_id: str, status: str) -> Row | None:
        _check_status(status)
        with session_scope(user_id, engine=self._engine) as s:
            updated = s.execute(
                text(
                    "UPDATE claim_case SET status = :st, updated_at = now() "
                    "WHERE id = :id RETURNING id"
                ),
                {"st": status, "id": case_id},
            ).first()
            return None if updated is None else _load_case(s, case_id)

    def _set_item_state(
        self, user_id: str, case_id: str, item_id: str, state: str, now: datetime
    ) -> Row | None:
        state = str(state)
        with session_scope(user_id, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "UPDATE claim_item SET state = CAST(:state AS text), "  # noqa: S608
                        "done_at = CASE WHEN CAST(:state AS text) = 'done' "
                        "THEN CAST(:now AS timestamptz) "
                        "ELSE NULL END WHERE id = :id AND case_id = :case RETURNING "
                        + ", ".join(_ITEM_COLUMNS)
                    ),
                    {"state": state, "now": now, "id": item_id, "case": case_id},
                )
                .mappings()
                .first()
            )
        return None if row is None else dict(row)

    def _update_dates(
        self,
        user_id: str,
        case_id: str,
        dates: Mapping[str, date | None],
        due_dates: Mapping[str, date | None],
    ) -> Row | None:
        params = {k: dates.get(k) for k in _DATE_KEYS}
        with session_scope(user_id, engine=self._engine) as s:
            updated = s.execute(
                text(
                    "UPDATE claim_case SET admission_date = :admission_date, "
                    "discharge_date = :discharge_date, event_date = :event_date, "
                    "updated_at = now() WHERE id = :id RETURNING id"
                ),
                {**params, "id": case_id},
            ).first()
            if updated is None:
                return None
            if due_dates:
                s.execute(
                    text(
                        "UPDATE claim_item SET due_date = :due WHERE case_id = :case "
                        "AND item_code = :code"
                    ),
                    [{"due": d, "case": case_id, "code": c} for c, d in due_dates.items()],
                )
            return _load_case(s, case_id)

    def _replace_items(
        self,
        user_id: str,
        case_id: str,
        items: Sequence[Mapping[str, Any]],
        keep_state: bool,
        case_updates: Mapping[str, Any] | None,
    ) -> Row | None:
        updates = dict(case_updates or {})
        with session_scope(user_id, engine=self._engine) as s:
            # Row lock: two refreshes of one case serialise instead of interleaving.
            if (
                s.execute(
                    text("SELECT 1 FROM claim_case WHERE id = :id FOR UPDATE"), {"id": case_id}
                ).first()
                is None
            ):
                return None
            old = {
                r[0]: (r[1], r[2])
                for r in s.execute(
                    text("SELECT item_code, state, done_at FROM claim_item WHERE case_id = :c"),
                    {"c": case_id},
                )
            }
            s.execute(text("DELETE FROM claim_item WHERE case_id = :c"), {"c": case_id})
            rows = []
            for i, it in enumerate(items):
                state, done_at = _initial_state(it)
                if keep_state and it.get("item_code") in old:
                    state, done_at = old[it["item_code"]]
                rows.append(_item_params(user_id, case_id, i, it, state, done_at))
            if rows:
                s.execute(text(_ITEM_INSERT), rows)
            dates = [k for k in _DATE_KEYS if k in updates]
            if dates:
                s.execute(
                    text(
                        "UPDATE claim_case SET "  # noqa: S608 (column names from _DATE_KEYS)
                        + ", ".join(f"{k} = :{k}" for k in dates)
                        + " WHERE id = :id"
                    ),
                    {**{k: updates[k] for k in dates}, "id": case_id},
                )
            s.execute(
                text(
                    "UPDATE claim_case SET generated_at = COALESCE(:generated_at, now()), "
                    "generator_version = COALESCE(:gen, generator_version), "
                    "catalogue_version = COALESCE(:cat, catalogue_version), "
                    "updated_at = now() WHERE id = :id"
                ),
                {
                    "generated_at": updates.get("generated_at"),
                    "gen": updates.get("generator_version"),
                    "cat": updates.get("catalogue_version"),
                    "id": case_id,
                },
            )
            return _load_case(s, case_id)

    def _delete_case(self, user_id: str, case_id: str) -> bool:
        with session_scope(user_id, engine=self._engine) as s:
            res = s.execute(
                text("DELETE FROM claim_case WHERE id = :id RETURNING id"), {"id": case_id}
            )
            return res.first() is not None

    def _count_open(self, user_id: str) -> int:
        with session_scope(user_id, engine=self._engine) as s:
            return int(s.execute(text("SELECT count(*) FROM claim_case")).scalar_one())

    def _newer_documents(self, user_id: str, case_id: str) -> int:
        with session_scope(user_id, engine=self._engine) as s:
            return int(
                s.execute(
                    text(
                        "SELECT count(*) FROM document d, claim_case c WHERE c.id = :c "
                        "AND d.status = 'ready' AND d.created_at > c.generated_at"
                    ),
                    {"c": case_id},
                ).scalar_one()
            )

    # ---- async API ---------------------------------------------------------------------------

    async def create_case(
        self,
        user_id: str,
        case: Mapping[str, Any],
        items: Sequence[Mapping[str, Any]],
        *,
        max_open: int | None = None,
        status: str = "ready",
    ) -> Row:
        """Insert the case and all its items in ONE transaction; returns the case with ``items``.

        ``case``: ``claim_type``, ``policy_document_id``, ``generator_version``,
        ``catalogue_version`` (required); ``admission_date``, ``discharge_date``, ``event_date``,
        ``generated_at`` (default now), ``id``. Any ``owner_user_id`` is ignored. Items are stored
        in the order given; each needs ``item_code``, ``category``, ``found``, ``label_code`` and
        may carry the evidence columns, ``rule`` (dict), ``due_date``, ``conflict``, ``state``.
        With ``max_open`` the per-user limit is checked atomically and ``ClaimLimitExceeded`` is
        raised. ``status`` (``generating|ready|failed``, default ready) is the generation state;
        a generating case has no progress until ``set_progress``.
        A document that is not the user's, or any violated CHECK, raises a
        ``sqlalchemy.exc.DBAPIError`` and nothing is stored.
        """
        return await asyncio.to_thread(self._create_case, user_id, case, items, max_open, status)

    async def get_case(self, user_id: str, case_id: str) -> Row | None:
        """The case with ``items`` ordered by position, ``status`` and ``progress`` (None or
        ``{"done", "total"}``); a ``generating`` case idle for 15 minutes reads as ``failed``.
        None when not the user's or missing."""
        return await asyncio.to_thread(self._get_case, user_id, case_id)

    async def list_cases(self, user_id: str) -> list[Row]:
        """Case rows (newest first) with ``counts`` = items by state plus ``total``; no items."""
        return await asyncio.to_thread(self._list_cases, user_id)

    async def set_progress(self, user_id: str, case_id: str, done: int, total: int) -> Row | None:
        """Record ``done`` of ``total`` steps (``0 <= done <= total``, else ``ValueError``) and
        touch ``updated_at``. The updated case, or None when not the user's."""
        return await asyncio.to_thread(self._set_progress, user_id, case_id, done, total)

    async def set_status(self, user_id: str, case_id: str, status: str) -> Row | None:
        """Set ``generating|ready|failed`` (else ``ValueError``) and touch ``updated_at``.
        The updated case, or None when not the user's."""
        return await asyncio.to_thread(self._set_status, user_id, case_id, status)

    async def set_item_state(
        self, user_id: str, case_id: str, item_id: str, state: str, now: datetime
    ) -> Row | None:
        """Set ``todo|done|not_applicable``; ``done_at`` = ``now`` for done, else NULL."""
        return await asyncio.to_thread(self._set_item_state, user_id, case_id, item_id, state, now)

    async def update_dates(
        self,
        user_id: str,
        case_id: str,
        dates: Mapping[str, date | None],
        due_dates: Mapping[str, date | None],
    ) -> Row | None:
        """Replace all three dates (a missing key becomes NULL) and set ``due_date`` of the items
        named by ``due_dates`` (keyed by ``item_code``; other items are untouched)."""
        return await asyncio.to_thread(self._update_dates, user_id, case_id, dates, due_dates)

    async def replace_items(
        self,
        user_id: str,
        case_id: str,
        items: Sequence[Mapping[str, Any]],
        keep_state: bool,
        *,
        case_updates: Mapping[str, Any] | None = None,
    ) -> Row | None:
        """Replace ALL items in one transaction (refresh); with ``keep_state`` the state and
        ``done_at`` of an item are carried over by ``item_code``. ``generated_at`` becomes now
        unless ``case_updates`` (``generated_at``, ``generator_version``, ``catalogue_version``)
        says otherwise. Date keys in ``case_updates`` set those case dates in the same
        transaction. None (nothing changed) when the case is not the user's."""
        return await asyncio.to_thread(
            self._replace_items, user_id, case_id, items, keep_state, case_updates
        )

    async def delete_case(self, user_id: str, case_id: str) -> bool:
        """Delete the case; its items cascade. False when not the user's."""
        return await asyncio.to_thread(self._delete_case, user_id, case_id)

    async def count_open(self, user_id: str) -> int:
        """Number of the user's cases (a case has no closed state, so all of them are open)."""
        return await asyncio.to_thread(self._count_open, user_id)

    async def newer_documents(self, user_id: str, case_id: str) -> int:
        """The user's ``ready`` documents uploaded after the case was generated (0 if missing)."""
        return await asyncio.to_thread(self._newer_documents, user_id, case_id)
