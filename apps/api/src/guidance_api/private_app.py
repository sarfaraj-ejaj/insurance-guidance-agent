"""Private app (signed-in, user-owned data): auth, documents and private chat.

The factory refuses to start (raises) when the settings are unsafe or the OTP sender is not
allowed for the environment. Dependencies are injectable and lazy: importing this module needs
neither a database nor a disk.
"""

import os
from collections.abc import Callable
from datetime import datetime

from fastapi import FastAPI
from guidance_auth import ConsoleOtpSender, InMemoryOtpSender, OtpSender, assert_sender_allowed
from guidance_core import Settings, SettingsError, get_settings

from guidance_api.auth import router as auth_router
from guidance_api.claims import router as claims_router
from guidance_api.common import build_app, parse_origins
from guidance_api.deps import DEV_ENVS, LOCAL_ORIGINS, AuthRuntime, AuthStoreLike, utc_now
from guidance_api.documents import router as documents_router
from guidance_api.expenses import router as expenses_router
from guidance_api.private_chat import router as private_chat_router

ORIGINS_ENV = "GUIDANCE_ALLOWED_ORIGINS"


def build_sender(settings: Settings) -> OtpSender:
    if settings.otp_sender == "console":
        return ConsoleOtpSender()
    if settings.otp_sender == "memory":
        return InMemoryOtpSender()
    raise SettingsError("otp_sender is not a known sender")


def create_private_app(
    *,
    settings: Settings | None = None,
    auth_store: AuthStoreLike | None = None,
    sender: OtpSender | None = None,
    clock: Callable[[], datetime] | None = None,
    allowed_origins: tuple[str, ...] | None = None,
) -> FastAPI:
    # Re-validate even an injected instance: a model built without validation must not boot.
    settings = Settings.model_validate((settings or get_settings()).model_dump())
    sender = sender if sender is not None else build_sender(settings)
    assert_sender_allowed(settings.env, sender)
    if allowed_origins is None:
        dev = settings.env in DEV_ENVS
        configured = parse_origins(os.environ.get(ORIGINS_ENV, ""), require_https=not dev)
        allowed_origins = (*LOCAL_ORIGINS, *configured) if dev else configured
    app = build_app("private")
    app.state.auth = AuthRuntime(
        settings=settings,
        sender=sender,
        clock=clock or utc_now,
        allowed_origins=allowed_origins,
        store_factory=(lambda: auth_store) if auth_store is not None else None,
    )
    app.include_router(auth_router)
    app.include_router(documents_router)
    app.include_router(private_chat_router)
    app.include_router(claims_router)
    app.include_router(expenses_router)
    return app


app = create_private_app()
