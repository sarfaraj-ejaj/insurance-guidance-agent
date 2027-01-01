"""Library app: staff only, its own port, never proxied publicly (Slice 9, D7).

Bind it to localhost or an internal network. It shares no session, cookie or route with the public
and private apps. ``GUIDANCE_LIBRARY_WEB_DIR`` names the built staff screens to serve. Importing
this module needs no database, disk or model.
"""

import os
from collections.abc import Callable, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from guidance_core import Settings, SettingsError, get_settings, request_id_var
from guidance_db.library_store import LibraryError
from guidance_documents import BlobStore
from guidance_llm import ModelGateway
from guidance_orchestration.staff_flow import StaffStore
from starlette.responses import Response

from guidance_api.common import Receive, Scope, Send, build_app, parse_origins, problem_response
from guidance_api.library import router as library_router
from guidance_api.library_auth import router as auth_router
from guidance_api.library_runtime import LibraryRuntime
from guidance_api.library_web import WEB_DIR_ENV, StaticScreens, checked_web_dir

ORIGINS_ENV = "GUIDANCE_LIBRARY_ALLOWED_ORIGINS"
DATABASE_ENV = "GUIDANCE_LIBRARY_DATABASE_URL"
DEV_ORIGINS = ("http://localhost:8002", "http://127.0.0.1:8002")
_STATUS = {"not_found": 404, "not_allowed": 403, "invalid": 422}
_DETAILS = {
    "not_found": "Not found.",
    "not_allowed": "This account may not do that.",
    "invalid": "The value or file was refused.",
    "wrong_state": "The version is not in a state that allows this.",
    "same_person": "A different person has to approve this version.",
    "stale_content": "The version has changed since you read it. Load it again.",
    "unchecked_pages": "Not every passage has been marked as checked.",
    "missing_effective_date": "The version has no start date.",
    "overlap": "The dates overlap another published version.",
    "no_passages": "The version has no passages to publish.",
    "unsupported_script": "A passage is empty or mostly in an unsupported script.",
    "missing_clause_ref": "A passage has no clause number or page.",
    "embedding_unavailable": "The text could not be indexed. Try again.",
}
_HEADERS = ((b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"))


class _NoStore:
    """Staff responses are never cached or sniffed."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *_HEADERS]
            await send(message)

        await self.app(scope, receive, send_wrapper if scope["type"] == "http" else send)


async def _library_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, LibraryError)
    return problem_response(
        status=_STATUS.get(exc.code, 409),
        code=exc.code,
        title=exc.code.replace("_", " ").capitalize(),
        detail=_DETAILS.get(exc.code, "The request was refused."),
        instance=request.url.path,
        request_id=request_id_var.get(),
    )


def create_library_app(
    *,
    settings: Settings | None = None,
    store: Any = None,
    staff_store: StaffStore | None = None,
    blobs: BlobStore | None = None,
    gateway: ModelGateway | None = None,
    clock: Callable[[], datetime] | None = None,
    allowed_origins: tuple[str, ...] | None = None,
    web_dir: Path | None = None,
) -> FastAPI:
    # Re-validate even an injected instance: a model built without validation must not boot.
    settings = Settings.model_validate((settings or get_settings()).model_dump())
    dev = settings.env in ("local", "test")
    if not dev and store is None and not os.environ.get(DATABASE_ENV):
        raise SettingsError(f"{DATABASE_ENV} is required outside local and test")
    if allowed_origins is None:
        configured = parse_origins(
            os.environ.get(ORIGINS_ENV, ""), require_https=not dev, env_name=ORIGINS_ENV
        )
        allowed_origins = (*DEV_ORIGINS, *configured) if dev else configured
    app = build_app("library")
    app.state.library = LibraryRuntime(
        settings=settings,
        allowed_origins=allowed_origins,
        clock=clock or (lambda: datetime.now(UTC)),
        injected_store=store,
        injected_staff_store=staff_store,
        injected_blobs=blobs,
        injected_gateway=gateway,
    )
    app.add_middleware(_NoStore)
    if web_dir is None and os.environ.get(WEB_DIR_ENV):
        web_dir = Path(os.environ[WEB_DIR_ENV])
    if web_dir is not None:  # added last, so it runs first: files get their own cache header
        app.add_middleware(StaticScreens, root=checked_web_dir(web_dir))
    app.add_exception_handler(LibraryError, _library_error)
    app.include_router(auth_router)
    app.include_router(library_router)
    return app


app = create_library_app()
