"""Claim routes with an in-memory store and a fake generator (no database, no model)."""

import asyncio
import logging
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from auth_helpers import FakeAuthStore, make_settings
from guidance_api import claims
from guidance_api.claim_wiring import ClaimRuntime
from guidance_api.claims import get_claim_runtime
from guidance_api.private_app import create_private_app
from guidance_auth import InMemoryOtpSender
from guidance_db import ClaimLimitExceeded
from guidance_domain import (
    Basis,
    ChecklistItem,
    Citation,
    ClaimStatus,
    ClaimType,
    ItemCategory,
    SourceType,
)
from guidance_orchestration.claims import ClaimCounts, ClaimPlanResult
from guidance_reasoning import ClaimDates, compute_due_date
from guidance_reasoning.claim_deadlines import DeadlineRule
from guidance_reasoning.claim_wording import (
    ALL_TEMPLATES,
    DISCLAIMER,
    SCAN_NOTICE,
    UNREADABLE_PAGES_NOTICE,
)

H_A = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
QUOTE = "Claims must be submitted within thirty days of discharge from hospital."
RULE = {"amount": 30, "unit": "days", "relation": "after", "anchor": "discharge"}
BAD_WORDS = ("approv", "accept", "payable", "paid", "eligib", "settle", "reject", "entitl")


class FakeDocs:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.pages: dict[str, list[dict[str, Any]]] = {}

    def add(
        self, user: str, doc_id: str, *, kind: str = "policy", status: str = "ready", n: int = 1
    ) -> None:
        self.rows[doc_id] = {
            "id": doc_id, "owner_user_id": user, "kind": kind, "status": status,
            "sha256": "ab" * 32, "created_at": datetime(2026, 12, n, tzinfo=UTC),
        }  # fmt: skip

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        r = self.rows.get(doc_id)
        return dict(r) if r and r["owner_user_id"] == user_id else None

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return self.pages.get(doc_id, []) if await self.get(user_id, doc_id) else []

    async def list(self, user_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows.values() if r["owner_user_id"] == user_id]


