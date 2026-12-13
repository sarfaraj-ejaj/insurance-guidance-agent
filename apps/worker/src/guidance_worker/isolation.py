"""Run PDF parsing in a separate process with a hard time limit.

A hostile PDF can loop or exhaust memory inside the parser. The parent only waits for a result on
a pipe; on timeout it kills the child, so the worker itself can never hang on a document.

Bounds (also enforced inside the child, before anything is sent back):

- ``MAX_PAGES``: pages kept (the upload limit is 40; more means a validation mismatch).
- ``MAX_TOTAL_CHARS``: total extracted characters kept (400 000 is far above a 40 page policy).
- ``PARSE_TIMEOUT_S``: default wall-clock limit (60 s).
- ``MEMORY_LIMIT_BYTES``: address-space limit for the child where the OS supports it (1.5 GiB).
"""

import multiprocessing as mp
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from guidance_ingestion import ExtractedDocument, NoTextLayer, PageText, extract_text

MAX_PAGES = 40
MAX_TOTAL_CHARS = 400_000
PARSE_TIMEOUT_S = 60.0
MEMORY_LIMIT_BYTES = 1_536 * 1024 * 1024

ParseFn = Callable[[bytes, str], ExtractedDocument]


@dataclass(frozen=True)
class ParseOutcome:
    """``kind``: ok | no_text | unreadable | timeout | error. Only ``ok`` carries ``doc``."""

    kind: str
    doc: ExtractedDocument | None = None
    truncated: bool = False
    error_class: str | None = None


def bound(doc: ExtractedDocument) -> tuple[ExtractedDocument, bool]:
    """Apply the page and character caps; returns (bounded document, truncated?)."""
    pages: list[PageText] = []
    used = 0
    truncated = len(doc.pages) > MAX_PAGES
    for page in doc.pages[:MAX_PAGES]:
        room = MAX_TOTAL_CHARS - used
        if room <= 0:
            truncated = True
            break
        text = page.text[:room]
        truncated = truncated or len(text) < len(page.text)
        used += len(text)
        pages.append(PageText(page.number, text))
    return ExtractedDocument(pages), truncated


def _limit_memory() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ImportError, ValueError, OSError):
        pass  # not available on this platform; the time limit still applies


def _child(conn: Any, parse: ParseFn, data: bytes, content_type: str) -> None:
    try:
        _limit_memory()
        try:
            doc, truncated = bound(parse(data, content_type))
            conn.send(ParseOutcome("ok", doc, truncated))
        except NoTextLayer:
            conn.send(ParseOutcome("no_text"))
        except MemoryError:
            conn.send(ParseOutcome("error", error_class="MemoryError"))
        except Exception as exc:  # parser errors: only the class name leaves the child
            kind = "unreadable" if type(exc).__name__ == "UnreadableDocument" else "error"
            conn.send(ParseOutcome(kind, error_class=type(exc).__name__))
    finally:
        conn.close()


def parse_isolated(
    data: bytes,
    content_type: str,
    *,
    timeout_s: float = PARSE_TIMEOUT_S,
    parse: ParseFn = extract_text,
    start_method: str | None = None,
) -> ParseOutcome:
    """Blocking; call from a thread. ``spawn`` by default (safe with threads and DB engines)."""
    ctx: Any = mp.get_context(start_method or "spawn")
    recv, send = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(send, parse, data, content_type), daemon=True)
    proc.start()
    send.close()
    try:
        if not recv.poll(timeout_s):
            return ParseOutcome("timeout")
        try:
            outcome = recv.recv()
        except (EOFError, OSError):  # child died (memory limit, crash) without answering
            return ParseOutcome("error", error_class="ChildDied")
        return outcome if isinstance(outcome, ParseOutcome) else ParseOutcome("error")
    finally:
        recv.close()
        if proc.is_alive():
            proc.kill()
        proc.join(5)
