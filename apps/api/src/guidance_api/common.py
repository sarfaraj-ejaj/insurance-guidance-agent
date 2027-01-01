"""Shared middleware, error handling and health route for both apps."""

import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from guidance_core import (
    GuidanceError,
    SettingsError,
    TooManyRequestsError,
    get_logger,
    new_id,
    request_id_var,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

PROBLEM_JSON = "application/problem+json"
REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")

log = get_logger("guidance_api")

Service = Literal["public", "private", "library"]
_ORIGIN = re.compile(r"(https?)://([A-Za-z0-9.-]+)(:[0-9]{1,5})?")

BUSY_MESSAGE = "The assistant is busy right now. Please try again in a moment."
TIMEOUT_MESSAGE = "This took too long and was stopped. Please try again."
BUSY_RETRY_AFTER_S = 5


class BusyError(GuidanceError):
    """The single model slot has a full queue (503 with ``Retry-After``). Fixed text only."""

    code = "gateway_busy"
    status = 503
    retry_after_seconds = BUSY_RETRY_AFTER_S

    def __init__(self) -> None:
        super().__init__(BUSY_MESSAGE)


class RequestTimeoutError(GuidanceError):
    """A model call or the whole request ran out of time (504). Fixed text only."""

    code = "request_timeout"
    status = 504

    def __init__(self) -> None:
        super().__init__(TIMEOUT_MESSAGE)


def model_error(exc: BaseException) -> GuidanceError | None:
    """Map a gateway or timeout failure to its fixed API error; ``None`` for anything else.

    Matches on the stable ``code`` so the API needs no model-SDK import and never reads a message.
    """
    if isinstance(exc, TimeoutError) or getattr(exc, "code", None) == "gateway_timeout":
        return RequestTimeoutError()
    if getattr(exc, "code", None) == "gateway_busy":
        return BusyError()
    return None


def parse_origins(
    raw: str, *, require_https: bool, env_name: str = "GUIDANCE_ALLOWED_ORIGINS"
) -> tuple[str, ...]:
    """Comma-separated web origins (``https://app.example.org``) -> a tuple, or SettingsError.

    Only exact origins: no wildcard, path, query or fragment. Staging and production need https.
    TODO(libs/core): move this into ``Settings`` when that package can be changed.
    """
    out: list[str] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        m = _ORIGIN.fullmatch(item)
        if m is None or (require_https and m.group(1) != "https"):
            raise SettingsError(f"{env_name} has an entry that is not an allowed origin")
        origin = item.lower()
        if origin not in out:
            out.append(origin)
    return tuple(out)


Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


def problem_response(
    *,
    status: int,
    code: str,
    title: str,
    detail: str,
    instance: str,
    request_id: str | None,
    errors: list[dict[str, str]] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"urn:guidance:error:{code}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
        "request_id": request_id,
    }
    if errors is not None:
        body["errors"] = errors
    headers = {REQUEST_ID_HEADER: request_id} if request_id else {}
    headers.update(extra_headers or {})
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers or None)


def _internal_error(path: str, request_id: str | None) -> JSONResponse:
    return problem_response(
        status=500,
        code="internal_error",
        title="Internal Server Error",
        detail="An unexpected error occurred.",
        instance=path,
        request_id=request_id,
    )


class RequestIdMiddleware:
    """Accept or generate X-Request-ID, set the context var, echo the header.

    Also turns unhandled exceptions into a generic problem+json 500 here, inside the
    request-id scope, so the 500 carries the id too.
    """

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = ""
        for key, value in scope["headers"]:
            if key == b"x-request-id":
                incoming = value.decode("latin-1")
                break
        request_id = incoming if _VALID_REQUEST_ID.fullmatch(incoming) else new_id("req")
        token = request_id_var.set(request_id)
        started = False

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # Class name only: messages may contain user or document text.
            log.error("unhandled_exception type=%s", type(exc).__name__)
            if started:
                raise
            response = _internal_error(scope["path"], request_id)
            await response(scope, receive, send_wrapper)
        finally:
            request_id_var.reset(token)


async def _guidance_error_handler(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, GuidanceError)
    return problem_response(
        status=exc.status,
        code=exc.code,
        title=exc.code.replace("_", " ").capitalize(),
        detail=exc.message,
        instance=request.url.path,
        request_id=request_id_var.get(),
        extra_headers=(
            {"Retry-After": str(max(1, exc.retry_after_seconds))}
            if isinstance(exc, TooManyRequestsError | BusyError)
            else None
        ),
    )


async def _validation_error_handler(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    # Field names and error kinds only: never the submitted values.
    errors = [
        {"field": ".".join(str(p) for p in e["loc"]), "type": str(e["type"])} for e in exc.errors()
    ]
    return problem_response(
        status=422,
        code="validation_error",
        title="Validation error",
        detail="The request did not pass validation.",
        instance=request.url.path,
        request_id=request_id_var.get(),
        errors=errors,
    )


async def _http_error_handler(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    # Unknown routes etc. A fixed 404/405 text; never echo exc.detail.
    status = exc.status_code
    if status == 404:
        code, title, detail = "not_found", "Not found", "The requested resource was not found."
    elif status == 405:
        code, title, detail = "method_not_allowed", "Method not allowed", "Method not allowed."
    else:
        code, title, detail = "http_error", "HTTP error", "The request could not be processed."
    return problem_response(
        status=status,
        code=code,
        title=title,
        detail=detail,
        instance=request.url.path,
        request_id=request_id_var.get(),
    )


def install_common(app: FastAPI, service: Service) -> None:
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(GuidanceError, _guidance_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": service}


def build_app(service: Service) -> FastAPI:
    app = FastAPI(
        title=f"Insurance guidance ({service})",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    install_common(app, service)
    return app
