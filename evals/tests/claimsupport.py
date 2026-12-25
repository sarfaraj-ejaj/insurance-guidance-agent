"""Helpers for the Slice 5 db-marked evals: claim wiring, privilege probe, snapshots, report."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
from authsupport import AuthRig
from dbsupport import Stack, Wide1024Gateway
from guidance_api.claim_wiring import ClaimRuntime
from guidance_api.claims import get_claim_runtime
from guidance_db import PgClaimStore
from guidance_db.urls import derive_app_url, derive_auth_url, derive_public_url, derive_worker_url
from guidance_evals.claims_eval import FakeKnowledge, ScriptedClaimGateway
from guidance_orchestration.claims import ClaimDeps, ClaimPlanResult, generate_claim_plan
from guidance_orchestration.private_adapters import PgPrivateRetriever
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

CLAIM_TABLES = ("claim_case", "claim_item")
REPORT_PATH = Path(__file__).resolve().parents[2] / ".data" / "claims_db_report.json"


def wire_claims(rig: AuthRig, stack: Stack, model: ScriptedClaimGateway) -> None:
    """The real claim routes, flow, store and retriever; only the model is scripted."""
    deps = ClaimDeps(
        gateway=model,
        # query vectors must match the 1024-wide vectors the worker stored
        retriever=PgPrivateRetriever(stack.passages, Wide1024Gateway(dim=32)),
        knowledge=FakeKnowledge(),
        clock=rig.clock,
    )

    async def generate(
        user_id: str,
        claim_type: Any,
        document_ids: list[str],
        dates: Any,
        *,
        on_progress: Any = None,
        document_hashes: Any = None,
    ) -> Any:
        result: ClaimPlanResult = await generate_claim_plan(
            user_id=user_id,
            claim_type=claim_type,
            document_ids=document_ids,
            dates=dates,
            deps=deps,
            document_hashes=document_hashes,
            on_progress=on_progress,
        )
        return result

    runtime = ClaimRuntime(PgClaimStore(stack.app_engine), stack.docs, generate)
    rig.app.dependency_overrides[get_claim_runtime] = lambda: runtime


async def create_and_wait(
    c: httpx.AsyncClient, body: dict[str, Any], headers: dict[str, str], *, wait_s: float = 60.0
) -> httpx.Response:
    """POST (202, generating), then poll the case until it is ready; returns the finished case.

    The wait is bounded: a case still generating or failed after ``wait_s`` fails the test.
    """
    r = await c.post("/v1/private/claims", json=body, headers=headers)
    assert r.status_code == 202, r.text
    url = f"/v1/private/claims/{r.json()['case_id']}"
    deadline = time.monotonic() + wait_s
    while True:
        got = await c.get(url, headers=headers)
        assert got.status_code == 200, got.text
        status = got.json()["status"]
        if status == "ready":
            return got
        assert status == "generating" and time.monotonic() < deadline, got.text
        await asyncio.sleep(0.1)


def rows(owner_url: str, sql: str, **params: Any) -> list[dict[str, Any]]:
    """Owner-role read: evals only, never the app."""
    engine = create_engine(owner_url)
    try:
        with engine.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings()]
    finally:
        engine.dispose()


def claim_snapshot(owner_url: str, user_id: str) -> str:
    out = [
        rows(owner_url, f"SELECT * FROM {t} WHERE owner_user_id = :u ORDER BY id", u=user_id)  # noqa: S608
        for t in CLAIM_TABLES
    ]
    return json.dumps(out, default=str, sort_keys=True)


def claim_row_count(owner_url: str, user_id: str | None = None) -> int:
    where = " WHERE owner_user_id = :u" if user_id else ""
    return sum(
        rows(owner_url, f"SELECT count(*) AS n FROM {t}{where}", u=user_id)[0]["n"]  # noqa: S608
        for t in CLAIM_TABLES
    )


# --- privileges ---------------------------------------------------------------------------------

_VERBS = {
    "SELECT": "SELECT 1 FROM {t} LIMIT 1",
    "INSERT": "INSERT INTO {t} DEFAULT VALUES",
    "UPDATE": "UPDATE {t} SET owner_user_id = owner_user_id WHERE false",
    "DELETE": "DELETE FROM {t} WHERE false",
}


def permitted(engine: Engine, sql: str) -> bool:
    """True unless the privilege itself is refused. Always rolled back.

    A row level security violation also carries 42501, but only after the privilege check passed,
    so it counts as permitted (otherwise a stray INSERT grant would look like a refusal).
    """
    with engine.connect() as conn:
        try:
            conn.execute(text(sql))
        except DBAPIError as exc:
            state = getattr(exc.orig, "sqlstate", None)
            assert state not in {"42703", "42P01"}, f"probe is wrong ({state}): {sql}"
            return state != "42501" or "row-level security" in str(exc.orig)
        finally:
            conn.rollback()
    return True


def measure_claim_privilege(owner_url: str) -> tuple[list[str], int]:
    """(``role:verb:table`` that ran although it must not, number of forbidden probes)."""
    engines = {
        "app": create_engine(derive_app_url(owner_url)),
        "public": create_engine(derive_public_url(owner_url)),
        "worker": create_engine(derive_worker_url(owner_url)),
        "auth": create_engine(derive_auth_url(owner_url)),
    }
    try:
        for table in CLAIM_TABLES:  # positive control: the app role has all four verbs
            for verb, sql in _VERBS.items():
                assert permitted(engines["app"], sql.format(t=table)), f"app lost {verb} {table}"
        leaks: list[str] = []
        probes = 0
        for role in ("public", "worker", "auth"):
            for table in CLAIM_TABLES:
                for verb, sql in _VERBS.items():
                    probes += 1
                    if permitted(engines[role], sql.format(t=table)):
                        leaks.append(f"{role}:{verb}:{table}")
        return leaks, probes
    finally:
        for e in engines.values():
            e.dispose()


def rls_leaks(owner_url: str, engine: Engine, other_user: str) -> list[str]:
    """What the app role can do to claim rows as nobody and as ``other_user`` (rows exist)."""
    assert claim_row_count(owner_url) > 0, "nothing to protect: the probe would prove nothing"
    foreign = rows(
        owner_url,
        "SELECT id, owner_user_id FROM claim_case WHERE owner_user_id <> :u LIMIT 1",
        u=other_user,
    )[0]
    leaks: list[str] = []
    for who in ("", other_user):
        label = "nobody" if not who else "other"
        with engine.connect() as conn:
            conn.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": who})
            for table in CLAIM_TABLES:
                where = "owner_user_id = :o"
                p = {"o": foreign["owner_user_id"]}
                count = text(f"SELECT count(*) FROM {table} WHERE {where}")  # noqa: S608
                if conn.execute(count, p).scalar_one():
                    leaks.append(f"{label}:SELECT:{table}")
                for verb, sql in (
                    ("UPDATE", f"UPDATE {table} SET owner_user_id = owner_user_id WHERE {where}"),  # noqa: S608
                    ("DELETE", f"DELETE FROM {table} WHERE {where}"),  # noqa: S608
                ):
                    if conn.execute(text(sql), p).rowcount:
                        leaks.append(f"{label}:{verb}:{table}")
            try:  # plant a case in the other owner's name
                conn.execute(
                    text(
                        "INSERT INTO claim_case (id, owner_user_id, claim_type, "
                        "policy_document_id, generator_version, catalogue_version, generated_at) "
                        "SELECT 'clm_planted', owner_user_id, claim_type, :doc, 'x', 'x', now() "
                        "FROM (SELECT CAST(:o AS text) AS owner_user_id, "
                        "'cashless' AS claim_type) s"
                    ),
                    {"o": foreign["owner_user_id"], "doc": "doc_missing"},
                )
                leaks.append(f"{label}:INSERT:claim_case")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "42501", "not refused by RLS"
            conn.rollback()
    return leaks


def record_metric(name: str, value: float, **detail: Any) -> None:
    """Merge one measured value into ``.data/claims_db_report.json`` (counts and labels only)."""
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(REPORT_PATH.read_text(encoding="utf-8")) if REPORT_PATH.exists() else {}
    data[name] = {"value": value, **detail}
    REPORT_PATH.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
