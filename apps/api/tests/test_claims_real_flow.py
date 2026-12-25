"""The routes driving the REAL ``generate_claim_plan`` with a scripted model and an in-memory
retriever over a fake policy (fake data only). Pattern copied from the orchestration tests."""

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
from auth_helpers import FakeAuthStore, make_settings
from guidance_api.claim_wiring import ClaimRuntime
from guidance_api.claims import get_claim_runtime
from guidance_api.private_app import create_private_app
from guidance_auth import InMemoryOtpSender
from guidance_domain import ClaimType, Passage, SourceType
from guidance_ingestion import segment_clauses
from guidance_ingestion.claim_fakes import ClaimPolicy, claim_policy
from guidance_ingestion.extract import ExtractedDocument, PageText
from guidance_llm import Completion, Message, Task
from guidance_orchestration.claims import ClaimDeps, ClaimPlanResult, generate_claim_plan
from guidance_orchestration.private_passages import row_to_passage
from guidance_reasoning import ClaimDates
from test_claims_routes import FakeClaimStore, FakeDocs

H_A = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
CLOCK = datetime(2026, 12, 16, tzinfo=UTC)


def passages(policy: ClaimPolicy, doc_id: str) -> list[Passage]:
    doc = ExtractedDocument([PageText(i + 1, t) for i, t in enumerate(policy.pages)])
    return [
        row_to_passage(
            {"id": f"{doc_id}:{c.id}", "document_id": doc_id, "page": c.page,
             "heading": c.heading, "text": c.text}
        )
        for c in segment_clauses(doc)
    ]  # fmt: skip


def _tokens(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z]+", text.casefold()) if len(w) > 3}


class Retriever:
    def __init__(self, by_user: dict[str, list[Passage]]) -> None:
        self.by_user = by_user
        self.calls: list[tuple[str, list[str] | None]] = []

    async def search(
        self, user_id: str, query: str, *, document_ids: Sequence[str] | None = None, k: int = 5
    ) -> list[Passage]:
        self.calls.append((user_id, None if document_ids is None else list(document_ids)))
        q = _tokens(query)
        pool = [
            p
            for p in self.by_user.get(user_id, [])
            if document_ids is None or p.source_id in document_ids
        ]
        pool.sort(key=lambda p: -len(q & _tokens(p.text)))
        return [p.model_copy(update={"score": 0.0328}) for p in pool[:k]]


class Knowledge:
    async def search(self, query: str, *, k: int = 5) -> list[Passage]:
        return []


class IdealModel:
    """Answers from the fake policy's ground truth, like the orchestration tests' scripted model."""

    def __init__(self, policy: ClaimPolicy) -> None:
        self.policy = policy
        self.calls = 0

    async def complete(
        self, task: Task, messages: list[Message], *, json_schema: Any = None,
        timeout_s: float | None = None,
    ) -> Completion:  # fmt: skip
        self.calls += 1
        user = messages[-1].content
        topics = re.findall(r"^- (\w+):", user, re.M)
        blocks = dict(re.findall(r"passage_id=(\S+) page=\S+\n(.*?)\n=====END", user, re.S))
        cands: list[dict[str, Any]] = []
        for t in topics:
            truth = self.policy.topics[t]
            if not truth.present:
                continue
            pairs = (
                [(d.quote, d.code) for d in truth.documents]
                if truth.documents
                else [(q, "") for q in truth.quotes]
            )
            for quote, code in pairs:
                pid = next((p for p, text in blocks.items() if quote in " ".join(text.split())), "")
                cands.append({"topic_code": t, "passage_id": pid, "quote": quote, "code": code})
        return Completion(text="{}", parsed={"candidates": cands}, model="fake")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


class Rig:
    def __init__(self, policy: ClaimPolicy, today: datetime = CLOCK) -> None:
        self.policy = policy
        self.model = IdealModel(policy)
        self.retriever = Retriever({"user-a": passages(policy, "pol-a")})
        deps = ClaimDeps(
            gateway=self.model,  # type: ignore[arg-type]
            retriever=self.retriever,
            knowledge=Knowledge(),
            clock=lambda: CLOCK,
        )
        self.docs = FakeDocs()
        self.docs.add("user-a", "pol-a")
        self.store = FakeClaimStore()

        async def generate(
            user_id: str,
            claim_type: ClaimType,
            document_ids: list[str],
            dates: ClaimDates,
            *,
            on_progress: Callable[[int, int], None] | None = None,
            document_hashes: Mapping[str, str] | None = None,
        ) -> ClaimPlanResult:
            return await generate_claim_plan(
                user_id=user_id,
                claim_type=claim_type,
                document_ids=document_ids,
                dates=dates,
                deps=deps,
                on_progress=on_progress,
                document_hashes=document_hashes,
            )

        rt = ClaimRuntime(self.store, self.docs, generate)
        self.app = create_private_app(
            settings=make_settings(allow_stub_identity=True),
            auth_store=FakeAuthStore(),
            sender=InMemoryOtpSender(),
            clock=lambda: today,
        )
        self.rt = rt
        self.app.dependency_overrides[get_claim_runtime] = lambda: rt

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")


