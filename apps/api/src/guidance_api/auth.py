"""Auth routes (mobile OTP login, Slice 4). Private app only; the public app never imports this.

Security rules kept here (docs/SLICE-4.md): ``request`` answers the same 202 whatever happened;
``verify`` answers the same generic 401 for every failure; no phone number, code, token or cookie
value is ever logged or put in an error body; identity is only ever the verified session.
"""

import asyncio
import re
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from guidance_auth import (
    Decision,
    RequestCounts,
    VerifyCounts,
    consent_ok,
    decide_request,
    decide_verify,
    hash_code,
    hash_phone,
    mint_token,
    new_code,
    new_salt,
    normalise_phone_in,
    reauth_fresh,
    session_times,
    verify_code,
)
from guidance_core import AuthenticationError, ValidationError, get_logger
from guidance_db import SessionTimes as DbSessionTimes
from guidance_db import VerifyOutcome
from pydantic import BaseModel, Field

from guidance_api.deps import (
    SESSION_COOKIE,
    AuthRuntime,
    Caller,
    CurrentCaller,
    client_ip,
    extract_credential,
    get_runtime,
    resolve_credential,
    store_errors,
)
from guidance_api.documents import DocumentDeps, get_document_deps

log = get_logger("guidance_api")

router = APIRouter(prefix="/v1/auth")
Runtime = Annotated[AuthRuntime, Depends(get_runtime)]

GENERIC_CODE_ERROR = "The code is invalid or has expired."
_CODE = re.compile(r"[0-9]{6}")
_DUMMY_SALT = b"\x00" * 16
_DUMMY_CODE = "000000"


class RequestBody(BaseModel):
    phone: str = Field(max_length=32)


class Consent(BaseModel):
    version: str = Field(max_length=64)
    accepted: bool


class VerifyBody(BaseModel):
    phone: str = Field(max_length=32)
    code: str = Field(max_length=16)
    consent: Consent | None = None


class RequestAccepted(BaseModel):
    status: str
    retry_after: int


class VerifyOut(BaseModel):
    user_id: str
    new_user: bool
    expires_at: str
    token: str | None = None  # only for native clients (header X-Client: native)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _phone_or_422(raw: str) -> str:
    e164 = normalise_phone_in(raw)
    if e164 is None:
        raise ValidationError(
            "The phone number is not a valid Indian mobile number.", code="invalid_phone"
        )
    return e164


def _invalid_code() -> AuthenticationError:
    return AuthenticationError(GENERIC_CODE_ERROR, code="invalid_or_expired_code")


def _clear_cookie(response: Response, runtime: AuthRuntime) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        secure=runtime.secure_cookie,
        httponly=True,
        samesite="strict",
    )


def _require_session(caller: Caller) -> str:
    """Routes that act on a concrete session reject the development stub identity."""
    if caller.session is None:
        raise AuthenticationError("Authentication is required.")
    return caller.session.id


class ConsentInfo(BaseModel):
    version: str
    text_ref: str  # opaque reference to the consent text the legal owner controls


@router.get("/consent", response_model=ConsentInfo)
async def consent_info(response: Response, rt: Runtime) -> ConsentInfo:
    """Public, read-only: the consent version ``verify`` expects. No store, no log."""
    _no_store(response)
    version = rt.settings.consent_version
    return ConsentInfo(version=version, text_ref=f"consent/{version}")


# -- request ----------------------------------------------------------------------------------


