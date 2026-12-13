"""Private app (signed-in, user-owned data). No routes yet in Slice 0."""

from fastapi import FastAPI

from guidance_api.common import build_app
from guidance_api.documents import router as documents_router


def create_private_app() -> FastAPI:
    app = build_app("private")
    app.include_router(documents_router)
    return app


app = create_private_app()
