"""Private app (signed-in, user-owned data). No routes yet in Slice 0."""

from fastapi import FastAPI

from guidance_api.common import build_app


def create_private_app() -> FastAPI:
    return build_app("private")


app = create_private_app()
