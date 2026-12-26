"""Private chat route: coverage guidance over the caller's own documents. Private app only.

Thin: validate, call ``answer_private_question``, return the result. The user id comes only from
the identity dependency and goes only to that function. Never log or return user text.

``document_ids`` decision: ids that are not the caller's are *silently ignored*. Row level
security means the retriever can only ever see the caller's passages, so a foreign id and a
nonexistent id both match nothing and produce the identical "nothing found" abstain response.
There is no existence oracle (no 404 vs 200 difference, no timing-relevant extra lookup).

Slice 7: ``?stream=1`` answers as ``text/event-stream``: ``stage`` events (a fixed label from the
``Stage`` enum, nothing else) and then one ``final`` event whose data is exactly today's
``ChatResponse``. No model text is streamed before it has passed the post-hoc checks, because the
final answer is the only text there is. A busy or timed-out model is HTTP 503 (``Retry-After``)
or 504 with a fixed body, or an ``error`` event with the same fixed code once a stream began.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from guidance_core import GuidanceError, get_logger, new_id, request_id_var
from guidance_db import PgDocumentStore, PgPrivatePassageStore
from guidance_db.session import get_engine
from guidance_domain import DEFAULT_DISCLAIMER, Stage
from guidance_llm import create_gateway
from guidance_orchestration.budget import CHAT_BUDGET_S
from guidance_orchestration.cache import process_chat_cache, process_embedding_cache
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps, answer_private_question
from guidance_reasoning import SCAN_NOTICE
from pydantic import BaseModel, Field, StringConstraints

from guidance_api.chat import ChatResponse
from guidance_api.common import BusyError, RequestTimeoutError, model_error
from guidance_api.deps import UserId

log = get_logger("guidance_api")

UNAVAILABLE = "The assistant is temporarily unavailable. Please try again later."
MAX_DOCUMENT_IDS = 10
REQUEST_BUDGET_S = CHAT_BUDGET_S  # 60 s; the flow enforces it per call
BACKSTOP_S = REQUEST_BUDGET_S + 5.0  # the route's own stop if the flow does not return

EVENT_STREAM = "text/event-stream"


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
        retriever=PgPrivateRetriever(
            PgPrivatePassageStore(engine), gateway, embedding_cache=process_embedding_cache()
        ),
        fields=PgFieldsProvider(PgDocumentStore(engine)),
        budget_s=REQUEST_BUDGET_S,
        cache=process_chat_cache(),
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

_ERRORS: dict[int | str, dict[str, Any]] = {
    503: {"description": "Model busy (Retry-After) or temporarily unavailable. Fixed body."},
    504: {"description": "The question took longer than its 60 second budget. Fixed body."},
}
_STREAM_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "JSON, or with ?stream=1 a server-sent event stream.",
        "content": {
            EVENT_STREAM: {
                "example": (
                    'event: stage\ndata: {"stage": "classifying"}\n\n'
                    'event: stage\ndata: {"stage": "retrieving"}\n\n'
                    'event: final\ndata: {"behaviour": "answer", "...": "the JSON body"}\n\n'
                )
            }
        },
    },
    **_ERRORS,
}


async def _answer(
    user_id: str,
    body: PrivateChatRequest,
    deps: PrivateDeps,
    on_stage: Callable[[Stage], None] | None,
) -> ChatResponse:
    """Run the flow once; raises a fixed ``GuidanceError`` for every failure (never text)."""
    request_id = request_id_var.get() or new_id("req")
    ids = list(dict.fromkeys(body.document_ids)) if body.document_ids else None
    start = time.perf_counter()
    try:
        async with asyncio.timeout(BACKSTOP_S):
            result = await answer_private_question(
                user_id=user_id,
                question=body.question,
                deps=deps,
                document_ids=ids,
                on_stage=on_stage,
            )
    except Exception as exc:  # the flow should not raise; if it does, say nothing about why
        log.error("private_chat_failure type=%s", type(exc).__name__)
        raise (model_error(exc) or PrivateChatUnavailableError(UNAVAILABLE)) from None
    log.info(
        "private_chat_route behaviour=%s docs=%d passages=%d failure=%s latency_ms=%d",
        result.behaviour,
        len(ids or []),
        result.passage_count,
        result.failure,
        int((time.perf_counter() - start) * 1000),
    )
    # A busy or timed-out model is an error for the client, not an "I could not find" answer.
    if result.failure == "busy":
        raise BusyError
    if result.failure == "timeout":
        raise RequestTimeoutError
    return ChatResponse(
        behaviour=result.behaviour,
        answer=result.answer,
        message=result.message,
        disclaimer=result.answer.disclaimer if result.answer else DEFAULT_DISCLAIMER,
        request_id=request_id,
        notices=list(result.notices),
        scan_notice=SCAN_NOTICE in result.notices,
    )


def _event(name: str, data: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


async def _stream(
    user_id: str, body: PrivateChatRequest, deps: PrivateDeps
) -> AsyncIterator[bytes]:
    """Stage labels as they happen, then ``final`` (or a fixed ``error``). Nothing else."""
    queue: asyncio.Queue[Stage | None] = asyncio.Queue()

    def on_stage(stage: Stage) -> None:
        if isinstance(stage, Stage):  # only the enum's own labels ever leave this function
            queue.put_nowait(stage)

    task = asyncio.ensure_future(_answer(user_id, body, deps, on_stage))
    task.add_done_callback(lambda _t: queue.put_nowait(None))
    try:
        while (stage := await queue.get()) is not None:
            yield _event("stage", {"stage": stage.value})
        try:
            response = task.result()
        except GuidanceError as err:
            yield _event("error", {"code": err.code, "status": err.status, "detail": err.message})
            return
        yield _event("final", response.model_dump(mode="json"))
    finally:
        if not task.done():  # the client went away: stop the work
            task.cancel()


@router.post("/v1/private/chat", response_model=ChatResponse, responses=_STREAM_RESPONSE)
async def private_chat(
    body: PrivateChatRequest,
    user_id: UserId,
    deps: Annotated[PrivateDeps, Depends(get_private_chat_deps)],
    stream: Annotated[bool, Query(description="1 = server-sent events with stage labels")] = False,
) -> Any:
    if stream:
        return StreamingResponse(
            _stream(user_id, body, deps),
            media_type=EVENT_STREAM,
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    return await _answer(user_id, body, deps, None)