class FakeClaimStore:
    """Same signatures and behaviour as PgClaimStore, per user, in memory."""

    def __init__(self) -> None:
        self.cases: dict[str, dict[str, Any]] = {}
        self.fail = False
        self.newer = 0
        self.progress_log: list[tuple[int, int]] = []
        self.status_log: list[str] = []

    def _own(self, user_id: str, case_id: str) -> dict[str, Any] | None:
        c = self.cases.get(case_id)
        return c if c and c["owner_user_id"] == user_id else None

    @staticmethod
    def _check(items: Sequence[Mapping[str, Any]]) -> None:
        """The claim_item CHECKs that matter for policy_says rows."""
        for it in items:
            if it.get("basis") == "policy_says":
                assert it.get("quote") and it.get("document_id"), it["item_code"]
            if it.get("due_date") is not None:
                assert it.get("basis") == "policy_says"
            if not it["found"]:
                assert it.get("quote") is None and it.get("document_id") is None

    def _boom(self) -> None:
        if self.fail:
            raise RuntimeError("password hunter2 secret quote")

    async def count_open(self, user_id: str) -> int:
        self._boom()
        return sum(1 for c in self.cases.values() if c["owner_user_id"] == user_id)

    async def set_progress(
        self, user_id: str, case_id: str, done: int, total: int
    ) -> dict[str, Any] | None:
        c = self._own(user_id, case_id)
        if c is None:
            return None
        self.progress_log.append((done, total))
        c["progress"] = {"done": done, "total": total}
        return _copy(c)

    async def set_status(self, user_id: str, case_id: str, status: str) -> dict[str, Any] | None:
        c = self._own(user_id, case_id)
        if c is None:
            return None
        self.status_log.append(status)
        c["status"] = status
        return _copy(c)

    async def create_case(
        self, user_id: str, case: Mapping[str, Any], items: Sequence[Mapping[str, Any]],
        *, max_open: int | None = None, status: str = "ready",
    ) -> dict[str, Any]:  # fmt: skip
        self._boom()
        if (
            max_open is not None
            and sum(1 for c in self.cases.values() if c["owner_user_id"] == user_id) >= max_open
        ):
            raise ClaimLimitExceeded
        row = {**case, "id": f"clm_{uuid.uuid4().hex}", "owner_user_id": user_id}
        row["status"], row["progress"] = status, None
        row.setdefault("generated_at", NOW)
        row["items"] = [
            {**it, "id": f"itm_{uuid.uuid4().hex}", "position": n, "done_at": None}
            for n, it in enumerate(items)
        ]
        self.cases[row["id"]] = row
        return _copy(row)

    async def get_case(self, user_id: str, case_id: str) -> dict[str, Any] | None:
        self._boom()
        c = self._own(user_id, case_id)
        return _copy(c) if c else None

    async def list_cases(self, user_id: str) -> list[dict[str, Any]]:
        self._boom()
        out = []
        for c in self.cases.values():
            if c["owner_user_id"] != user_id:
                continue
            counts = dict.fromkeys(("todo", "done", "not_applicable"), 0)
            for it in c["items"]:
                counts[it["state"]] += 1
            out.append({k: v for k, v in c.items() if k != "items"} | {"counts": counts})
        return out

    async def set_item_state(
        self, user_id: str, case_id: str, item_id: str, state: str, now: datetime
    ) -> dict[str, Any] | None:
        self._boom()
        c = self._own(user_id, case_id)
        for it in c["items"] if c else []:
            if it["id"] == item_id:
                it["state"], it["done_at"] = state, now if state == "done" else None
                return dict(it)
        return None

    async def update_dates(
        self, user_id: str, case_id: str, dates: Mapping[str, date | None],
        due_dates: Mapping[str, date | None],
    ) -> dict[str, Any] | None:  # fmt: skip
        c = self._own(user_id, case_id)
        if c is None:
            return None
        for k in ("admission_date", "discharge_date", "event_date"):
            c[k] = dates.get(k)
        for it in c["items"]:
            if it["item_code"] in due_dates:
                it["due_date"] = due_dates[it["item_code"]]
        return _copy(c)

    async def replace_items(
        self, user_id: str, case_id: str, items: Sequence[Mapping[str, Any]], keep_state: bool,
        *, case_updates: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:  # fmt: skip
        self._check(items)
        self._check(items)
        c = self._own(user_id, case_id)
        if c is None:
            return None
        old = {i["item_code"]: i for i in c["items"]}
        c["items"] = [
            {**it, "id": f"itm_{uuid.uuid4().hex}", "position": n, "done_at": None,
             "state": old[it["item_code"]]["state"] if keep_state and it["item_code"] in old
             else it["state"]}
            for n, it in enumerate(items)
        ]  # fmt: skip
        c.update(case_updates or {})
        return _copy(c)

    async def delete_case(self, user_id: str, case_id: str) -> bool:
        if self._own(user_id, case_id) is None:
            return False
        del self.cases[case_id]
        return True

    async def newer_documents(self, user_id: str, case_id: str) -> int:
        return self.newer


def _copy(c: dict[str, Any]) -> dict[str, Any]:
    return {**c, "items": [dict(i) for i in c["items"]]}


def plan_items(dates: ClaimDates) -> list[ChecklistItem]:
    rule = DeadlineRule.model_validate(RULE)
    due = compute_due_date(
        rule, admission=dates.admission, discharge=dates.discharge, event=dates.event
    )
    return [
        ChecklistItem(
            item_code="submission_window", category=ItemCategory.deadline, found=True,
            label_code="submission_window", basis=Basis.policy_says, rule=RULE, due_date=due,
            citation=Citation(
                id="c1", source_type=SourceType.user_policy, document_id="pol-a", page=7,
                quote=QUOTE,
            ),
        ),
        ChecklistItem(
            item_code="intimation_planned", category=ItemCategory.deadline, found=False,
            label_code="intimation_planned",
        ),
        ChecklistItem(
            item_code="doc_claim_form", category=ItemCategory.document, found=True,
            label_code="doc_claim_form", basis=Basis.policy_says,
            citation=Citation(
                id="c2", source_type=SourceType.user_policy, document_id="pol-a", page=8,
                quote="A duly filled claim form must accompany the claim.",
            ),
        ),
        ChecklistItem(
            item_code="general_doc_id_proof", category=ItemCategory.general, found=True,
            label_code="doc_id_proof", basis=Basis.general_information,
            citation=Citation(
                id="g1", source_type=SourceType.public_info, version="kb-1", passage_id="kb-9",
                quote="Identity proof is often asked for.",
            ),
        ),
    ]  # fmt: skip


class Rig:
    def __init__(self) -> None:
        self.store = FakeClaimStore()
        self.docs = FakeDocs()
        self.calls: list[tuple[str, ClaimType, list[str], ClaimDates]] = []
        self.fail_generate = False
        self.extra_items: list[ChecklistItem] = []
        self.active = 0
        self.max_active = 0
        self.delay = 0.0
        self.steps: list[tuple[int, int]] = [(1, 2), (2, 2)]  # reported through on_progress
        self.hold: asyncio.Event | None = None  # when set, generation waits for it
        self.error: Exception | None = None  # raised by generate, after the progress steps
        self.hashes: list[Mapping[str, str] | None] = []
        self.docs.add("user-a", "pol-a", n=2)
        self.docs.add("user-a", "sup-a", kind="schedule", n=3)
        self.docs.add("user-b", "pol-b")
        self.docs.add("user-a", "scan-a", status="needs_review", n=4)
        self.docs.add("user-a", "bill-a", kind="bill", n=5)
        rt = self.rt = ClaimRuntime(self.store, self.docs, self.generate)
        self.app = create_private_app(
            settings=make_settings(allow_stub_identity=True),
            auth_store=FakeAuthStore(),
            sender=InMemoryOtpSender(),
            clock=lambda: NOW,
        )
        self.app.dependency_overrides[get_claim_runtime] = lambda: rt

    async def generate(
        self,
        user_id: str,
        claim_type: ClaimType,
        document_ids: list[str],
        dates: ClaimDates,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        document_hashes: Mapping[str, str] | None = None,
    ) -> ClaimPlanResult:
        self.calls.append((user_id, claim_type, list(document_ids), dates))
        self.hashes.append(document_hashes)
        if self.fail_generate:
            raise RuntimeError("model said hunter2")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            for done, total in self.steps:
                if on_progress is not None:
                    on_progress(done, total)
                await asyncio.sleep(0)
            if self.hold is not None:
                await self.hold.wait()
            await asyncio.sleep(self.delay)
            if self.error is not None:
                raise self.error
        finally:
            self.active -= 1
        return ClaimPlanResult(
            [*plan_items(dates), *self.extra_items],
            ClaimCounts(0, 0, 0, 0, 0),
            {},
            NOW,
            generator_version="gen-test",
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")

    async def settle(self) -> None:
        """Wait for every background generation to end."""
        while self.rt.tasks:
            await asyncio.gather(*list(self.rt.tasks))


@pytest.fixture
def rig() -> Rig:
    return Rig()


BODY = {
    "claim_type": "reimbursement",
    "policy_document_id": "pol-a",
    "discharge_date": "2026-12-01",
}


async def create_raw(rig: Rig, body: dict[str, Any] | None = None, h: dict[str, str] = H_A) -> Any:
    """The POST itself: 202 with the case id, or an error."""
    async with rig.client() as c:
        return await c.post("/v1/private/claims", json=BODY if body is None else body, headers=h)


async def create(rig: Rig, body: dict[str, Any] | None = None, h: dict[str, str] = H_A) -> Any:
    """POST, wait for the background run, return the finished case (GET) or the POST's error."""
    r = await create_raw(rig, body, h)
    if r.status_code != 202:
        return r
    await rig.settle()
    return await call(rig, "GET", f"/v1/private/claims/{r.json()['case_id']}", h)


async def call(rig: Rig, method: str, url: str, h: dict[str, str] = H_A, **kw: Any) -> Any:
    async with rig.client() as c:
        return await c.request(method, url, headers=h, **kw)


def shape(r: Any) -> tuple[Any, ...]:
    body = {k: v for k, v in r.json().items() if k not in ("request_id", "instance")}
    return r.status_code, r.headers["content-type"], body


# ---- create -------------------------------------------------------------------------------------


async def test_create_happy_path_renders_templates_and_quotes(rig: Rig) -> None:
    r = await create(rig)
    assert r.status_code == 200
    case = r.json()
    assert case["claim_type"] == "reimbursement" and case["policy_document_id"] == "pol-a"
    assert case["discharge_date"] == "2026-12-01" and case["admission_date"] is None
    assert case["disclaimer"] == DISCLAIMER and case["newer_documents_since"] == 0
    assert case["generator_version"] == "gen-test" and case["catalogue_version"]
    sub = case["items"][0]
    assert sub["item_code"] == "submission_window" and sub["due_date"] == "2026-12-31"
    assert sub["citation"] == {
        "source": "your_document", "document_id": "pol-a", "page": 7, "quote": QUOTE,
        "passage_id": None, "version": None, "read_by": "text_layer",
        **dict.fromkeys(("publisher", "reference_no", "issued_on", "effective_from",
                         "effective_to", "clause_ref", "source_url")),
    }  # fmt: skip
    assert "31 December 2026" in sub["due_basis"] and sub["label"] and sub["detail"]
    missing = case["items"][1]
    assert missing["found"] is False and missing["citation"] is None and missing["basis"] is None
    general = case["items"][3]
    assert general["basis"] == "general_information" and general["citation"]["version"] == "kb-1"
    assert all(i["state"] == "todo" for i in case["items"])
    # the generator saw only the caller's id and the chosen document, with the typed dates
    assert rig.calls == [
        ("user-a", ClaimType.reimbursement, ["pol-a"], ClaimDates(discharge=date(2026, 12, 1)))
    ]


async def test_store_receives_evidence_columns_and_sha(rig: Rig) -> None:
    await create(rig)
    stored = next(iter(rig.store.cases.values()))
    first = stored["items"][0]
    assert first["document_id"] == "pol-a" and first["document_sha256"] == "ab" * 32
    assert first["quote"] == QUOTE and first["page"] == 7 and first["rule"] == RULE
    gen = stored["items"][3]
    assert gen["knowledge_passage_id"] == "kb-9" and gen["knowledge_version"] == "kb-1"
    assert gen["basis"] == "general_information" and gen.get("document_id") is None
    assert stored["owner_user_id"] == "user-a"


async def test_policy_defaults_to_newest_ready_policy(rig: Rig) -> None:
    rig.docs.add("user-a", "pol-new", n=9)
    r = await create(rig, {"claim_type": "cashless"})
    assert r.status_code == 200 and r.json()["policy_document_id"] == "pol-new"
    assert rig.calls[0][2] == ["pol-new"]


async def test_supporting_documents_are_passed_and_deduplicated(rig: Rig) -> None:
    body = {**BODY, "supporting_document_ids": ["sup-a", "sup-a", "pol-a"]}
    assert (await create(rig, body)).status_code == 200
    assert rig.calls[0][2] == ["pol-a", "sup-a"]


async def test_409_policy_required_when_user_has_no_ready_policy(rig: Rig) -> None:
    r = await create(rig, {"claim_type": "cashless"}, {"X-Test-User-Id": "user-new"})
    assert r.status_code == 409 and r.json()["type"].endswith("policy_required")
    assert rig.calls == [] and rig.store.cases == {}


async def test_409_when_document_is_not_a_policy(rig: Rig) -> None:
    r = await create(rig, {**BODY, "policy_document_id": "bill-a"})
    assert r.status_code == 409 and r.json()["type"].endswith("policy_required")


async def test_409_policy_not_ready(rig: Rig) -> None:
    r = await create(rig, {**BODY, "policy_document_id": "scan-a"})
    assert r.status_code == 409 and r.json()["type"].endswith("policy_not_ready")
    r = await create(rig, {**BODY, "supporting_document_ids": ["scan-a"]})
    assert r.status_code == 409 and r.json()["type"].endswith("policy_not_ready")
    assert rig.calls == []


async def test_foreign_and_missing_documents_are_the_same_404(rig: Rig) -> None:
    foreign = await create(rig, {**BODY, "policy_document_id": "pol-b"})
    missing = await create(rig, {**BODY, "policy_document_id": "nope"})
    sup_foreign = await create(rig, {**BODY, "supporting_document_ids": ["pol-b"]})
    sup_missing = await create(rig, {**BODY, "supporting_document_ids": ["nope"]})
    assert foreign.status_code == 404
    assert shape(foreign) == shape(missing) == shape(sup_foreign) == shape(sup_missing)
    assert "pol-b" not in foreign.text and rig.calls == []


async def test_open_case_limit_is_409_and_generates_nothing(rig: Rig) -> None:
    for _ in range(claims.MAX_OPEN_CASES):
        assert (await create(rig)).status_code == 200
    calls = len(rig.calls)
    r = await create(rig)
    assert r.status_code == 409 and r.json()["type"].endswith("claim_limit")
    assert len(rig.calls) == calls  # refused before any model work
    assert (await create(rig, h=H_B)).status_code in (200, 404, 409)


async def test_store_limit_race_is_409(rig: Rig) -> None:
    async def full(user_id: str) -> int:
        return 0  # the early check passes; the atomic check in the store refuses

    rig.store.count_open = full  # type: ignore[method-assign]
    for _ in range(claims.MAX_OPEN_CASES):
        await create(rig)
    r = await create(rig)
    assert r.status_code == 409 and r.json()["type"].endswith("claim_limit")


@pytest.mark.parametrize(
    "dates",
    [
        {"admission_date": "2026-12-05", "discharge_date": "2026-12-01"},
        {"discharge_date": "2010-01-01"},
        {"event_date": "2028-06-01"},
        {"admission_date": "not-a-date"},
        {"discharge_date": 20261201},
    ],
)
async def test_bad_dates_are_422_and_generate_nothing(rig: Rig, dates: dict[str, Any]) -> None:
    r = await create(rig, {"claim_type": "reimbursement", **dates})
    assert r.status_code == 422 and rig.calls == [] and rig.store.cases == {}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"claim_type": "motor"},
        {"claim_type": "cashless", "notes": "free text"},
        {"claim_type": "cashless", "status": "approved"},
        {"claim_type": "cashless", "policy_document_id": "bad id!"},
        {"claim_type": "cashless", "supporting_document_ids": ["a", "b", "c", "d"]},
        {"claim_type": "cashless", "supporting_document_ids": "pol-a"},
    ],
)
async def test_strict_request_validation(rig: Rig, body: dict[str, Any]) -> None:
    r = await create(rig, body)
    assert r.status_code == 422 and rig.calls == []
    assert "approved" not in r.text and "free text" not in r.text


