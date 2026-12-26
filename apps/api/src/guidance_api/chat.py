"""Public chat route. Thin: validate, call one orchestration function, return the result.

Never log or return the question or answer text.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from guidance_core import GuidanceError, get_logger, new_id, request_id_var
from guidance_domain import DEFAULT_DISCLAIMER, Answer, Behaviour
from guidance_llm import ModelGateway, create_gateway
from guidance_orchestration import SearchRetriever, answer_public_question, build_public_retriever
from pydantic import BaseModel, Field, StringConstraints

log = get_logger("guidance_api")


class ServiceUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


UNAVAILABLE = "The assistant is temporarily unavailable. Please try again later."


class ChatRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


class ChatResponse(BaseModel):
    behaviour: Behaviour
    answer: Answer | None
    message: str
    disclaimer: str
    request_id: str
    # Structured copies of notices already inside ``message`` and ``disclaimer`` (additive).
    notices: list[str] = Field(default_factory=list)
    scan_notice: bool = False  # True when the answer rests on text read from a scan


@dataclass(frozen=True)
class ChatDeps:
    gateway: ModelGateway
    retriever: SearchRetriever


_deps_cache: list[ChatDeps] = []


def _build_deps() -> ChatDeps:
    gateway = create_gateway()
    return ChatDeps(gateway, build_public_retriever(gateway=gateway))


def get_chat_deps() -> ChatDeps:
    """Built on first request, never at import time. Tests override this dependency."""
    if not _deps_cache:
        try:
            _deps_cache.append(_build_deps())
        except Exception as exc:
            log.error("chat_wiring_failure type=%s", type(exc).__name__)
            raise ServiceUnavailableError(UNAVAILABLE) from None
    return _deps_cache[0]


router = APIRouter()


@router.post("/v1/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest, deps: Annotated[ChatDeps, Depends(get_chat_deps)], request: Request
) -> ChatResponse:
    request_id = request_id_var.get() or new_id("req")
    try:
        result = await answer_public_question(
            body.question,
            signed_in=False,
            gateway=deps.gateway,
            retriever=deps.retriever,
            request_id=request_id,
        )
    except Exception as exc:
        log.error("chat_failure type=%s", type(exc).__name__)
        raise ServiceUnavailableError(UNAVAILABLE) from None
    return ChatResponse(
        behaviour=result.behaviour,
        answer=result.answer,
        message=result.message,
        disclaimer=result.answer.disclaimer if result.answer else DEFAULT_DISCLAIMER,
        request_id=request_id,
    )
