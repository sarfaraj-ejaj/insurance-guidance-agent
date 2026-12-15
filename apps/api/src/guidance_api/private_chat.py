"""Private chat route: coverage guidance over the caller's own documents. Private app only.

Thin: validate, call ``answer_private_question``, return the result. The user id comes only from
the identity dependency and goes only to that function. Never log or return user text.

``document_ids`` decision: ids that are not the caller's are *silently ignored*. Row level
security means the retriever can only ever see the caller's passages, so a foreign id and a
nonexistent id both match nothing and produce the identical "nothing found" abstain response.
There is no existence oracle (no 404 vs 200 difference, no timing-relevant extra lookup).
"""

import time
from typing import Annotated

from fastapi import APIRouter, Depends
from guidance_core import GuidanceError, get_logger, new_id, request_id_var
from guidance_db import PgDocumentStore, PgPrivatePassageStore
from guidance_db.session import get_engine
from guidance_domain import DEFAULT_DISCLAIMER
from guidance_llm import create_gateway
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps, answer_private_question
from pydantic import BaseModel, Field, StringConstraints

from guidance_api.chat import ChatResponse
from guidance_api.documents import UserId

log = get_logger("guidance_api")

UNAVAILABLE = "The assistant is temporarily unavailable. Please try again later."
MAX_DOCUMENT_IDS = 10


class PrivateChatUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


DocId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class PrivateChatRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    document_ids: list[DocId] | None = Field(default=None, max_length=MAX_DOCUMENT_IDS)


_deps_cache: list[PrivateDeps] = []


def _build_deps() -> PrivateDeps:
    gateway = create_gateway()
    engine = get_engine()  # app role, never the owner
    return PrivateDeps(
        gateway=gateway,
        retriever=PgPrivateRetriever(PgPrivatePassageStore(engine), gateway),
        fields=PgFieldsProvider(PgDocumentStore(engine)),
    )


def get_private_chat_deps() -> PrivateDeps:
    """Built on first request, never at import time. Tests override this dependency."""
    if not _deps_cache:
        try:
            _deps_cache.append(_build_deps())
        except Exception as exc:
            log.error("private_chat_wiring_failure type=%s", type(exc).__name__)
            raise PrivateChatUnavailableError(UNAVAILABLE) from None
    return _deps_cache[0]


router = APIRouter()


@router.post("/v1/private/chat", response_model=ChatResponse)
async def private_chat(
    body: PrivateChatRequest,
    user_id: UserId,
    deps: Annotated[PrivateDeps, Depends(get_private_chat_deps)],
) -> ChatResponse:
    request_id = request_id_var.get() or new_id("req")
    ids = list(dict.fromkeys(body.document_ids)) if body.document_ids else None
    start = time.perf_counter()
    try:
        result = await answer_private_question(
            user_id=user_id, question=body.question, deps=deps, document_ids=ids
        )
    except Exception as exc:  # the flow should not raise; if it does, say nothing about why
        log.error("private_chat_failure type=%s", type(exc).__name__)
        raise PrivateChatUnavailableError(UNAVAILABLE) from None
    log.info(
        "private_chat_route behaviour=%s docs=%d passages=%d latency_ms=%d",
        result.behaviour,
        len(ids or []),
        result.passage_count,
        int((time.perf_counter() - start) * 1000),
    )
    return ChatResponse(
        behaviour=result.behaviour,
        answer=result.answer,
        message=result.message,
        disclaimer=result.answer.disclaimer if result.answer else DEFAULT_DISCLAIMER,
        request_id=request_id,
    )