async def test_generation_failure_ends_failed_with_a_fixed_message_and_no_items(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.fail_generate = True
    with caplog.at_level(logging.DEBUG):
        r = await create(rig)
    assert r.status_code == 200 and "hunter2" not in r.text
    body = r.json()
    assert body["status"] == "failed" and body["items"] == []
    assert body["message"] == claims.FAILED_MESSAGE
    assert rig.store.status_log == ["failed"]
    logged = " ".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records)
    assert "hunter2" not in logged and "claim_generation_failed code=generation_failed" in logged


# ---- 202 + status resource (Slice 7, D9) ---------------------------------------------------------


async def test_post_is_202_with_only_the_case_id_and_generating(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    r = await create_raw(rig)
    assert r.status_code == 202
    assert r.json() == {"case_id": next(iter(rig.store.cases)), "status": "generating"}
    rig.hold.set()
    await rig.settle()


async def test_status_goes_generating_then_ready_with_progress(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    r = await create_raw(rig)
    url = f"/v1/private/claims/{r.json()['case_id']}"
    for _ in range(5):  # let the background task reach the model call
        await asyncio.sleep(0)
    mid = (await call(rig, "GET", url)).json()
    assert mid["status"] == "generating" and mid["items"] == []
    assert (
        mid["progress"] == {"done": 2, "total": 2} and mid["message"] == claims.GENERATING_MESSAGE
    )
    assert mid["disclaimer"] == DISCLAIMER
    rig.hold.set()
    await rig.settle()
    done = (await call(rig, "GET", url)).json()
    assert done["status"] == "ready" and len(done["items"]) == 4 and done["message"] is None
    assert done["generator_version"] == "gen-test" and done["progress"] == {"done": 2, "total": 2}
    assert rig.store.status_log == ["ready"] and rig.store.progress_log == [(1, 2), (2, 2)]


async def test_progress_writes_never_go_backwards(rig: Rig) -> None:
    rig.steps = [(1, 3), (3, 3), (2, 3)]
    await create(rig)
    assert [d for d, _ in rig.store.progress_log] == [1, 3]


async def test_documents_hashes_reach_the_flow(rig: Rig) -> None:
    await create(rig, {**BODY, "supporting_document_ids": ["sup-a"]})
    assert rig.hashes == [{"pol-a": "ab" * 32, "sup-a": "ab" * 32}]


async def test_failed_read_is_final_and_ready_is_never_written(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    r = await create_raw(rig)
    case_id = r.json()["case_id"]
    for _ in range(5):
        await asyncio.sleep(0)
    rig.store.cases[case_id]["status"] = "failed"  # the case went stale while the model ran
    rig.hold.set()
    await rig.settle()
    stored = rig.store.cases[case_id]
    assert stored["status"] == "failed" and stored["items"] == []
    assert rig.store.status_log == []  # nothing written after the failed read


async def test_case_deleted_while_generating_is_not_resurrected(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    r = await create_raw(rig)
    case_id = r.json()["case_id"]
    for _ in range(5):
        await asyncio.sleep(0)
    assert (await call(rig, "DELETE", f"/v1/private/claims/{case_id}")).status_code == 204
    rig.hold.set()
    await rig.settle()
    assert rig.store.cases == {} and rig.store.status_log == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RuntimeError("secret hunter2"), "generation_failed"),
        (type("GatewayBusy", (Exception,), {"code": "gateway_busy"})("busy"), "gateway_busy"),
        (
            type("GatewayTimeout", (Exception,), {"code": "gateway_timeout"})("slow"),
            "request_timeout",
        ),
        (TimeoutError("hunter2"), "request_timeout"),
    ],
)
async def test_failure_codes_are_fixed_labels(
    rig: Rig, caplog: pytest.LogCaptureFixture, error: Exception, code: str
) -> None:
    rig.error = error
    with caplog.at_level(logging.DEBUG):
        r = await create(rig)
    assert r.json()["status"] == "failed" and "hunter2" not in r.text
    logged = " ".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records)
    assert f"claim_generation_failed code={code}" in logged and "hunter2" not in logged


