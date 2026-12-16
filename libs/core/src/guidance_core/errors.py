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


class AuthenticationError(GuidanceError):
    """No valid credentials. Keep the message generic; never say which part was wrong."""

    code = "unauthenticated"
    status = 401

    def __init__(
        self, message: str = "Authentication required.", *, code: str | None = None
    ) -> None:
        super().__init__(message, code=code)


class TooManyRequestsError(GuidanceError):
    """Rate limited. The API should send ``Retry-After: retry_after_seconds``."""

    code = "too_many_requests"
    status = 429

    def __init__(
        self,
        message: str = "Too many requests.",
        *,
        retry_after_seconds: int = 60,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_seconds = retry_after_seconds