async def create_and_wait(
    rig: Rig, c: httpx.AsyncClient, body: dict[str, Any], h: dict[str, str]
) -> httpx.Response:
    """POST (202), wait for the background run, return the finished case."""
    r = await c.post("/v1/private/claims", json=body, headers=h)
    assert r.status_code == 202, r.text
    while rig.rt.tasks:
        await asyncio.gather(*list(rig.rt.tasks))
    got = await c.get(f"/v1/private/claims/{r.json()['case_id']}", headers=h)
    assert got.status_code == 200 and got.json()["status"] == "ready", got.text
    return got


async def test_routes_drive_the_real_flow_end_to_end() -> None:
    policy = claim_policy("standard", 0)
    case_dates = policy.topics["submission_window"].due_dates
    first, second = case_dates[3], case_dates[2]  # the adm+discharge set, and another set
    assert first.expected is not None
    assert first.dates.admission is not None  # the fake policies use dates far from today
    rig = Rig(policy, datetime.combine(first.dates.admission, datetime.min.time(), UTC))
    body = {
        "claim_type": "reimbursement",
        "policy_document_id": "pol-a",
        "admission_date": first.dates.admission.isoformat() if first.dates.admission else None,
        "discharge_date": first.dates.discharge.isoformat() if first.dates.discharge else None,
    }
    async with rig.client() as c:
        r = await create_and_wait(rig, c, body, H_A)
        assert r.status_code == 200, r.text
        case = r.json()
        by_code = {i["item_code"]: i for i in case["items"]}
        window = by_code["submission_window"]
        assert window["found"] and window["basis"] == "policy_says"
        assert window["due_date"] == first.expected.isoformat()
        assert window["citation"]["quote"] == policy.topics["submission_window"].quotes[0]
        assert window["citation"]["document_id"] == "pol-a"
        assert case["catalogue_version"] and case["generator_version"]
        assert case["disclaimer"] and rig.model.calls == 3
        # every call came from the caller and the chosen document only
        assert {u for u, _ in rig.retriever.calls} == {"user-a"}
        assert all(d == ["pol-a"] for _, d in rig.retriever.calls)

        # tick, refresh with the real flow, ticks survive
        item_id = window["id"]
        url = f"/v1/private/claims/{case['id']}"
        assert (
            await c.patch(f"{url}/items/{item_id}", json={"state": "done"}, headers=H_A)
        ).status_code == 200
        refreshed = (await c.post(f"{url}/refresh", headers=H_A)).json()
        states = {i["item_code"]: i["state"] for i in refreshed["items"]}
        assert states["submission_window"] == "done" and rig.model.calls == 6

        # new dates recompute from the stored rule with no further model call
        patch = {
            "admission_date": second.dates.admission.isoformat()
            if second.dates.admission
            else None,
            "discharge_date": second.dates.discharge.isoformat()
            if second.dates.discharge
            else None,
        }
        upd = (await c.patch(url, json=patch, headers=H_A)).json()
        due = {i["item_code"]: i["due_date"] for i in upd["items"]}["submission_window"]
        assert due == (second.expected.isoformat() if second.expected else None)
        assert rig.model.calls == 6

        # another user sees the same 404 as for a missing case
        foreign = await c.get(url, headers=H_B)
        missing = await c.get("/v1/private/claims/clm_nope", headers=H_B)
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["detail"] == missing.json()["detail"]


async def test_user_without_passages_still_gets_an_honest_all_not_found_case_or_503() -> None:
    """A user whose document has no indexed passages: the flow finds nothing and says so."""
    rig = Rig(claim_policy("standard", 0))
    rig.docs.add("user-b", "pol-b")  # B owns a ready policy but has no passages in the retriever
    async with rig.client() as c:
        r = await create_and_wait(
            rig, c, {"claim_type": "cashless", "policy_document_id": "pol-b"}, H_B
        )
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and all(
        not i["found"] for i in items if i["category"] != SourceType.public_info.value
    )
    assert all(i["citation"] is None for i in items if not i["found"])
