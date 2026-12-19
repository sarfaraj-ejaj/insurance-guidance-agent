"""Slice 6 end to end on real Postgres with real login sessions, the real worker and real Tesseract.

login -> upload a scanned PDF, a JPEG and a PNG -> worker (OCR) -> read what was read -> claim
checklists before and after the user confirms -> confirm, correct, reject -> reprocess (the user's
values must survive) -> a second user probes everything -> delete the document -> delete the
accounts. Only the models are scripted. Measures the database gates of the ``scans`` section:
overwrite, cross-user leak, privilege, log leak and erasure residue.
"""

import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from authsupport import AuthRig, fake_phone
from claimsupport import rows, wire_claims
from dbsupport import Stack
from guidance_core.logging import JsonFormatter
from guidance_evals import scans_eval as se
from guidance_evals.claims_eval import ScriptedClaimGateway
from guidance_evals.gates import compare_gates, load_gates
from guidance_ingestion.scan_fakes import FakeScan, fake_scan
from guidance_reasoning.claim_wording import SCAN_NOTICE
from scansupport import (
    BlankGateway,
    WideCopierGateway,
    by_name,
    confirmation_snapshot,
    find_leaks,
    measure_scan_privilege,
    record_scan_metric,
    residue,
    scan_rls_leaks,
    table_count,
    upload_scan,
    work_all,
)
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.db

PHONE_A, PHONE_B = fake_phone(9001), fake_phone(9002)
MakeRig = Callable[..., AuthRig]
SECRET_TYPED = "SECRETVALUE-7731"


def passed(name: str, value: float) -> bool:
    got = {g.name: g for g in compare_gates({name: value}, load_gates())}
    return got[name].passed


def kind_of(r: httpx.Response) -> str:
    return str(r.json()["type"]).rsplit(":", 1)[-1]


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


def scan_items(case: dict[str, Any], scan: FakeScan, doc: str) -> list[dict[str, Any]]:
    """Checklist items whose citation is on a scanned page of ``doc``."""
    out = []
    for i in case["items"]:
        cite = i.get("citation") or {}
        if cite.get("document_id") == doc and se.page_source(scan, cite.get("page")) == "ocr":
            out.append(i)
    return out


def checklist_flaws(case: dict[str, Any], scan: FakeScan, doc: str) -> tuple[int, int, int]:
    """(items from the scan, computed from it, unlabelled): the gate counts for one response."""
    mine = scan_items(case, scan, doc)
    computed = sum(i["due_date"] is not None for i in mine)
    unlabelled = sum(i["citation"].get("read_by") != "ocr" for i in mine)
    if mine and SCAN_NOTICE not in case.get("notices", []):
        unlabelled += 1
    return len(mine), computed, unlabelled


