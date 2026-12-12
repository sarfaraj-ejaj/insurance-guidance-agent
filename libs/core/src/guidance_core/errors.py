class GuidanceError(Exception):
    """Base error. ``code`` is a stable machine string, ``message`` is safe to show."""

    code: str = "internal_error"
    status: int = 500

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class NotFoundError(GuidanceError):
    """Unknown OR not yours: never answer 403 for ownership."""

    code = "not_found"
    status = 404


class ValidationError(GuidanceError):
    code = "validation_error"
    status = 422


class PermissionDeniedError(GuidanceError):
    """Role checks only, not ownership."""

    code = "permission_denied"
    status = 403