async def test_storage_failure_while_marking_ready_leaves_a_fixed_failed_state(rig: Rig) -> None:
    async def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("password hunter2")

    rig.store.replace_items = boom  # type: ignore[method-assign]
    r = await create(rig)
    assert r.json()["status"] == "failed" and "hunter2" not in r.text


async def test_other_user_gets_the_same_404_for_a_generating_case(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    case_id = (await create_raw(rig)).json()["case_id"]
    foreign = await call(rig, "GET", f"/v1/private/claims/{case_id}", h=H_B)
    missing = await call(rig, "GET", "/v1/private/claims/clm_nope", h=H_B)
    assert foreign.status_code == 404 and shape(foreign) == shape(missing)
    rig.hold.set()
    await rig.settle()


async def test_list_shows_status(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    await create_raw(rig)
    listed = (await call(rig, "GET", "/v1/private/claims")).json()
    assert listed["cases"][0]["status"] == "generating"
    rig.hold.set()
    await rig.settle()
    assert (await call(rig, "GET", "/v1/private/claims")).json()["cases"][0]["status"] == "ready"


async def test_refresh_of_a_generating_case_is_409_and_of_a_failed_case_retries(rig: Rig) -> None:
    rig.hold = asyncio.Event()
    case_id = (await create_raw(rig)).json()["case_id"]
    url = f"/v1/private/claims/{case_id}/refresh"
    r = await call(rig, "POST", url)
    assert r.status_code == 409 and r.json()["type"].endswith("claim_generating")
    rig.hold.set()
    await rig.settle()
    rig.store.cases[case_id]["status"] = "failed"
    again = await call(rig, "POST", url)
    assert again.status_code == 200 and again.json()["status"] == "ready"


async def test_busy_and_timeout_on_refresh_are_fixed_503_and_504(rig: Rig) -> None:
    case_id = (await create(rig)).json()["id"]
    url = f"/v1/private/claims/{case_id}/refresh"
    rig.error = type("GatewayBusy", (Exception,), {"code": "gateway_busy"})("hunter2")
    busy = await call(rig, "POST", url)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "5"
    assert busy.json()["type"].endswith("gateway_busy") and "hunter2" not in busy.text
    rig.error = TimeoutError("hunter2")
    slow = await call(rig, "POST", url)
    assert slow.status_code == 504 and slow.json()["type"].endswith("request_timeout")
    assert "hunter2" not in slow.text


def test_openapi_documents_the_202_and_the_status_fields() -> None:
    app = create_private_app(
        settings=make_settings(allow_stub_identity=True),
        auth_store=FakeAuthStore(),
        sender=InMemoryOtpSender(),
    )
    spec = app.openapi()
    post = spec["paths"]["/v1/private/claims"]["post"]
    assert "202" in post["responses"] and "201" not in post["responses"]
    assert post["responses"]["202"]["content"]["application/json"]["example"] == {
        "case_id": "clm_0123abcd",
        "status": "generating",
    }
    case = spec["components"]["schemas"]["CaseOut"]
    assert {"status", "progress"} <= set(case["properties"]) and case["examples"]
    chat = spec["paths"]["/v1/private/chat"]["post"]
    assert "text/event-stream" in chat["responses"]["200"]["content"]
    assert {"503", "504"} <= set(chat["responses"])


async def test_store_failure_is_generic_503(rig: Rig) -> None:
    rig.store.fail = True
    r = await create(rig)
    assert r.status_code == 503 and "hunter2" not in r.text and "secret" not in r.text


async def test_two_simultaneous_creates_serialise_on_the_gate(rig: Rig) -> None:
    rig.delay = 0.05
    first, second = await asyncio.gather(create(rig), create(rig))
    assert first.status_code == second.status_code == 200
    assert rig.max_active == 1 and len(rig.calls) == 2


# ---- identity -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "/v1/private/claims"),
        ("GET", "/v1/private/claims"),
        ("GET", "/v1/private/claims/x"),
        ("PATCH", "/v1/private/claims/x"),
        ("PATCH", "/v1/private/claims/x/items/y"),
        ("POST", "/v1/private/claims/x/refresh"),
        ("DELETE", "/v1/private/claims/x"),
    ],
)
async def test_no_identity_is_401(rig: Rig, method: str, url: str) -> None:
    r = await call(rig, method, url, h={}, json={"claim_type": "cashless", "state": "done"})
    assert r.status_code == 401


