"""Public app. Must never import private-data code (guidance_db, guidance_llm)."""

from fastapi import FastAPI

from guidance_api.common import build_app


def create_public_app() -> FastAPI:
    return build_app("public")


app = create_public_app()
