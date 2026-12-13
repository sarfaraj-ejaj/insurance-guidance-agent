"""Public app: signed-out chat. Imports only the public knowledge path, never the private app."""

from fastapi import FastAPI

from guidance_api.chat import router as chat_router
from guidance_api.common import build_app


def create_public_app() -> FastAPI:
    app = build_app("public")
    app.include_router(chat_router)
    return app


app = create_public_app()
