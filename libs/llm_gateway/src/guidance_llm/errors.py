from guidance_core.errors import GuidanceError


class GatewayError(GuidanceError):
    """The model backend failed or answered unusably."""

    code = "gateway_error"
    status = 502


class GatewayTimeout(GatewayError):
    code = "gateway_timeout"
    status = 504
