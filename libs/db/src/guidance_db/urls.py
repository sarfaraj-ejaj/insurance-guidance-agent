import os

from guidance_core.settings import get_settings
from sqlalchemy.engine import make_url

APP_ROLE = "guidance_app"
APP_PASSWORD = "guidance_app"  # local development only  # noqa: S105
PUBLIC_ROLE = "guidance_public"
PUBLIC_PASSWORD = "guidance_public"  # local development only  # noqa: S105


def derive_app_url(owner_url: str) -> str:
    """Same server and database as the owner URL, but the restricted app role."""
    url = make_url(owner_url).set(username=APP_ROLE, password=APP_PASSWORD)
    return url.render_as_string(hide_password=False)


def get_app_database_url() -> str:
    """URL the application connects with (never the owner role)."""
    explicit = os.environ.get("GUIDANCE_APP_DATABASE_URL")
    if explicit:
        return explicit
    return derive_app_url(get_settings().database_url)


def derive_public_url(owner_url: str) -> str:
    """Same server and database as the owner URL, but the read-only public role."""
    url = make_url(owner_url).set(username=PUBLIC_ROLE, password=PUBLIC_PASSWORD)
    return url.render_as_string(hide_password=False)


def get_public_database_url() -> str:
    """URL the public (signed-out) app connects with: SELECT on public knowledge only."""
    explicit = os.environ.get("GUIDANCE_PUBLIC_DATABASE_URL")
    if explicit:
        return explicit
    return derive_public_url(get_settings().database_url)


WORKER_ROLE = "guidance_worker"
WORKER_PASSWORD = "guidance_worker"  # local development only  # noqa: S105


def derive_worker_url(owner_url: str) -> str:
    """Same server and database as the owner URL, but the background worker role."""
    url = make_url(owner_url).set(username=WORKER_ROLE, password=WORKER_PASSWORD)
    return url.render_as_string(hide_password=False)


def get_worker_database_url() -> str:
    """URL the ingestion worker connects with (may claim jobs; private rows need a user)."""
    explicit = os.environ.get("GUIDANCE_WORKER_DATABASE_URL")
    if explicit:
        return explicit
    return derive_worker_url(get_settings().database_url)
