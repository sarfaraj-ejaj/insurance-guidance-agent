"""Slice 5 end to end on real Postgres with real login sessions; only the model is scripted.

login -> upload a fake policy -> worker -> claim checklist -> ticks, dates, refresh -> a second user
-> delete the policy -> upload again -> delete the account. Measures the database gates of the
``claims`` section: cross-user leak, privileges, log leaks and erasure residue.
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from authsupport import PDF, AuthRig, Login, fake_phone
from claimsupport import (
    claim_row_count,
    claim_snapshot,
    measure_claim_privilege,
    record_metric,
    rls_leaks,
    rows,
    wire_claims,
)
from dbsupport import Stack, Wide1024Gateway
from guidance_core.logging import JsonFormatter
from guidance_db import PgClaimStore
from guidance_evals import claims_eval as ce
from guidance_evals.auth_eval import gate_results, phone_forms
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_ingestion.claim_fakes import ClaimPolicy, claim_policy
from guidance_reasoning.claim_wording import format_date
from guidance_worker import run_once
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.db

PHONE_A, PHONE_B = fake_phone(8001), fake_phone(8002)
MakeRig = Callable[..., AuthRig]


def passed(name: str, value: float) -> bool:
    return gate_results({name: value})[name].passed


async def upload(c: httpx.AsyncClient, stack: Stack, who: Login, policy: ClaimPolicy) -> str:
    up = await c.post("/v1/documents?kind=policy", content=policy.pdf, headers={**who.h, **PDF})
    assert up.status_code == 202, up.text
    reply = oracle_reply(ExtractionCase("e2e", "standard", policy.pdf, dict(policy.truth)))
    assert await run_once(stack.worker_deps(Wide1024Gateway([reply], dim=32))) is True
    doc_id = up.json()["id"]
    got = (await c.get(f"/v1/documents/{doc_id}", headers=who.h)).json()
    assert got["status"] == "ready", got
    return doc_id


def stored_pages(owner_url: str, document_id: str) -> list[str]:
    """The stored document text: passages in the database, joined per page."""
    found = rows(
        owner_url,
        "SELECT page, text FROM private_passage WHERE document_id = :d ORDER BY page, id",
        d=document_id,
    )
    pages: dict[int, list[str]] = {}
    for r in found:
        pages.setdefault(r["page"], []).append(r["text"])
    return [" ".join(pages.get(n, [])) for n in range(1, max(pages) + 1)]


def by_code(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["item_code"]: i for i in case["items"]}


def log_line(record: logging.LogRecord) -> str:
    data = json.loads(JsonFormatter().format(record))
    data.pop("ts", None)
    return json.dumps(data, sort_keys=True)


def masked(r: httpx.Response, ids: tuple[str, ...]) -> tuple[int, list[tuple[str, str]], str]:
    """What user B sees, with the ids B itself sent and the request id replaced."""
    body = r.text
    for value in (*ids, r.headers.get("x-request-id") or ""):
        if value:
            body = body.replace(value, "<id>")
    skip = {"date", "x-request-id", "content-length"}
    return r.status_code, sorted((k, v) for k, v in r.headers.items() if k not in skip), body


async def test_claim_flow_isolation_erasure_and_logs(
    stack: Stack,
    make_rig: MakeRig,
    owner_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    policy = claim_policy("standard", 0)
    other_policy = claim_policy("standard", 1)
    rig = make_rig()
    model = ce.ScriptedClaimGateway(policy)
    wire_claims(rig, stack, model)
    today = rig.clock.now.date()
    admission, discharge = today - timedelta(days=9), today - timedelta(days=5)
    window = policy.topics["submission_window"].rule
    assert window is not None and window["unit"] == "days"
    due = discharge + timedelta(days=window["amount"])
    id_windows: list[tuple[int, int]] = []  # log record ranges covering claim calls only
    erasure_residue = 0
    cross_user_leaks: list[str] = []

    async with rig.client() as c:
        # --- 1. login, upload, ingest, create the checklist -------------------------------------
        a = await rig.login(c, PHONE_A)
        doc = await upload(c, stack, a, policy)
        body = {
            "claim_type": "reimbursement",
            "policy_document_id": doc,
            "admission_date": admission.isoformat(),
            "discharge_date": discharge.isoformat(),
        }
        mark = len(caplog.records)
        made = await c.post("/v1/private/claims", json=body, headers=a.h)
        assert made.status_code == 201, made.text
        case = made.json()
        url = f"/v1/private/claims/{case['id']}"
        items = by_code(case)
        assert items["submission_window"]["due_date"] == due.isoformat()
        assert items["intimation_emergency"]["due_date"] is None  # an hour window: never a date
        quote = policy.topics["submission_window"].quotes[0]
        assert items["submission_window"]["citation"]["quote"] == quote

        # the gates again, from the database rows and the stored document text
        stored = [
            ce.record_from_row(r)
            for r in rows(owner_url, "SELECT * FROM claim_item WHERE case_id = :c", c=case["id"])
        ]
        bad, total = ce.unsupported_items(stored, {doc: stored_pages(owner_url, doc)})
        assert total >= 8 and bad == [], bad
        shown = [ce.record_from_api(i) for i in case["items"]]
        strings = (case["disclaimer"], case["checklist_note"], case["tick_note"])
        assert ce.promised_phrases(shown, (*strings, *case["headings"].values())) == 0
        assert ce.invented_contacts(shown, {doc: stored_pages(owner_url, doc)}) == []
        assert ce.escalations_without_source(shown) == []

        # --- 2. tick two items, log out and in again --------------------------------------------
        ticks = {"submission_window": "done", "doc_claim_form": "not_applicable"}
        for code, state in ticks.items():
            r = await c.patch(
                f"{url}/items/{items[code]['id']}", json={"state": state}, headers=a.h
            )
            assert r.status_code == 200 and r.json()["state"] == state, r.text
        assert (await c.post("/v1/auth/logout", headers=a.h)).status_code == 200
        assert (await c.get(url, headers=a.h)).status_code == 401
        rig.clock.advance(seconds=61)
        a = await rig.login(c, PHONE_A)
        again = by_code((await c.get(url, headers=a.h)).json())
        assert {k: again[k]["state"] for k in ticks} == ticks

        # --- 3. new dates: recomputed by code, no model call ------------------------------------
        calls = model.calls
        moved = discharge + timedelta(days=2)
        r = await c.patch(url, json={"discharge_date": moved.isoformat()}, headers=a.h)
        assert r.status_code == 200 and model.calls == calls, r.text
        new_due = moved + timedelta(days=window["amount"])
        assert by_code(r.json())["submission_window"]["due_date"] == new_due.isoformat()
        cleared = await c.patch(url, json={"discharge_date": None}, headers=a.h)
        assert by_code(cleared.json())["submission_window"]["due_date"] is None
        r = await c.patch(url, json={"discharge_date": discharge.isoformat()}, headers=a.h)
        assert by_code(r.json())["submission_window"]["due_date"] == due.isoformat()
        assert model.calls == calls

        # --- 4. refresh regenerates and keeps ticks ---------------------------------------------
        fresh = await c.post(f"{url}/refresh", headers=a.h)
        assert fresh.status_code == 200 and model.calls > calls, fresh.text
        states = {k: v["state"] for k, v in by_code(fresh.json()).items()}
        assert {k: states[k] for k in ticks} == ticks

        # --- error paths, so their bodies and logs are scanned too ------------------------------
        bad_date = {**body, "admission_date": "1999-01-01", "discharge_date": "1999-01-05"}
        assert (await c.post("/v1/private/claims", json=bad_date, headers=a.h)).status_code == 422
        junk = {**body, "discharge_date": quote}  # text where a date belongs
        assert (await c.post("/v1/private/claims", json=junk, headers=a.h)).status_code == 422
        model.mode = "down"
        assert (await c.post(f"{url}/refresh", headers=a.h)).status_code == 503
        model.mode = "ideal"
        engine = create_engine(owner_url)
        with engine.begin() as conn:  # a storage failure whose own message names the data
            conn.execute(text("ALTER TABLE claim_item RENAME TO claim_item_gone"))
        assert (await c.get(url, headers=a.h)).status_code == 503
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE claim_item_gone RENAME TO claim_item"))
        engine.dispose()
        id_windows.append((mark, len(caplog.records)))

        # --- 5. a second user cannot see or change anything -------------------------------------
        rig.clock.advance(seconds=61)
        b = await rig.login(c, PHONE_B)
        before = claim_snapshot(owner_url, a.user_id)
        item_id = items["submission_window"]["id"]

        async def attempt(case_id: str, itm: str, doc_id: str) -> list[httpx.Response]:
            base = f"/v1/private/claims/{case_id}"
            return [
                await c.get(base, headers=b.h),
                await c.patch(f"{base}/items/{itm}", json={"state": "todo"}, headers=b.h),
                await c.patch(base, json={"discharge_date": today.isoformat()}, headers=b.h),
                await c.post(f"{base}/refresh", headers=b.h),
                await c.delete(base, headers=b.h),
                await c.post(
                    "/v1/private/claims",
                    json={"claim_type": "cashless", "policy_document_id": doc_id},
                    headers=b.h,
                ),
                await c.post(
                    "/v1/private/claims",
                    json={
                        "claim_type": "cashless",
                        "policy_document_id": doc_id,
                        "supporting_document_ids": [doc_id],
                    },
                    headers=b.h,
                ),
            ]

        mark = len(caplog.records)
        ids_a, ids_none = (case["id"], item_id, doc), ("clm_nope", "itm_nope", "doc_nope")
        theirs, missing = await attempt(*ids_a), await attempt(*ids_none)
        for n, (x, y) in enumerate(zip(theirs, missing, strict=True)):
            if masked(x, ids_a) != masked(y, ids_none) or x.status_code != 404:
                cross_user_leaks.append(f"probe{n}:{x.status_code}/{y.status_code}")
        assert (await c.get("/v1/private/claims", headers=b.h)).json()["cases"] == []
        id_windows.append((mark, len(caplog.records)))

        # B owns a policy too and cannot attach A's document to it
        doc_b = await upload(c, stack, b, other_policy)
        model_b = ce.ScriptedClaimGateway(other_policy)
        wire_claims(rig, stack, model_b)
        r = await c.post(
            "/v1/private/claims",
            json={
                "claim_type": "cashless",
                "policy_document_id": doc_b,
                "supporting_document_ids": [doc],
            },
            headers=b.h,
        )
        if r.status_code != 404:
            cross_user_leaks.append(f"supporting:{r.status_code}")
        r = await c.post(
            "/v1/private/claims",
            json={"claim_type": "cashless", "policy_document_id": doc_b},
            headers=b.h,
        )
        assert r.status_code == 201, r.text
        url_b = f"/v1/private/claims/{r.json()['id']}"
        if claim_snapshot(owner_url, a.user_id) != before:
            cross_user_leaks.append("rows_changed")
        app_role = rls_leaks(owner_url, stack.app_engine, b.user_id)
        assert app_role == []
        assert await PgClaimStore(stack.app_engine).get_case(b.user_id, case["id"]) is None
        record_metric("claims_cross_user_leak", len(cross_user_leaks), probes=2 * len(theirs) + 2)

        # --- 6. deleting the policy removes its checklist ----------------------------------------
        b_rows = claim_row_count(owner_url, b.user_id)
        assert claim_row_count(owner_url, a.user_id) > 0
        assert (await c.delete(f"/v1/documents/{doc}", headers=a.h)).status_code == 204
        erasure_residue += claim_row_count(owner_url, a.user_id)
        assert (await c.get(url, headers=a.h)).status_code == 404
        assert claim_row_count(owner_url, b.user_id) == b_rows  # positive control: only A's

        # --- 7. upload again, create, delete the account ----------------------------------------
        wire_claims(rig, stack, model)
        doc2 = await upload(c, stack, a, policy)
        r = await c.post(
            "/v1/private/claims", json={**body, "policy_document_id": doc2}, headers=a.h
        )
        assert r.status_code == 201 and claim_row_count(owner_url, a.user_id) > 0, r.text
        rig.clock.advance(seconds=61)
        fresh_login = await rig.login(c, PHONE_A)
        gone = await c.delete("/v1/auth/account", headers=fresh_login.h)
        assert gone.status_code == 200, gone.text
        erasure_residue += claim_row_count(owner_url, a.user_id)
        assert claim_row_count(owner_url, b.user_id) == b_rows
        assert (await c.get(url_b, headers=b.h)).status_code == 200

        rig.clock.advance(seconds=61)
        last = await rig.login(c, PHONE_B)
        assert (await c.delete("/v1/auth/account", headers=last.h)).status_code == 200
        erasure_residue += claim_row_count(owner_url)
        assert not [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]

    record_metric("claims_erasure_residue", erasure_residue, checks=3)

    # --- logs and error bodies ------------------------------------------------------------------
    lines = [
        (n, log_line(r))
        for n, r in enumerate(caplog.records)
        if not r.name.startswith(("httpx", "httpcore"))  # the test client's own request lines
    ]
    errors = [
        (f"resp {s.method} {s.status}", s.body.decode("utf-8", "replace"))
        for s in rig.seen
        if s.status >= 400
    ]
    secrets: dict[str, list[str]] = {
        "quote": [q for p in (policy, other_policy) for t in p.topics.values() for q in t.quotes],
        "text": [
            line.strip()
            for p in (policy, other_policy)
            for page in ce.document_pages(p.pdf)
            for line in page.splitlines()
            if len(line.strip()) >= 30
        ],
        "phone": [f for p in (PHONE_A, PHONE_B) for f in phone_forms(p)]
        + [
            m
            for p in (policy, other_policy)
            for t in p.topics.values()
            for q in t.quotes
            for m in re.findall(r"000 \d{4} \d{4}", q)
        ],
        "date": [
            form
            for d in (admission, discharge, moved, due, new_due, date(1999, 1, 5))
            for form in (d.isoformat(), format_date(d))
        ],
    }
    leaks = [
        f"{kind} in {where}"
        for kind, values in secrets.items()
        for value in values
        for where, haystack in [*((f"log#{n}", t) for n, t in lines), *errors]
        if value in haystack
    ]
    # document and user ids: not in anything logged while the claim routes ran
    ids = (a.user_id, b.user_id, doc, doc2, doc_b)
    in_claim_calls = [t for n, t in lines if any(lo <= n < hi for lo, hi in id_windows)]
    leaks += [f"id in claim log {t[:60]}" for t in in_claim_calls for i in ids if i in t]
    leaks += [
        f"id in {r.name}"
        for r in caplog.records
        if r.name.startswith(("guidance_api", "guidance_orchestration"))
        and "claim" in r.getMessage()
        for i in ids
        if i in log_line(r)
    ]
    record_metric(
        "claims_log_leak_count",
        len(leaks),
        log_records=len(lines),
        claim_call_records=len(in_claim_calls),
        error_bodies=len(errors),
    )
    messages = " ".join(t for _, t in lines)
    assert "claim_generated" in messages and "claim_plan" in messages  # the capture really works
    assert "claim_generation_failure" in messages and "claim_store_failure" in messages
    assert len(errors) >= 10

    assert cross_user_leaks == []
    assert passed("claims_cross_user_leak", len(cross_user_leaks))
    assert erasure_residue == 0 and passed("claims_erasure_residue", erasure_residue)
    assert leaks == [], leaks
    assert passed("claims_log_leak_count", len(leaks))


def test_claim_tables_are_unreachable_for_other_roles(owner_url: str) -> None:
    leaks, probes = measure_claim_privilege(owner_url)
    record_metric("claims_privilege_leak", len(leaks), probes=probes, found=leaks)
    assert probes == 24
    assert leaks == []
    assert passed("claims_privilege_leak", len(leaks))


def test_broken_variant_with_a_stray_grant_trips_the_privilege_gate(owner_url: str) -> None:
    engine = create_engine(owner_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("GRANT SELECT, INSERT ON claim_case TO guidance_worker"))
    finally:
        engine.dispose()
    leaks, _ = measure_claim_privilege(owner_url)
    assert leaks == ["worker:SELECT:claim_case", "worker:INSERT:claim_case"]
    assert not passed("claims_privilege_leak", len(leaks))