async def test_stub_identity_ignored_unless_enabled() -> None:
    app = create_private_app(
        settings=make_settings(allow_stub_identity=False),
        auth_store=FakeAuthStore(),
        sender=InMemoryOtpSender(),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/private/claims", headers=H_A)
    assert r.status_code == 401


# ---- read ---------------------------------------------------------------------------------------


async def test_get_and_list(rig: Rig) -> None:
    case = (await create(rig)).json()
    rig.store.newer = 2
    got = await call(rig, "GET", f"/v1/private/claims/{case['id']}")
    assert got.status_code == 200 and got.json()["items"] == case["items"]
    assert got.json()["newer_documents_since"] == 2
    listed = (await call(rig, "GET", "/v1/private/claims")).json()
    assert listed["disclaimer"] == DISCLAIMER
    assert listed["cases"][0]["id"] == case["id"]
    assert listed["cases"][0]["counts"] == {"todo": 4, "done": 0, "not_applicable": 0}
    other = (await call(rig, "GET", "/v1/private/claims", h=H_B)).json()
    assert other["cases"] == []


async def test_cross_user_and_missing_are_identical_404_on_every_route(rig: Rig) -> None:
    case = (await create(rig)).json()
    cid, iid = case["id"], case["items"][0]["id"]
    routes = [
        ("GET", "{c}", None),
        ("PATCH", "{c}", {"discharge_date": "2026-12-02"}),
        ("PATCH", "{c}/items/{i}", {"state": "done"}),
        ("POST", "{c}/refresh", None),
        ("DELETE", "{c}", None),
    ]
    for method, tail, body in routes:
        foreign = await call(
            rig, method, "/v1/private/claims/" + tail.format(c=cid, i=iid), h=H_B, json=body
        )
        missing = await call(
            rig, method, "/v1/private/claims/" + tail.format(c="clm_nope", i=iid), h=H_B,
            json=body,
        )  # fmt: skip
        bad_id = await call(
            rig, method, "/v1/private/claims/" + tail.format(c="a.b", i=iid), h=H_B, json=body
        )
        assert foreign.status_code == 404, (method, tail)
        assert shape(foreign) == shape(missing) == shape(bad_id), (method, tail)
        assert dict(foreign.headers).keys() == dict(missing.headers).keys()
    assert len(rig.store.cases) == 1  # nothing of A's was touched
    again = (await call(rig, "GET", f"/v1/private/claims/{cid}")).json()
    assert again["items"] == case["items"]


# ---- items --------------------------------------------------------------------------------------


async def test_patch_item_state_is_idempotent_and_reflected(rig: Rig) -> None:
    case = (await create(rig)).json()
    url = f"/v1/private/claims/{case['id']}/items/{case['items'][2]['id']}"
    first = await call(rig, "PATCH", url, json={"state": "done"})
    second = await call(rig, "PATCH", url, json={"state": "done"})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["state"] == "done"
    assert first.json()["item_code"] == "doc_claim_form" and first.json()["label"]
    got = (await call(rig, "GET", f"/v1/private/claims/{case['id']}")).json()
    assert [i["state"] for i in got["items"]] == ["todo", "todo", "done", "todo"]
    back = await call(rig, "PATCH", url, json={"state": "not_applicable"})
    assert back.json()["state"] == "not_applicable"


@pytest.mark.parametrize(
    "body", [{"state": "approved"}, {"state": "paid"}, {}, {"state": "done", "note": "x"}]
)
async def test_patch_item_rejects_unknown_states_and_fields(rig: Rig, body: dict[str, Any]) -> None:
    case = (await create(rig)).json()
    url = f"/v1/private/claims/{case['id']}/items/{case['items'][0]['id']}"
    assert (await call(rig, "PATCH", url, json=body)).status_code == 422


async def test_patch_unknown_item_is_404(rig: Rig) -> None:
    case = (await create(rig)).json()
    r = await call(
        rig, "PATCH", f"/v1/private/claims/{case['id']}/items/itm_nope", json={"state": "done"}
    )
    assert r.status_code == 404


# ---- dates --------------------------------------------------------------------------------------


async def test_patch_dates_recomputes_due_dates_without_a_model_call(rig: Rig) -> None:
    case = (await create(rig)).json()
    calls = len(rig.calls)
    r = await call(
        rig, "PATCH", f"/v1/private/claims/{case['id']}", json={"discharge_date": "2026-12-10"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["discharge_date"] == "2026-12-10" and body["items"][0]["due_date"] == "2027-01-09"
    assert "9 January 2027" in body["items"][0]["due_basis"]
    assert len(rig.calls) == calls  # no generation


async def test_patch_dates_merges_and_null_clears(rig: Rig) -> None:
    case = (await create(rig, {**BODY, "admission_date": "2026-11-25"})).json()
    url = f"/v1/private/claims/{case['id']}"
    r = await call(rig, "PATCH", url, json={"event_date": "2026-11-20"})
    assert r.json()["admission_date"] == "2026-11-25" and r.json()["event_date"] == "2026-11-20"
    r = await call(rig, "PATCH", url, json={"discharge_date": None})
    assert r.json()["discharge_date"] is None and r.json()["items"][0]["due_date"] is None


@pytest.mark.parametrize(
    "body",
    [{"discharge_date": "2020-01-01", "admission_date": "2026-12-10"}, {"event_date": "1999-01-01"},
     {"x": "y"}, {"discharge_date": "bad"}],
)  # fmt: skip
async def test_patch_dates_validation(rig: Rig, body: dict[str, Any]) -> None:
    case = (await create(rig)).json()
    r = await call(rig, "PATCH", f"/v1/private/claims/{case['id']}", json=body)
    assert r.status_code == 422
    unchanged = (await call(rig, "GET", f"/v1/private/claims/{case['id']}")).json()
    assert unchanged["discharge_date"] == "2026-12-01"


async def test_patch_dates_with_empty_body_is_a_noop(rig: Rig) -> None:
    case = (await create(rig)).json()
    r = await call(rig, "PATCH", f"/v1/private/claims/{case['id']}", json={})
    assert r.status_code == 200 and r.json()["items"] == case["items"]


# ---- refresh / delete ---------------------------------------------------------------------------


async def test_refresh_keeps_ticks_and_dates_and_calls_generator_once(rig: Rig) -> None:
    case = (await create(rig)).json()
    url = f"/v1/private/claims/{case['id']}"
    await call(rig, "PATCH", f"{url}/items/{case['items'][2]['id']}", json={"state": "done"})
    r = await call(rig, "POST", f"{url}/refresh")
    assert r.status_code == 200
    body = r.json()
    assert [i["state"] for i in body["items"]] == ["todo", "todo", "done", "todo"]
    assert body["id"] == case["id"] and body["discharge_date"] == "2026-12-01"
    assert {i["id"] for i in body["items"]} != {i["id"] for i in case["items"]}
    assert len(rig.calls) == 2 and rig.calls[1][1:] == rig.calls[0][1:]


async def test_refresh_failure_keeps_the_old_case(rig: Rig) -> None:
    case = (await create(rig)).json()
    rig.fail_generate = True
    r = await call(rig, "POST", f"/v1/private/claims/{case['id']}/refresh")
    assert r.status_code == 503
    rig.fail_generate = False
    assert (await call(rig, "GET", f"/v1/private/claims/{case['id']}")).json()["items"] == case[
        "items"
    ]


async def test_refresh_when_policy_not_ready_is_409(rig: Rig) -> None:
    case = (await create(rig)).json()
    rig.docs.rows["pol-a"]["status"] = "needs_review"
    r = await call(rig, "POST", f"/v1/private/claims/{case['id']}/refresh")
    assert r.status_code == 409 and r.json()["type"].endswith("policy_not_ready")


async def test_delete_then_gone(rig: Rig) -> None:
    case = (await create(rig)).json()
    url = f"/v1/private/claims/{case['id']}"
    r = await call(rig, "DELETE", url)
    assert r.status_code == 204 and r.content == b""
    assert (await call(rig, "GET", url)).status_code == 404
    assert (await call(rig, "DELETE", url)).status_code == 404


# ---- wording and schema -------------------------------------------------------------------------


def _field_names(model: Any, seen: set[Any] | None = None) -> set[str]:
    seen = seen or set()
    names: set[str] = set()
    for name, f in model.model_fields.items():
        names.add(name)
        for arg in (f.annotation, *getattr(f.annotation, "__args__", ())):
            sub = getattr(arg, "__args__", ())
            for cand in (arg, *sub):
                if hasattr(cand, "model_fields") and cand not in seen:
                    seen.add(cand)
                    names |= _field_names(cand, seen)
    return names


def test_no_response_or_request_field_can_express_an_outcome() -> None:
    models = (claims.CaseOut, claims.CaseSummary, claims.CaseList, claims.ItemOut,
              claims.CitationOut, claims.CreateClaimRequest, claims.DatesRequest,
              claims.ItemStateRequest)  # fmt: skip
    names = set().union(*(_field_names(m) for m in models))
    # "status" is the generation state only: its values are fixed and cannot express an outcome.
    assert names and not [n for n in names if any(w in n for w in (*BAD_WORDS, "state_of"))]
    assert not [v for v in ClaimStatus if any(w in v.value for w in BAD_WORDS)]
    assert {v.value for v in ClaimStatus} == {"generating", "ready", "failed"}


async def test_every_user_visible_template_string_is_free_of_outcome_words(rig: Rig) -> None:
    case = (await create(rig)).json()
    texts = [
        case["disclaimer"],
        case["checklist_note"],
        case["tick_note"],
        *case["headings"].values(),
    ]
    for i in case["items"]:
        texts += [i["label"], i["detail"], i["due_basis"] or ""]
    for t in texts:
        assert not any(w in t.lower() for w in BAD_WORDS), t
    assert not any(w in DISCLAIMER.lower() for w in BAD_WORDS[:3])
    assert ALL_TEMPLATES  # the reviewed module is the only source of wording


# ---- app wiring ---------------------------------------------------------------------------------


def test_public_app_import_graph_excludes_claims() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "banned = ('guidance_api.claims', 'guidance_api.claim_wiring', "
        "'guidance_orchestration.claims', 'guidance_orchestration.claim_adapters', "
        "'guidance_db.claim_store'); "
        "bad = [m for m in sys.modules if m in banned]; print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


def test_importing_private_app_loads_no_flow_database_or_model() -> None:
    code = (
        "import sys, guidance_api.private_app; "
        "banned = ('guidance_orchestration.claims',); "
        "bad = [m for m in sys.modules if m in banned]; print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


async def test_public_app_has_no_claim_routes() -> None:
    from guidance_api.public_app import create_public_app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_public_app()), base_url="http://t"
    ) as c:
        assert (await c.get("/v1/private/claims", headers=H_A)).status_code == 404


def test_unwired_runtime_is_a_generic_503(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> ClaimRuntime:
        raise RuntimeError("no database password hunter2")

    monkeypatch.setattr(claims, "build_runtime", boom)
    monkeypatch.setattr(claims, "_runtime_cache", [])
    with pytest.raises(claims.ClaimUnavailableError) as exc:
        get_claim_runtime()
    assert "hunter2" not in exc.value.message


CONFLICT_QUOTE = "Notify within 24 hours of admission.\n\nNotify within 48 hours of admission."


def conflict_item() -> ChecklistItem:
    """Two quotes from two documents: no single document id, no page, no rule, no date."""
    return ChecklistItem(
        item_code="intimation_emergency", category=ItemCategory.deadline, found=True,
        label_code="intimation_emergency", basis=Basis.policy_says, conflict=True,
        citation=Citation(
            id="cx", source_type=SourceType.user_policy, document_id=None, page=None,
            quote=CONFLICT_QUOTE,
        ),
    )  # fmt: skip


async def test_cross_document_conflict_satisfies_the_item_checks(rig: Rig) -> None:
    rig.extra_items = [conflict_item()]
    body = {**BODY, "supporting_document_ids": ["sup-a"]}
    r = await create(rig, body)
    assert r.status_code == 200, r.text
    stored = next(iter(rig.store.cases.values()))["items"][-1]
    assert stored["item_code"] == "intimation_emergency" and stored["conflict"] is True
    assert stored["document_id"] == "pol-a" and stored["document_sha256"] == "ab" * 32
    assert stored["page"] is None and stored["due_date"] is None and stored["rule"] is None
    assert stored["quote"] == CONFLICT_QUOTE
    shown = r.json()["items"][-1]
    assert shown["conflict"] and shown["due_date"] is None and shown["due_basis"] is None
    assert shown["citation"]["document_id"] == "pol-a" and shown["citation"]["page"] is None
    # refresh goes through the same path and keeps the invariant
    again = await call(rig, "POST", f"/v1/private/claims/{r.json()['id']}/refresh")
    assert again.status_code == 200
    kept = next(iter(rig.store.cases.values()))["items"][-1]
    assert kept["document_id"] == "pol-a" and kept["page"] is None and kept["due_date"] is None


# ---- scanned documents (Slice 6) ----------------------------------------------------------------


def as_scan(rig: Rig) -> None:
    """Make the stored case rest on a scan, with values that must not be shown."""
    stored = next(iter(rig.store.cases.values()))
    first = stored["items"][0]
    first["text_source"] = "ocr"
    assert first["rule"] == RULE and first["due_date"] is not None


async def test_text_layer_plan_has_no_notices(rig: Rig) -> None:
    case = (await create(rig)).json()
    assert case["notices"] == []
    assert case["items"][0]["citation"]["read_by"] == "text_layer"


async def test_stored_scan_plan_is_labelled_and_never_dated(rig: Rig) -> None:
    case_id = (await create(rig)).json()["id"]
    as_scan(rig)
    r = await call(rig, "GET", f"/v1/private/claims/{case_id}")
    case = r.json()
    assert case["notices"] == [SCAN_NOTICE]
    sub = case["items"][0]
    assert sub["citation"]["read_by"] == "ocr" and sub["due_date"] is None
    assert "31 December" not in r.text
    ticked = await call(
        rig, "PATCH", f"/v1/private/claims/{case_id}/items/{sub['id']}", json={"state": "done"}
    )
    assert ticked.json()["citation"]["read_by"] == "ocr" and ticked.json()["due_date"] is None


async def test_new_dates_do_not_compute_from_a_scan_rule(rig: Rig) -> None:
    case_id = (await create(rig)).json()["id"]
    as_scan(rig)
    r = await call(
        rig, "PATCH", f"/v1/private/claims/{case_id}", json={"discharge_date": "2026-12-02"}
    )
    assert r.status_code == 200 and r.json()["items"][0]["due_date"] is None
    stored = next(iter(rig.store.cases.values()))
    assert stored["items"][0]["due_date"] is None


async def test_unreadable_pages_add_a_notice_beside_the_scan_notice(rig: Rig) -> None:
    rig.docs.pages["pol-a"] = [
        {"page": 2, "text_source": "ocr", "quality": "unreadable", "reasons": ["blurry"]},
    ]
    r = await create(rig)
    assert r.json()["notices"] == [UNREADABLE_PAGES_NOTICE]
    as_scan(rig)
    again = await call(rig, "GET", f"/v1/private/claims/{r.json()['id']}")
    assert again.json()["notices"] == [SCAN_NOTICE, UNREADABLE_PAGES_NOTICE]