@router.post("/otp/request", status_code=202, response_model=RequestAccepted)
async def request_otp(
    body: RequestBody, request: Request, response: Response, rt: Runtime
) -> RequestAccepted:
    e164 = _phone_or_422(body.phone)  # format only, before any state change
    now = rt.clock()
    limits = rt.limits
    phone_hash = hash_phone(e164, rt.phone_key)
    ip_hash = rt.hash_ip(client_ip(request, rt.settings.trusted_proxy_hops))
    with store_errors():
        raw = await rt.store.request_counts(phone_hash, ip_hash, now)
        decision = decide_request(
            RequestCounts(
                last_request_at=raw.last_request_at,
                number_last_hour=raw.number_last_hour,
                ip_last_hour=raw.ip_last_hour,
                global_today=raw.global_last_day,
            ),
            now,
            limits,
        )
        salt = new_salt()
        code = new_code()
        # The same hash work runs on every path so latency does not reveal the decision.
        code_hash = hash_code(code, salt, rt.pepper)
        if decision is Decision.ALLOW:
            await rt.store.create_challenge(
                phone_hash,
                salt,
                code_hash,
                now + timedelta(seconds=limits.otp_ttl_seconds),
                ip_hash,
                max_attempts=limits.max_attempts_per_challenge,
                now=now,
            )
            await rt.store.append_audit("otp_requested", None, ip_hash, "sent", at=now)
        else:
            await rt.store.append_audit("rate_limited", None, ip_hash, decision.value, at=now)
    if decision is Decision.ALLOW:
        try:
            await asyncio.to_thread(rt.sender.send, e164, code, purpose="login")
        except Exception as exc:  # the answer must not depend on delivery
            log.error("otp_send_failure type=%s", type(exc).__name__)
    log.info("otp_request decision=%s", decision.value)
    _no_store(response)
    return RequestAccepted(status="accepted", retry_after=limits.cooldown_seconds)


# -- verify -----------------------------------------------------------------------------------


@router.post("/otp/verify", response_model=VerifyOut, response_model_exclude_none=True)
async def verify_otp(
    body: VerifyBody, request: Request, response: Response, rt: Runtime
) -> VerifyOut:
    e164 = _phone_or_422(body.phone)
    now = rt.clock()
    limits = rt.limits
    phone_hash = hash_phone(e164, rt.phone_key)
    ip_hash = rt.hash_ip(client_ip(request, rt.settings.trusted_proxy_hops))
    code = body.code if _CODE.fullmatch(body.code) else "invalid"

    with store_errors():
        raw = await rt.store.verify_counts(phone_hash, ip_hash, now)
        decision = decide_verify(
            VerifyCounts(
                ip_attempts_in_window=raw.ip_attempts_last_15_min,
                number_failures_last_hour=raw.number_failed_last_hour,
                last_failure_at=raw.number_last_failure_at,
            ),
            now,
            limits,
        )
        if decision is not Decision.ALLOW:
            await rt.store.append_audit(
                "otp_locked" if decision is Decision.LOCKED else "rate_limited",
                None,
                ip_hash,
                decision.value,
                at=now,
            )
            log.info("otp_verify outcome=%s", decision.value)
            raise _invalid_code()

        compared = False

        def check(salt: bytes, stored: str) -> bool:
            nonlocal compared
            compared = True
            return verify_code(code, salt, rt.pepper, stored)

        outcome = await rt.store.verify_challenge(phone_hash, check, now)
        if not compared:
            verify_code(_DUMMY_CODE, _DUMMY_SALT, rt.pepper, "0" * 64)  # no challenge: same work
        if outcome is not VerifyOutcome.OK:
            await rt.store.append_audit("otp_failed", None, ip_hash, outcome.value, at=now)
            log.info("otp_verify outcome=%s", outcome.value)
            raise _invalid_code()

        consent_given = (
            body.consent is not None
            and body.consent.accepted
            and consent_ok(body.consent.version, rt.settings.consent_version)
        )
        user = await rt.store.get_or_create_user(
            phone_hash, rt.settings.consent_version if consent_given else None, now=now
        )
        if user.deleted_at is not None:
            # An earlier erasure was interrupted; finishing it is the "retry". The person signs
            # in again afterwards and gets a fresh, empty account.
            await _erase_account(request, rt, user.id)
            log.info("otp_verify outcome=erasure_completed")
            raise _invalid_code()
        if user.created and not consent_given:
            # Created only to learn it was new. Nothing is stored for it yet, so remove it again.
            # Only someone holding a valid code can reach this, so it is no enumeration oracle.
            await rt.store.erase_user(user.id, now=now)
            log.info("otp_verify outcome=consent_required")
            raise ValidationError(
                "Consent is required to create an account.", code="consent_required"
            )

        await _revoke_presented_session(request, rt)
        token, token_hash = mint_token()
        times = session_times(
            now, rt.settings.session_idle_hours, rt.settings.session_absolute_days
        )
        await rt.store.create_session(
            user.id,
            token_hash,
            DbSessionTimes(
                created_at=times.created_at,
                idle_expires_at=times.idle_expires_at,
                absolute_expires_at=times.absolute_expires_at,
                verified_at=times.verified_at,
            ),
            ip_hash,
        )
        await rt.store.append_audit("otp_verified", user.id, ip_hash, "ok", at=now)

    native = request.headers.get("x-client") == "native"
    if not native:
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int((times.absolute_expires_at - now).total_seconds()),
            path="/",
            secure=rt.secure_cookie,
            httponly=True,
            samesite="strict",
        )
    _no_store(response)
    log.info("otp_verify outcome=ok new_user=%s native=%s", user.created, native)
    return VerifyOut(
        user_id=user.id,
        new_user=user.created,
        expires_at=times.absolute_expires_at.isoformat(),
        token=token if native else None,
    )


