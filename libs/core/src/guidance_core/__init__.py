"""Shared foundations: settings, logging, errors, ids."""

from guidance_core.errors import (
    AuthenticationError,
    GuidanceError,
    NotFoundError,
    PermissionDeniedError,
    TooManyRequestsError,
    ValidationError,
)
from guidance_core.ids import new_id
from guidance_core.logging import configure_logging, get_logger, request_id_var
from guidance_core.settings import Settings, SettingsError, get_settings

__all__ = [
    "AuthenticationError",
    "GuidanceError",
    "NotFoundError",
    "PermissionDeniedError",
    "Settings",
    "SettingsError",
    "TooManyRequestsError",
    "ValidationError",
    "configure_logging",
    "get_logger",
    "get_settings",
    "new_id",
    "request_id_var",
]