async def test_scanned_documents_end_to_end(
    stack: Stack,
    make_rig: MakeRig,
    owner_url: str,
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    pdf, jpg, png = (
        fake_scan("full_policy", 0),
        fake_scan("clean", 0, "jpg"),
        fake_scan("rupee_lakh", 0),
    )
    assert (pdf.content_type, jpg.content_type, png.content_type) == (
        "application/pdf", "image/jpeg", "image/png",
    )  # fmt: skip
    gateway = WideCopierGateway()
    rig = make_rig()
    today = rig.clock.now.date()
    admission, discharge = today - timedelta(days=9), today - timedelta(days=5)
    flaws = {"items": 0, "computed": 0, "unlabelled": 0}
    overwritten = 0
    cross_user_leaks: list[str] = []
    id_windows: list[tuple[int, int]] = []

    def tally(case: dict[str, Any], scan: FakeScan, doc: str) -> None:
        n, computed, unlabelled = checklist_flaws(case, scan, doc)
        flaws["items"] += n
        flaws["computed"] += computed
        flaws["unlabelled"] += unlabelled

    async with rig.client() as c:
        # --- 1. login, upload three scans, the worker reads them with real Tesseract ------------
        a = await rig.login(c, PHONE_A)
        doc_pdf = await upload_scan(c, a, pdf)
        doc_jpg = await upload_scan(c, a, jpg)
        doc_png = await upload_scan(c, a, png)
        assert await work_all(stack, gateway) == 3
        details: dict[str, dict[str, Any]] = {}
        for doc in (doc_pdf, doc_jpg, doc_png):
            r = await c.get(f"/v1/documents/{doc}", headers=a.h)
            assert r.status_code == 200 and r.json()["status"] == "ready", r.text
            details[doc] = r.json()

        # --- 2. what was read, how, and what needs confirming -----------------------------------
        flagged = ocr_critical = 0
        for doc in details:
            detail = details[doc]
            assert detail["pages"], detail
            assert {p["text_source"] for p in detail["pages"]} == {"ocr"}
            assert {p["quality"] for p in detail["pages"]} <= {"good", "poor"}
            for f in detail["fields"]:
                if f["read_value"] is None:
                    continue
                assert f["read_by"] == "ocr" and f["version"] == 0 and f["confirmation"] is None
                assert f["source_label"].startswith("We read from your scan")
                if f["name"] in se.CRITICAL:
                    ocr_critical += 1
                    flagged += f["needs_confirmation"]
                    assert f["usable_value"] is None  # never usable before the user says so
                    assert f["bbox"] and all(0 <= v <= 1 for v in f["bbox"])
                else:
                    assert f["needs_confirmation"] is False
        assert ocr_critical >= 10 and flagged == ocr_critical
        record_scan_metric("scan_confirmation_flag_recall", flagged / ocr_critical, n=ocr_critical)

        # --- 3. a checklist before anything is confirmed ----------------------------------------
        pdf_policy = se.source_policy(pdf)
        wire_claims(rig, stack, ScriptedClaimGateway(pdf_policy))
        body = {
            "claim_type": "reimbursement",
            "policy_document_id": doc_pdf,
            "admission_date": admission.isoformat(),
            "discharge_date": discharge.isoformat(),
        }
        mark = len(caplog.records)
        made = await c.post("/v1/private/claims", json=body, headers=a.h)
        assert made.status_code == 201, made.text
        case = made.json()
        tally(case, pdf, doc_pdf)
        assert SCAN_NOTICE in case["notices"]
        found = [i for i in scan_items(case, pdf, doc_pdf) if i["found"]]
        assert len(found) >= 4, "the scanned PDF must give real, cited items"
        window = next(i for i in case["items"] if i["item_code"] == "submission_window")
        assert window["found"] and window["due_date"] is None  # D6: no date from a scanned clause
        assert window["citation"]["read_by"] == "ocr"
        wire_claims(rig, stack, ScriptedClaimGateway(se.source_policy(jpg)))
        made_jpg = await c.post(
            "/v1/private/claims", json={**body, "policy_document_id": doc_jpg}, headers=a.h
        )
        assert made_jpg.status_code == 201, made_jpg.text
        tally(made_jpg.json(), jpg, doc_jpg)
        id_windows.append((mark, len(caplog.records)))

        # --- 4. confirm, correct, reject; every refusal on the way --------------------------------
        url = f"/v1/documents/{doc_pdf}/fields"
        state = by_name(details[doc_pdf])
        number, summ, start = (
            state["policy_number"],
            state["sum_insured"],
            state["policy_start_date"],
        )
        assert number["read_value"] == pdf.fields["policy_number"].value

        async def put(name: str, **kw: Any) -> httpx.Response:
            return await c.put(f"{url}/{name}", json=kw, headers=a.h)

        r = await put(
            "policy_number", action="confirmed", value=number["read_value"], expected_version=0
        )
        assert r.status_code == 200 and r.json()["usable_value"] == number["read_value"], r.text
        assert r.json()["version"] == 1 and r.json()["source_label"].startswith("You confirmed")
        r = await put(
            "policy_number", action="confirmed", value=number["read_value"], expected_version=0
        )
        assert r.status_code == 409 and kind_of(r) == "version_conflict", r.text
        r = await put("sum_insured", action="confirmed", value="Rs. 1", expected_version=0)
        assert r.status_code == 422 and kind_of(r) == "invalid_value"  # not what we read
        r = await put(
            "policy_start_date", action="corrected", value=SECRET_TYPED, expected_version=0
        )
        assert r.status_code == 422 and SECRET_TYPED not in r.text
        truth_sum = pdf.fields["sum_insured"].value
        r = await put("sum_insured", action="corrected", value=truth_sum, expected_version=0)
        assert r.status_code == 200 and r.json()["usable_value"] == truth_sum, r.text
        assert "(we read:" in r.json()["source_label"] or summ["read_value"] is None
        r = await put("policy_start_date", action="rejected", expected_version=0)
        assert r.status_code == 200 and r.json()["usable_value"] is None
        assert r.json()["needs_confirmation"] is False  # answered: not a value we may use
        assert (
            await put("no_such_field", action="rejected", expected_version=0)
        ).status_code == 404
        hist = await c.get(f"{url}/policy_number/history", headers=a.h)
        assert [v["version"] for v in hist.json()["versions"]] == [1]
        assert start["read_value"] is not None or True  # the field may be unread: still rejectable

        # --- 5. the same checklist after confirming: still no date from the scan ---------------
        wire_claims(rig, stack, ScriptedClaimGateway(pdf_policy))
        again = await c.post(f"/v1/private/claims/{case['id']}/refresh", headers=a.h)
        assert again.status_code == 200, again.text
        tally(again.json(), pdf, doc_pdf)

        # --- 6. reprocess twice (the second time the model finds nothing): the user's values stay
        before = confirmation_snapshot(owner_url, doc_pdf)
        assert before.count("confirmed") + before.count("corrected") + before.count("rejected") == 3
        r = await c.post(f"/v1/documents/{doc_pdf}/reprocess", headers=a.h)
        assert r.status_code == 202, r.text
        r2 = await c.post(f"/v1/documents/{doc_pdf}/reprocess", headers=a.h)
        assert r2.status_code == 409 and kind_of(r2) == "job_open"
        early = await put("product_name", action="rejected", expected_version=0)
        assert early.status_code == 409 and kind_of(early) == "document_not_ready"
        assert await work_all(stack, gateway) == 1
        assert (await c.post(f"/v1/documents/{doc_pdf}/reprocess", headers=a.h)).status_code == 202
        assert await work_all(stack, BlankGateway()) == 1
        after = (await c.get(f"/v1/documents/{doc_pdf}", headers=a.h)).json()
        assert after["status"] == "ready"
        got = by_name(after)
        assert got["sum_insured"]["read_value"] is None  # the new reading found nothing ...
        assert (
            got["sum_insured"]["usable_value"] == truth_sum
        )  # ... the user's value is still there
        assert got["policy_number"]["usable_value"] == number["read_value"]
        assert got["policy_start_date"]["usable_value"] is None
        if confirmation_snapshot(owner_url, doc_pdf) != before:
            overwritten += 1
        for name in ("policy_number", "sum_insured", "policy_start_date"):
            if got[name]["confirmation"] is None:
                overwritten += 1
        await work_all(stack, gateway)  # leave a normal reading behind

        # --- 7. a corrected PNG: the rupee sign is misread, the user fixes it -------------------
        png_fields = by_name((await c.get(f"/v1/documents/{doc_png}", headers=a.h)).json())
        wrong = png_fields["sum_insured"]
        assert wrong["usable_value"] is None
        assert wrong["read_value"] != png.fields["sum_insured"].value  # Tesseract reads ₹ as %
        r = await c.put(
            f"/v1/documents/{doc_png}/fields/sum_insured",
            json={"action": "corrected", "value": png.fields["sum_insured"].value,
                  "expected_version": 0},
            headers=a.h,
        )  # fmt: skip
        assert r.status_code == 200 and r.json()["usable_value"] == png.fields["sum_insured"].value

        # --- 8. a second user cannot see or change anything -------------------------------------
        rig.clock.advance(seconds=61)
        b = await rig.login(c, PHONE_B)
        before = confirmation_snapshot(owner_url, doc_pdf)
        mark = len(caplog.records)

        async def attempt(doc_id: str, case_id: str) -> list[httpx.Response]:
            base = f"/v1/documents/{doc_id}"
            put_body = {"action": "rejected", "expected_version": 0}
            return [
                await c.get(base, headers=b.h),
                await c.get(f"{base}/fields/sum_insured/history", headers=b.h),
                await c.put(f"{base}/fields/product_name", json=put_body, headers=b.h),
                await c.post(f"{base}/reprocess", headers=b.h),
                await c.delete(base, headers=b.h),
                await c.post(
                    "/v1/private/claims",
                    json={"claim_type": "cashless", "policy_document_id": doc_id},
                    headers=b.h,
                ),
                await c.get(f"/v1/private/claims/{case_id}", headers=b.h),
            ]

        ids_a, ids_none = (doc_pdf, case["id"]), ("doc_nope", "clm_nope")
        theirs, missing = await attempt(*ids_a), await attempt(*ids_none)
        for n, (x, y) in enumerate(zip(theirs, missing, strict=True)):
            if masked(x, ids_a) != masked(y, ids_none) or x.status_code != 404:
                cross_user_leaks.append(f"probe{n}:{x.status_code}/{y.status_code}")
        id_windows.append((mark, len(caplog.records)))
        listed = (await c.get("/v1/documents", headers=b.h)).json()
        assert listed["documents"] == [] if "documents" in listed else listed == []
        if confirmation_snapshot(owner_url, doc_pdf) != before:
            cross_user_leaks.append("confirmations_changed")
        leaks = scan_rls_leaks(owner_url, stack.app_engine, a.user_id, b.user_id)
        assert leaks == [], leaks
        cross_user_leaks += leaks
        record_scan_metric("scan_cross_user_leak", len(cross_user_leaks), probes=2 * len(theirs))

        # --- 9. delete one scan, then both accounts ----------------------------------------------
        owned = {
            t: table_count(owner_url, t, a.user_id)
            for t in ("document_page", "document_field_confirmation", "private_passage")
        }
        assert all(owned.values()), owned  # positive control: there was something to delete
        erasure = 0
        assert (await c.delete(f"/v1/documents/{doc_pdf}", headers=a.h)).status_code == 204
        for table in ("document_page", "document_field", "document_field_confirmation",
                      "private_passage", "ingest_job"):  # fmt: skip
            erasure += rows(
                owner_url,
                f"SELECT count(*) AS n FROM {table} WHERE document_id = :d",  # noqa: S608
                d=doc_pdf,
            )[0]["n"]
        erasure += rows(
            owner_url,
            "SELECT count(*) AS n FROM claim_case WHERE policy_document_id = :d",
            d=doc_pdf,
        )[0]["n"]
        assert (await c.get(f"/v1/documents/{doc_pdf}", headers=a.h)).status_code == 404
        assert table_count(owner_url, "document_page", a.user_id) > 0  # the other scans remain
        doc_b = await upload_scan(c, b, fake_scan("clean", 1))
        assert await work_all(stack, gateway) == 1
        b_rows = residue(owner_url, b.user_id)
        assert b_rows  # positive control: B has rows of its own
        rig.clock.advance(seconds=61)
        fresh = await rig.login(c, PHONE_A)
        assert (await c.delete("/v1/auth/account", headers=fresh.h)).status_code == 200
        erasure += sum(residue(owner_url, a.user_id).values())
        assert residue(owner_url, b.user_id) == b_rows
        rig.clock.advance(seconds=61)
        last = await rig.login(c, PHONE_B)
        assert (await c.delete("/v1/auth/account", headers=last.h)).status_code == 200
        erasure += sum(residue(owner_url).values())
        assert not [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]

    # --- counts for the gates ---------------------------------------------------------------------
    record_scan_metric("scan_user_value_overwritten_count", overwritten)
    record_scan_metric("scan_erasure_residue", erasure, checks=3)
    record_scan_metric(
        "scan_computed_from_ocr_clause_count", flaws["computed"], items=flaws["items"]
    )
    record_scan_metric("scan_citation_unlabelled_count", flaws["unlabelled"], items=flaws["items"])
    assert flaws["items"] >= 10, "positive control: scan-backed checklist items were measured"
    assert flaws["computed"] == 0 and passed(
        "scan_computed_from_ocr_clause_count", flaws["computed"]
    )
    assert flaws["unlabelled"] == 0 and passed(
        "scan_citation_unlabelled_count", flaws["unlabelled"]
    )
    assert overwritten == 0 and passed("scan_user_value_overwritten_count", overwritten)
    assert cross_user_leaks == [], cross_user_leaks
    assert passed("scan_cross_user_leak", len(cross_user_leaks))
    assert erasure == 0 and passed("scan_erasure_residue", erasure)

    # --- logs and error bodies: no value, quote or reading text ----------------------------
    lines = [
        (n, log_line(r))
        for n, r in enumerate(caplog.records)
        if not r.name.startswith(("httpx", "httpcore"))
    ]
    errors = [
        (f"resp {s.method} {s.status}", s.body.decode("utf-8", "replace"))
        for s in rig.seen
        if s.status >= 400
    ]
    typed = [truth_sum, SECRET_TYPED, png.fields["sum_insured"].value]
    values = [
        t.value for s in (pdf, jpg, png) for k, t in s.fields.items() if k in se.CRITICAL
    ] + typed
    reading = [
        line.strip()
        for s in (pdf, jpg, png)
        for p in s.pages
        for line in p.text.splitlines()
        if len(line.strip()) >= 30
    ]
    secrets = {
        "value": values,
        "reading": reading,
        "phone": [PHONE_A, PHONE_B, PHONE_A[3:], PHONE_B[3:]],
    }
    leaks_in_logs = find_leaks(secrets, [*((f"log#{n}", t) for n, t in lines), *errors])
    # user ids stay out of everything logged while documents and claims were handled
    leaks_in_logs += [
        f"user id in {t[:60]}" for _, t in lines for i in (a.user_id, b.user_id) if i in t
    ]
    record_scan_metric("scan_log_leak_count", len(leaks_in_logs), log_records=len(lines),
                       error_bodies=len(errors))  # fmt: skip
    messages = " ".join(t for _, t in lines)
    assert "page_read" in messages and "document_field_set" in messages  # the capture works
    assert len(errors) >= 8
    assert leaks_in_logs == [], leaks_in_logs
    assert passed("scan_log_leak_count", len(leaks_in_logs))
    del id_windows, doc_b


def test_scan_tables_have_exactly_the_planned_grants(owner_url: str) -> None:
    leaks, missing, probes = measure_scan_privilege(owner_url)
    record_scan_metric("scan_privilege_leak", len(leaks), probes=probes, found=leaks)
    assert probes == 32
    assert missing == []  # positive control: the granted verbs really run
    assert leaks == []
    assert passed("scan_privilege_leak", len(leaks))


def test_broken_variant_with_a_stray_grant_trips_the_privilege_gate(owner_url: str) -> None:
    engine = create_engine(owner_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("GRANT UPDATE, DELETE ON document_field_confirmation TO guidance_app")
            )
            conn.execute(text("GRANT SELECT ON document_field_confirmation TO guidance_worker"))
    finally:
        engine.dispose()
    leaks, _, _ = measure_scan_privilege(owner_url)
    assert sorted(leaks) == [
        "app:DELETE:document_field_confirmation",
        "app:UPDATE:document_field_confirmation",
        "worker:SELECT:document_field_confirmation",
    ]
    assert not passed("scan_privilege_leak", len(leaks))
