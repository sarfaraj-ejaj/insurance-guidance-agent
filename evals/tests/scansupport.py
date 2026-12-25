"""Helpers for the Slice 6 db-marked evals: scan uploads, the worker on real stores, grants."""

import json
from pathlib import Path
from typing import Any

import httpx
from authsupport import Login
from claimsupport import REPORT_PATH, permitted, rows
from dbsupport import Stack
from guidance_db.urls import derive_app_url, derive_auth_url, derive_public_url, derive_worker_url
from guidance_evals.scans_eval import ReadingCopierGateway
from guidance_ingestion.scan_fakes import FakeScan
from guidance_llm import Completion, Message, Task
from guidance_worker import Deps, run_once
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

SCAN_REPORT_PATH = Path(REPORT_PATH).with_name("scans_db_report.json")
SCAN_TABLES = ("document_page", "document_field_confirmation")
ERASURE_TABLES = (
    "document", "document_page", "document_field", "document_field_confirmation",
    "private_passage", "ingest_job", "claim_case", "claim_item",
)  # fmt: skip
# the grants of migration 0006: role -> table -> verbs it may run
ALLOWED: dict[str, dict[str, set[str]]] = {
    "app": {"document_page": {"SELECT"}, "document_field_confirmation": {"SELECT", "INSERT"}},
    "worker": {
        "document_page": {"SELECT", "INSERT", "DELETE"},
        "document_field_confirmation": set(),
    },
    "public": {"document_page": set(), "document_field_confirmation": set()},
    "auth": {"document_page": set(), "document_field_confirmation": set()},
}  # fmt: skip
VERBS = {
    "SELECT": "SELECT 1 FROM {t} LIMIT 1",
    "INSERT": "INSERT INTO {t} DEFAULT VALUES",
    "UPDATE": "UPDATE {t} SET owner_user_id = owner_user_id WHERE false",
    "DELETE": "DELETE FROM {t} WHERE false",
}


class WideCopierGateway(ReadingCopierGateway):
    """The copier with 1024-wide vectors, the width of ``private_passage.embedding``."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [(v * 4)[:1024] for v in await super().embed(texts)]


class BlankGateway(WideCopierGateway):
    """A model that finds no field at all (a reprocess that reads less than before)."""

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        return Completion(text="{}", parsed={}, model="blank")


def worker_deps(stack: Stack, gateway: Any, **kw: Any) -> Deps:
    from guidance_db import PgDocumentStore, PgJobQueue, PgPrivatePassageStore

    return Deps(
        queue=PgJobQueue(stack.worker_engine),
        documents=PgDocumentStore(stack.worker_engine),
        passages=PgPrivatePassageStore(stack.worker_engine),
        blobs=stack.blobs,
        gateway=gateway,
        **kw,
    )


async def work_all(stack: Stack, gateway: Any) -> int:
    """Run the worker until the queue is empty (real Tesseract in the child); returns jobs run."""
    n = 0
    while await run_once(worker_deps(stack, gateway)):
        n += 1
        assert n < 20, "the worker keeps finding jobs"
    return n


async def upload_scan(c: httpx.AsyncClient, who: Login, scan: FakeScan) -> str:
    r = await c.post(
        "/v1/documents?kind=policy",
        content=scan.data,
        headers={**who.h, "Content-Type": scan.content_type},
    )
    assert r.status_code == 202, r.text
    return r.json()["id"]


def by_name(detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in detail["fields"]}


def confirmation_snapshot(owner_url: str, doc_id: str) -> str:
    found = rows(
        owner_url,
        "SELECT id, name, version, action, value, read_value FROM document_field_confirmation "
        "WHERE document_id = :d ORDER BY name, version",
        d=doc_id,
    )
    return json.dumps(found, sort_keys=True, default=str)


def table_count(owner_url: str, table: str, user_id: str | None = None) -> int:
    where = " WHERE owner_user_id = :u" if user_id else ""
    return rows(owner_url, f"SELECT count(*) AS n FROM {table}{where}", u=user_id)[0]["n"]  # noqa: S608


def residue(owner_url: str, user_id: str | None = None) -> dict[str, int]:
    found = {t: table_count(owner_url, t, user_id) for t in ERASURE_TABLES}
    return {t: n for t, n in found.items() if n}


def measure_scan_privilege(owner_url: str) -> tuple[list[str], list[str], int]:
    """(forbidden ``role:verb:table`` that ran, granted ones that did not, probes made)."""
    engines = {
        "app": create_engine(derive_app_url(owner_url)),
        "public": create_engine(derive_public_url(owner_url)),
        "worker": create_engine(derive_worker_url(owner_url)),
        "auth": create_engine(derive_auth_url(owner_url)),
    }
    leaks: list[str] = []
    missing: list[str] = []
    probes = 0
    try:
        for role, tables in ALLOWED.items():
            for table, allowed in tables.items():
                for verb, sql in VERBS.items():
                    probes += 1
                    ran = permitted(engines[role], sql.format(t=table))
                    if ran and verb not in allowed:
                        leaks.append(f"{role}:{verb}:{table}")
                    if not ran and verb in allowed:
                        missing.append(f"{role}:{verb}:{table}")
    finally:
        for e in engines.values():
            e.dispose()
    return leaks, missing, probes


def scan_rls_leaks(owner_url: str, engine: Engine, owner: str, other_user: str) -> list[str]:
    """What the app role can read or plant in ``owner``'s scan rows (nobody, other user)."""
    pages = rows(
        owner_url, "SELECT document_id FROM document_page WHERE owner_user_id = :u", u=owner
    )
    assert pages, "nothing to protect: the probe would prove nothing"
    doc = pages[0]["document_id"]
    leaks: list[str] = []
    for who in ("", other_user):
        label = "nobody" if not who else "other"
        for table in SCAN_TABLES:
            with engine.connect() as conn:
                conn.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": who})
                n = conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE owner_user_id = :o"),  # noqa: S608
                    {"o": owner},
                ).scalar_one()
                if n:
                    leaks.append(f"{label}:SELECT:{table}")
                conn.rollback()
        with engine.connect() as conn:
            conn.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": who})
            try:  # plant a confirmation in the owner's name
                conn.execute(
                    text(
                        "INSERT INTO document_field_confirmation "
                        "(id, document_id, owner_user_id, name, version, action, value) "
                        "VALUES ('dfc_planted', :d, :o, 'sum_insured', 99, 'corrected', '1')"
                    ),
                    {"d": doc, "o": owner},
                )
                leaks.append(f"{label}:INSERT:document_field_confirmation")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "42501", "not refused by RLS"
            conn.rollback()
    return leaks


def record_scan_metric(name: str, value: float, **detail: Any) -> None:
    """Merge one measured value into ``.data/scans_db_report.json`` (counts and labels only)."""
    SCAN_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = (
        json.loads(SCAN_REPORT_PATH.read_text(encoding="utf-8"))
        if SCAN_REPORT_PATH.exists()
        else {}
    )
    data[name] = {"value": value, **detail}
    SCAN_REPORT_PATH.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def find_leaks(secrets: dict[str, list[str]], haystacks: list[tuple[str, str]]) -> list[str]:
    """``kind in where`` for every secret found inside any haystack (logs, error bodies)."""
    return [
        f"{kind} in {where}"
        for kind, values in secrets.items()
        for value in values
        for where, hay in haystacks
        if value and value in hay
    ]
