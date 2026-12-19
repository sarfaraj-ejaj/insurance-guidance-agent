"""Scanned documents (Slice 6): field states, confirmations, history, reprocess. Fake data only."""

import asyncio
import io
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from auth_helpers import stub_app
from guidance_api.documents import DocumentDeps, get_document_deps
from test_documents_routes import H_B, FakeBlobs, FakeQueue, FakeStore, H, client, tiny_pdf, upload

MISSING = "0" * 32
READINGS = {
    "policy_number": "FAKE/SCAN-0001",
    "insured_name": "Asha Example",
    "product_name": "Demo Health Plan",
    "policy_start_date": "01/04/2026",
    "policy_end_date": "31/03/2027",
    "sum_insured": "Rs. 5,00,000",
}


def reading(name: str, value: str | None, read_by: str = "ocr") -> dict[str, Any]:
    return {
        "name": name,
        "value": value,
        "page": 1 if value else None,
        "quote": f"{name}: {value}" if value else None,
        "text_source": read_by,
        "confidence": 91.0 if read_by == "ocr" and value else None,
        "bbox": [0.1, 0.2, 0.3, 0.4] if read_by == "ocr" and value else None,
    }


@pytest.fixture
def env() -> SimpleNamespace:
    store = FakeStore()
    return SimpleNamespace(store=store, queue=FakeQueue(store), blobs=FakeBlobs())


@pytest.fixture
def app(env: SimpleNamespace):
    a = stub_app()
    deps = DocumentDeps(env.store, env.queue, env.blobs)
    a.dependency_overrides[get_document_deps] = lambda: deps
    return a


async def scanned(
    c: httpx.AsyncClient, env: SimpleNamespace, *, read_by: str = "ocr", status: str = "ready"
) -> str:
    doc_id: str = (await upload(c, tiny_pdf())).json()["id"]
    env.store.rows[doc_id]["status"] = status
    env.store.fields[doc_id] = [reading(n, v, read_by) for n, v in READINGS.items()]
    env.store.pages[doc_id] = [
        {
            "page": 1,
            "text_source": read_by,
            "quality": "poor",
            "confidence": 70.0,
            "reasons": ["blurry"],
            "engine": "tesseract 5.5.0 eng",
        }
    ]
    env.queue.jobs.clear()
    return doc_id


async def put(c, doc_id: str, name: str, action: str, value: str | None = None, v: int = 0, h=H):
    body: dict[str, Any] = {"action": action, "expected_version": v}
    if value is not None:
        body["value"] = value
    return await c.put(f"/v1/documents/{doc_id}/fields/{name}", json=body, headers=h)


def kind_of(r: httpx.Response) -> str:
    return str(r.json()["type"]).rsplit(":", 1)[-1]


def by_name(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in body["fields"]}


