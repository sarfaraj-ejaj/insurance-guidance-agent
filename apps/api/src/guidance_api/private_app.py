"""Private app (signed-in, user-owned data). documents and private chat."""

from fastapi import FastAPI

from guidance_api.common import build_app
from guidance_api.documents import router as documents_router
from guidance_api.private_chat import router as private_chat_router


def create_private_app() -> FastAPI:
    app = build_app("private")
    app.include_router(documents_router)
    app.include_router(private_chat_router)
    return app


app = create_private_app()
