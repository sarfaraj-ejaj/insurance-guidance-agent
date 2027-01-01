"""Create and disable library staff accounts: a command on the server, with the owner database
role. The person types their own password at the terminal; it is never an argument.

``python -m guidance_api staff create --username U --display-name "A Person" --role preparer``
"""

import argparse
import asyncio
import getpass
import re
import sys
from collections.abc import Callable

from guidance_auth import (
    hash_password,
    new_totp_secret,
    password_problem,
    totp_secret_base32,
    totp_uri,
)
from guidance_core import get_settings
from guidance_db.library_store import (
    LibraryError,
    PgStaffStore,
    create_staff_user,
    disable_staff_user,
)
from guidance_db.session import make_engine
from sqlalchemy import Engine

_USERNAME = re.compile(r"[a-z0-9._-]{3,64}")
ISSUER = "Guidance library"


def create_staff(
    engine: Engine,
    *,
    username: str,
    display_name: str,
    role: str,
    read_password: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> str:
    """Returns the staff id. Prints the authenticator enrolment link once."""
    if _USERNAME.fullmatch(username) is None:
        raise SystemExit("The username must be 3 to 64 of a-z, 0-9, dot, dash, underscore.")
    password = read_password("Password: ")
    problem = password_problem(password, username=username)
    if problem is not None:
        raise SystemExit(f"Password refused: {problem}")
    if read_password("Password again: ") != password:
        raise SystemExit("The passwords differ.")
    secret = new_totp_secret()
    try:
        staff_id = create_staff_user(
            engine,
            username=username,
            display_name=display_name,
            role=role,
            password_hash=hash_password(password),
            totp_secret=totp_secret_base32(secret),
        )
    except LibraryError:
        raise SystemExit("The account was not created. Is the username taken?") from None
    out("Add this to an authenticator app now. It is not shown again.")
    out(totp_uri(secret, username, issuer=ISSUER))
    out(f"Created {role} account {staff_id}.")
    return staff_id


def disable_staff(engine: Engine, username: str) -> None:
    row = asyncio.run(PgStaffStore(engine).get_by_username(username))
    if row is None:
        raise SystemExit("No active account has that username.")
    disable_staff_user(engine, row["id"])


def run(args: argparse.Namespace) -> None:
    engine = make_engine(get_settings().database_url)  # the owner role
    if args.action == "disable":
        disable_staff(engine, args.username)
        print("Disabled.")
        return
    if not sys.stdin.isatty():
        raise SystemExit("Run this at a terminal: the person types their own password.")
    create_staff(engine, username=args.username, display_name=args.display_name, role=args.role)
