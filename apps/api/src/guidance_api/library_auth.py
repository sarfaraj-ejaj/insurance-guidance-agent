"""Staff sign-in for the library app: its own cookie, CSRF rule and sessions.

Nothing here reads a customer credential, and the customer apps never import this module. Cookie
only (no bearer tokens). Never logs usernames, passwords, codes or tokens.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from guidance_core import AuthenticationError, PermissionDeniedError
from guidance_orchestration.staff_flow import StaffSession
from pydantic import BaseModel, ConfigDict, Field

from guidance_api.library_runtime import STAFF_COOKIE, LibraryRuntime

CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "guidance"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_library(request: Request) -> LibraryRuntime:
    return request.app.state.library


Runtime = Annotated[LibraryRuntime, Depends(get_library)]


def check_csrf(request: Request) -> None:
    """State-changing methods: the custom header AND an allowed Origin."""
    if request.method in SAFE_METHODS:
        return
    origin = request.headers.get("origin")
    if (
        request.headers.get(CSRF_HEADER) != CSRF_VALUE
        or origin is None
        or origin not in get_library(request).allowed_origins
    ):
        raise PermissionDeniedError("The request was refused.", code="csrf_failed")


async def current_staff(request: Request, rt: Runtime) -> StaffSession:
    token = request.cookies.get(STAFF_COOKIE)
    if token is None:
        raise AuthenticationError("Authentication is required.")
    check_csrf(request)
    session = await rt.staff_auth.resolve(token)
    if session is None:
        raise AuthenticationError("Authentication is required.")
    return session


Staff = Annotated[StaffSession, Depends(current_staff)]


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)
    code: str = Field(min_length=1, max_length=10)


class StaffOut(BaseModel):
    staff_id: str
    role: str
    display_name: str


class LoginOut(StaffOut):
    idle_expires_at: datetime
    absolute_expires_at: datetime


router = APIRouter(prefix="/library/auth")


@router.post("/login", response_model=LoginOut)
async def login(body: LoginRequest, request: Request, response: Response, rt: Runtime) -> LoginOut:
    check_csrf(request)
    # The socket peer: this app is never behind a public proxy.
    ip = request.client.host if request.client else "unknown"
    result = await rt.staff_auth.login(
        username=body.username, password=body.password, code=body.code, ip=ip
    )
    response.set_cookie(
        STAFF_COOKIE,
        result.token,
        max_age=int((result.absolute_expires_at - rt.clock()).total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return LoginOut(
        staff_id=result.staff_id,
        role=result.role,
        display_name=result.display_name,
        idle_expires_at=result.idle_expires_at,
        absolute_expires_at=result.absolute_expires_at,
    )


@router.get("/session", response_model=StaffOut)
async def session(staff: Staff) -> StaffOut:
    return StaffOut(staff_id=staff.staff_id, role=staff.role, display_name=staff.display_name)


@router.post("/logout", status_code=204)
async def logout(request: Request, staff: Staff, rt: Runtime) -> Response:
    await rt.staff_auth.logout(request.cookies[STAFF_COOKIE])
    response = Response(status_code=204)
    response.delete_cookie(STAFF_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return response
