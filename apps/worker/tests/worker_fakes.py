"""In-memory stand-ins that mimic the Pg store method names."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from guidance_documents import LocalBlobStore
from guidance_llm import FakeGateway
from guidance_worker import Deps

OWNER = "user-a-secret-id"


class FakeDocs:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, list[dict[str, Any]]] = {}
        self.history: list[tuple[str, str | None]] = []

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        d = self.docs.get(doc_id)
        return dict(d) if d and d["owner_user_id"] == user_id else None

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        d = self.docs.get(doc_id)
        if not d or d["owner_user_id"] != user_id:
            return False
        d["status"], d["error_code"] = str(status), error_code
        self.history.append((str(status), error_code))
        return True

    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None:
        if doc_id not in self.docs:
            raise LookupError("document not found")
        self.fields[doc_id] = [dict(f) for f in fields]

    async def get_fields(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return list(self.fields.get(doc_id, []))

    async def replace_pages(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        if doc_id not in self.docs:
            raise LookupError("document not found")
        self.pages[doc_id] = [dict(r) for r in rows]


class FakePassages:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    async def replace_document(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        self.rows[doc_id] = [dict(r) for r in rows]


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.state: dict[str, str] = {}
        self.error: dict[str, str | None] = {}
        self.retry_at: dict[str, datetime | None] = {}

    def add(self, job_id: str, doc_id: str, attempts: int = 1) -> dict[str, Any]:
        job = {"id": job_id, "document_id": doc_id, "owner_user_id": OWNER, "attempts": attempts}
        self.jobs.append(job)
        self.state[job_id] = "queued"
        return job

    async def claim(self, worker_id: str) -> dict[str, Any] | None:
        for job in self.jobs:
            if self.state[job["id"]] == "queued":
                self.state[job["id"]] = "running"
                return dict(job)
        return None

    async def complete(self, job_id: str) -> None:
        self.state[job_id] = "done"

    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None:
        self.state[job_id] = "failed" if retry_at is None else "queued"
        self.error[job_id] = error_code
        self.retry_at[job_id] = retry_at


class Harness:
    def __init__(self, tmp_path: Any, gateway: FakeGateway | None = None, **kw: Any) -> None:
        self.docs, self.passages, self.queue = FakeDocs(), FakePassages(), FakeQueue()
        self.blobs = LocalBlobStore(tmp_path / "blobs")
        self.gateway = gateway or FakeGateway([{}], dim=8)
        self.deps = Deps(
            queue=self.queue,
            documents=self.docs,
            passages=self.passages,
            blobs=self.blobs,
            gateway=self.gateway,
            embedding_dim=8,
            **kw,
        )

    def upload(
        self, data: bytes, doc_id: str = "doc1", content_type: str = "application/pdf"
    ) -> str:
        key = self.blobs.put(data)
        self.docs.docs[doc_id] = {
            "id": doc_id,
            "owner_user_id": OWNER,
            "content_type": content_type,
            "blob_key": key,
            "status": "queued",
            "error_code": None,
        }
        self.queue.add("job1", doc_id)
        return key
