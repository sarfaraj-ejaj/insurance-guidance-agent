"""The staff screens, served by the library app on its own origin (Slice 9, D7).

The folder of the built bundle is a setting; without it nothing is served. Only GET and HEAD, only
files inside that folder, never anything under ``/library`` (the API) or ``/healthz``. The security
headers are those of the web dev server (Slice 8, D9); a test keeps the two equal.
"""

from pathlib import Path
from types import MappingProxyType
from typing import Any

from guidance_core import SettingsError
from starlette.responses import FileResponse

from guidance_api.common import Receive, Scope, Send

WEB_DIR_ENV = "GUIDANCE_LIBRARY_WEB_DIR"
SECURITY_HEADERS = MappingProxyType(
    {
        "Content-Security-Policy": "; ".join(
            (
                "default-src 'none'",
                "script-src 'self'",
                "style-src 'self'",
                "img-src 'self'",
                "connect-src 'self'",
                "font-src 'self'",
                "form-action 'self'",
                "base-uri 'none'",
                "frame-ancestors 'none'",
                "object-src 'none'",
            )
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "camera=(self), geolocation=(), microphone=()",
    }
)
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


def checked_web_dir(path: Path) -> Path:
    root = path.resolve()
    if not (root / "index.html").is_file():
        raise SettingsError(f"{WEB_DIR_ENV} has no index.html: build the web bundles first")
    return root


class StaticScreens:
    """Answers for a file of the bundle; everything else goes to the API unchanged."""

    def __init__(self, app: Any, root: Path) -> None:
        self.app = app
        self.root = root

    def _file(self, path: str) -> Path | None:
        """``path`` is already percent-decoded."""
        if path == "/healthz" or path == "/library" or path.startswith("/library/"):
            return None
        if "\0" in path or "\\" in path or ".." in path.split("/"):
            return None
        if path.endswith("/"):
            path += "index.html"
        try:
            file = (self.root / path.lstrip("/")).resolve()
            if file.is_relative_to(self.root) and file.is_file():
                return file
        except OSError:  # e.g. a name too long for the file system
            pass
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in ("GET", "HEAD"):
            file = self._file(scope["path"])
            if file is not None:
                response = FileResponse(
                    file,
                    media_type=_TYPES.get(file.suffix, "application/octet-stream"),
                    headers={**SECURITY_HEADERS, "Cache-Control": "no-cache"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