async def _revoke_presented_session(request: Request, rt: AuthRuntime) -> None:
    """Re-verifying while holding a session replaces it (the old token stops working)."""
    credential = extract_credential(request)
    if credential is None:
        return
    row = await resolve_credential(rt, credential.token)
    if row is not None:
        await rt.store.revoke_session(row.id, now=rt.clock())


# -- session routes ---------------------------------------------------------------------------


@router.get("/me")
async def me(caller: CurrentCaller, response: Response) -> dict[str, str]:
    _no_store(response)
    return {"user_id": caller.user_id}


@router.post("/logout")
async def logout(caller: CurrentCaller, response: Response, rt: Runtime) -> dict[str, str]:
    session_id = _require_session(caller)
    now = rt.clock()
    with store_errors():
        await rt.store.revoke_session(session_id, now=now)
        await rt.store.append_audit("session_revoked", caller.user_id, None, "logout", at=now)
    _clear_cookie(response, rt)
    _no_store(response)
    return {"status": "logged_out"}


@router.post("/logout-all")
async def logout_all(caller: CurrentCaller, response: Response, rt: Runtime) -> dict[str, Any]:
    _require_session(caller)
    now = rt.clock()
    with store_errors():
        count = await rt.store.revoke_all(caller.user_id, now=now)
        await rt.store.append_audit("session_revoked", caller.user_id, None, "logout_all", at=now)
    _clear_cookie(response, rt)
    _no_store(response)
    return {"status": "logged_out", "sessions_revoked": count}


# -- erasure ----------------------------------------------------------------------------------


def _document_deps(request: Request) -> DocumentDeps:
    """The same dependency the document routes use, honouring test overrides."""
    getter = request.app.dependency_overrides.get(get_document_deps, get_document_deps)
    deps: DocumentDeps = getter()
    return deps


async def _erase_account(request: Request, rt: AuthRuntime, user_id: str) -> None:
    """Erasure order from docs/SLICE-4.md; every step is idempotent so a retry finishes it:
    mark deleted + revoke sessions, delete documents (blob first, then row, as the user),
    then delete the identity rows."""
    now = rt.clock()
    docs = _document_deps(request)
    with store_errors():
        await rt.store.begin_erasure(user_id, now)
        for summary in await docs.store.list(user_id):
            row = await docs.store.get(user_id, str(summary["id"]))
            if row is None:
                continue
            await asyncio.to_thread(docs.blobs.delete, str(row["blob_key"]))
            await docs.store.delete(user_id, str(row["id"]))
        await rt.store.erase_user(user_id, now=now)


@router.delete("/account")
async def delete_account(
    caller: CurrentCaller, request: Request, response: Response, rt: Runtime
) -> dict[str, str]:
    _require_session(caller)
    assert caller.session is not None
    if not reauth_fresh(caller.session.verified_at, rt.clock()):
        raise AuthenticationError("Please verify a new code to continue.", code="reauth_required")
    await _erase_account(request, rt, caller.user_id)
    _clear_cookie(response, rt)
    _no_store(response)
    log.info("account_deleted")
    return {"status": "deleted"}
