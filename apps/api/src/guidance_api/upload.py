"""Bounded reading of an uploaded file body (document and library uploads)."""

from fastapi import Request
from guidance_documents import UploadRejected


async def read_body(request: Request, max_bytes: int) -> bytes:
    """Stream the body, stopping at ``max_bytes + 1`` so oversize never buffers unbounded.

    A declared length over the limit is refused at once (``too_large``).
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise UploadRejected("too_large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        remaining = max_bytes + 1 - total
        chunks.append(chunk[:remaining])
        total += min(len(chunk), remaining)
        if total > max_bytes:
            break
    return b"".join(chunks)