async def test_get_shows_scan_readings_as_unconfirmed(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        body = (await c.get(f"/v1/documents/{doc_id}", headers=H)).json()
    assert body["pages"] == [
        {"page": 1, "text_source": "ocr", "quality": "poor", "reasons": ["blurry"]}
    ]
    f = by_name(body)["sum_insured"]
    assert f["value"] == f["read_value"] == "Rs. 5,00,000"
    assert f["read_by"] == "ocr" and f["confidence"] == 91.0 and f["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert f["needs_confirmation"] is True and f["usable_value"] is None
    assert f["confirmation"] is None and f["version"] == 0
    assert f["source_label"] == "We read from your scan: Rs. 5,00,000 (please confirm)"
    product = by_name(body)["product_name"]
    assert product["needs_confirmation"] is False and product["usable_value"] is None
    assert "not confirmed" in product["source_label"]


async def test_text_layer_reading_is_usable(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env, read_by="text_layer")
        body = (await c.get(f"/v1/documents/{doc_id}", headers=H)).json()
    f = by_name(body)["sum_insured"]
    assert f["usable_value"] == "Rs. 5,00,000" and f["needs_confirmation"] is False
    assert f["source_label"] == "The document says: Rs. 5,00,000"


async def test_pages_and_fields_hidden_until_finished(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env, status="processing")
        r = await c.get(f"/v1/documents/{doc_id}", headers=H)
    assert r.json()["fields"] == [] and r.json()["pages"] == []
    assert "Asha" not in r.text


async def test_confirm_then_correct_keeps_history(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        r = await put(c, doc_id, "insured_name", "confirmed", " Asha   Example ")
        assert r.status_code == 200
        f = r.json()
        assert f["version"] == 1 and f["usable_value"] == "Asha Example"
        assert f["source_label"] == "You confirmed: Asha Example"
        assert f["confirmation"]["action"] == "confirmed" and f["needs_confirmation"] is False

        r = await put(c, doc_id, "insured_name", "corrected", "Asha Sample", v=1)
        assert r.status_code == 200
        f = r.json()
        assert f["version"] == 2 and f["usable_value"] == "Asha Sample"
        assert f["read_value"] == "Asha Example"  # the machine reading is never edited
        assert f["source_label"] == ("You corrected this to: Asha Sample (we read: Asha Example)")

        r = await put(c, doc_id, "insured_name", "rejected", v=2)
        assert r.status_code == 200 and r.json()["usable_value"] is None
        assert r.json()["version"] == 3

        h = (await c.get(f"/v1/documents/{doc_id}/fields/insured_name/history", headers=H)).json()
    assert h["name"] == "insured_name"
    assert [v["version"] for v in h["versions"]] == [3, 2, 1]
    assert [v["action"] for v in h["versions"]] == ["rejected", "corrected", "confirmed"]
    assert h["versions"][0]["value"] is None and h["versions"][1]["read_value"] == "Asha Example"


async def test_stale_version_is_409(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        assert (await put(c, doc_id, "insured_name", "confirmed", "Asha Example")).is_success
        r = await put(c, doc_id, "insured_name", "corrected", "Other Name", v=0)
        r2 = await put(c, doc_id, "policy_number", "confirmed", READINGS["policy_number"], v=4)
    assert r.status_code == r2.status_code == 409
    assert kind_of(r) == kind_of(r2) == "version_conflict"
    assert len(env.store.history[doc_id]) == 1


async def test_race_lost_inside_the_store_is_409(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        env.store.conflict_on_write = True
        r = await put(c, doc_id, "insured_name", "confirmed", "Asha Example")
    assert r.status_code == 409 and kind_of(r) == "version_conflict"


@pytest.mark.parametrize("status", ["queued", "processing", "failed", "needs_review"])
async def test_put_needs_a_ready_document(app, env, status) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env, status=status)
        r = await put(c, doc_id, "insured_name", "confirmed", "Asha Example")
    assert r.status_code == 409 and kind_of(r) == "document_not_ready"
    assert not env.store.history


@pytest.mark.parametrize(
    ("name", "action", "value"),
    [
        ("insured_name", "confirmed", "Someone Else"),  # not the reading
        ("insured_name", "confirmed", "asha example"),
        ("insured_name", "confirmed", None),
        ("insured_name", "corrected", None),
        ("insured_name", "corrected", "   "),
        ("insured_name", "rejected", "Asha Example"),
        ("insured_name", "corrected", "A" * 201),
        ("insured_name", "corrected", "Bad\x00Name"),
        ("insured_name", "corrected", "Bad‮Name"),
        ("insured_name", "corrected", "Two\nLines"),
        ("insured_name", "corrected", "12345"),
        ("policy_start_date", "corrected", "31/02/2026"),
        ("policy_end_date", "corrected", "next April"),
        ("sum_insured", "corrected", "five lakh rupees"),
        ("sum_insured", "corrected", "Rs. 5,OO,OOO"),
        ("policy_number", "corrected", "NO DIGITS"),
        ("policy_number", "corrected", "1" * 65),
        ("policy_number", "corrected", "<script>1"),
    ],
)
async def test_bad_values_are_422_and_not_echoed(app, env, name, action, value) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        r = await put(c, doc_id, name, action, value)
    assert r.status_code == 422 and kind_of(r) == "invalid_value"
    if value and value.strip():
        assert value not in r.text
    assert not env.store.history


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("insured_name", "Ravi D'Souza-Example, Jr."),
        ("insured_name", "आशा उदाहरण"),
        ("policy_start_date", "1 April 2026"),
        ("sum_insured", "₹ 7.5 lakh"),
        ("policy_number", "OG-26/1234/8401 (R1)"),
        ("product_name", "Demo Plan 2.0"),
    ],
)
async def test_good_corrections_are_accepted(app, env, name, value) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        r = await put(c, doc_id, name, "corrected", value)
    assert r.status_code == 200 and r.json()["usable_value"] == value


async def test_cannot_confirm_a_missing_reading_but_can_supply_it(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        env.store.fields[doc_id] = [reading("insured_name", None)]
        r = await put(c, doc_id, "insured_name", "confirmed", "Asha Example")
        assert r.status_code == 422
        r = await put(c, doc_id, "insured_name", "corrected", "Asha Example")
        assert r.status_code == 200
        assert r.json()["source_label"] == "You entered: Asha Example"
        r = await put(c, doc_id, "sum_insured", "corrected", "500000")  # no row at all
        assert r.status_code == 200 and r.json()["read_value"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"action": "confirmed", "value": "SECRET-VALUE"},
        {"action": "approve", "value": "SECRET-VALUE", "expected_version": 0},
        {"action": "corrected", "value": "SECRET-VALUE", "expected_version": -1},
        {"action": "corrected", "value": "SECRET-VALUE", "expected_version": 0, "x": 1},
        {"action": "corrected", "value": ["SECRET-VALUE"], "expected_version": 0},
    ],
)
async def test_malformed_bodies_never_echo(app, env, body) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        r = await c.put(f"/v1/documents/{doc_id}/fields/insured_name", json=body, headers=H)
    assert r.status_code == 422 and "SECRET-VALUE" not in r.text


async def test_other_users_and_unknown_fields_are_the_same_404(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        calls = []
        for target, h in ((doc_id, H_B), (MISSING, H_B), ("bad id!", H)):
            calls.append(await put(c, target, "insured_name", "confirmed", "Asha Example", h=h))
            calls.append(
                await c.get(f"/v1/documents/{target}/fields/insured_name/history", headers=h)
            )
            calls.append(await c.post(f"/v1/documents/{target}/reprocess", headers=h))
        unknown = [
            await put(c, doc_id, "nope", "corrected", "x1"),
            await c.get(f"/v1/documents/{doc_id}/fields/nope/history", headers=H),
        ]
    shapes = {
        (r.status_code, r.json()["type"], r.json()["title"], r.json()["detail"]) for r in calls
    }
    assert len(shapes) == 1 and calls[0].status_code == 404
    assert all(r.status_code == 404 for r in unknown)
    assert not env.store.history and not env.queue.jobs
    assert env.store.rows[doc_id]["status"] == "ready"


@pytest.mark.parametrize("status", ["ready", "needs_review", "failed"])
async def test_reprocess_queues_one_job(app, env, status) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env, status=status)
        r = await c.post(f"/v1/documents/{doc_id}/reprocess", headers=H)
        assert r.status_code == 202 and r.json() == {"id": doc_id, "status": "queued"}
        assert env.store.rows[doc_id]["status"] == "queued"
        assert env.store.rows[doc_id]["error_code"] is None
        r = await c.post(f"/v1/documents/{doc_id}/reprocess", headers=H)
    assert r.status_code == 409 and kind_of(r) == "job_open"
    assert env.queue.jobs == [("user-a", doc_id)]


async def test_concurrent_reprocess_queues_once(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        rs = await asyncio.gather(
            *(c.post(f"/v1/documents/{doc_id}/reprocess", headers=H) for _ in range(5))
        )
    assert sorted(r.status_code for r in rs) == [202, 409, 409, 409, 409]
    assert len(env.queue.jobs) == 1


async def test_reprocess_restores_status_when_enqueue_fails(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env, status="needs_review")
        env.store.rows[doc_id]["error_code"] = "ocr_not_supported"
        env.queue.fail = True
        r = await c.post(f"/v1/documents/{doc_id}/reprocess", headers=H)
    assert r.status_code == 503 and "boom" not in r.text
    row = env.store.rows[doc_id]
    assert (row["status"], row["error_code"]) == ("needs_review", "ocr_not_supported")


async def test_reprocess_keeps_the_users_confirmations(app, env) -> None:
    async with client(app) as c:
        doc_id = await scanned(c, env)
        await put(c, doc_id, "insured_name", "corrected", "Asha Sample")
        assert (await c.post(f"/v1/documents/{doc_id}/reprocess", headers=H)).status_code == 202
    assert len(env.store.history[doc_id]) == 1


async def test_no_values_in_logs(app, env, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        async with client(app) as c:
            doc_id = await scanned(c, env)
            await c.get(f"/v1/documents/{doc_id}", headers=H)
            await put(c, doc_id, "insured_name", "corrected", "Zebulon Sample")
            await put(c, doc_id, "insured_name", "confirmed", "Quentin Sample", v=1)
            await c.post(f"/v1/documents/{doc_id}/reprocess", headers=H)
    for secret in ("Zebulon", "Quentin", "Asha", "5,00,000", "FAKE/SCAN"):
        assert secret not in caplog.text


def image(fmt: str) -> bytes:
    """Smallest headers that pass the upload checks (no pixels are decoded by the API)."""
    if fmt == "png":
        ihdr = (13).to_bytes(4, "big") + b"IHDR" + (1200).to_bytes(4, "big") * 2
        return b"\x89PNG\r\n\x1a\n" + ihdr + b"\x08\x02\x00\x00\x00" + b"\x00" * 4
    sof = b"\xff\xc0" + (11).to_bytes(2, "big") + b"\x08" + (1200).to_bytes(2, "big") * 2
    return b"\xff\xd8" + sof + b"\x01\x01\x11\x00\xff\xd9"


@pytest.mark.parametrize(
    ("data", "content_type", "stored"),
    [
        (image("png"), "image/png", "image/png"),
        (image("jpg"), "image/jpeg", "image/jpeg"),
        (image("jpg"), "image/jpg", "image/jpeg"),
    ],
)
async def test_photo_uploads_are_accepted(app, env, data, content_type, stored) -> None:
    async with client(app) as c:
        r = await upload(c, data, {**H, "Content-Type": content_type})
    assert r.status_code == 202
    row = env.store.rows[r.json()["id"]]
    assert row["content_type"] == stored and row["page_count"] == 1


@pytest.mark.parametrize(
    "data", [b"II*\x00" + b"\x00" * 40, b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40]
)
async def test_other_image_formats_are_rejected(app, env, data) -> None:
    async with client(app) as c:
        r = await upload(c, io.BytesIO(data).getvalue(), {**H, "Content-Type": "image/heic"})
    assert r.status_code == 422 and not env.blobs.data
