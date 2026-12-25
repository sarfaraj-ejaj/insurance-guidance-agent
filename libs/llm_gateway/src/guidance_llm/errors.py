from guidance_core.errors import GuidanceError


class GatewayError(GuidanceError):
    """The model backend failed or answered unusably."""

    code = "gateway_error"
    status = 502


class GatewayTimeout(GatewayError):
    code = "gateway_timeout"
    status = 504


class GatewayBusy(GatewayError):
    """Too many calls already waiting for the single GPU slot; try again in a moment."""

    code = "gateway_busy"
    status = 503
