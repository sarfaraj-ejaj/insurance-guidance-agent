"""Entry point of the limited parsing process (see ``isolation``). Never calls a model.

stdin: pickled ``(sys.path, job_dir, budget_s)`` then ``(parse, ocr, data,
content_type, limits)``, both
from the parent. stdout and stderr are discarded; the answer goes to a JSON file in ``job_dir``.
Only error class names leave this process, never messages.
"""

import contextlib
import json
import os
import pickle
import resource
import signal
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from guidance_domain import TextSource
from guidance_ingestion import (
    ExtractedDocument,
    OcrEngine,
    OcrTimeout,
    OcrUnavailable,
    TesseractOcr,
    UnreadableDocument,
    Word,
    extract_text,
)

from guidance_worker import isolation


class _Marked:
    """Tells the parent that OCR has started, so that the document budget applies."""

    def __init__(self, engine: OcrEngine, marker: Path) -> None:
        self._engine = engine
        self._marker = marker

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        self._marker.touch()
        return self._engine.read(png, lang=lang, timeout_s=timeout_s)

    def detect_script(self, png: bytes, *, timeout_s: float) -> tuple[str, float] | None:
        detect = getattr(self._engine, "detect_script", None)
        return detect(png, timeout_s=timeout_s) if detect else None


def _limit(kind: int, value: int) -> None:
    _, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(kind, (value, value))


def _apply_limits(budget_s: float) -> None:
    _limit(resource.RLIMIT_AS, isolation.MEMORY_LIMIT_BYTES)
    _limit(resource.RLIMIT_CPU, max(1, int(budget_s)))
    _limit(resource.RLIMIT_FSIZE, isolation.MAX_FILE_BYTES)
    _limit(resource.RLIMIT_NOFILE, isolation.MAX_OPEN_FILES)
    _limit(resource.RLIMIT_CORE, 0)  # a core dump would contain the document
    # Should the worker die, nobody else would end this group before the job is reclaimed.
    signal.signal(signal.SIGALRM, lambda *_: os.killpg(0, signal.SIGKILL))
    signal.alarm(int(budget_s) + 30)


def _run(request: Any, job_dir: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": "error", "pages": None}
    try:
        parse, ocr, data, content_type, limits = request.load()
        engine = ocr or TesseractOcr(temp_dir=str(job_dir))
        if parse is None:
            marked = _Marked(engine, job_dir / isolation.OCR_MARKER)
            doc = extract_text(data, content_type, ocr=marked, limits=limits)
        else:
            doc = parse(data, content_type)
        if limits is None:
            doc, truncated = isolation.bound(doc)
        else:
            doc, truncated = isolation.bound(doc, limits.max_pages, limits.max_chars)
            doc = ExtractedDocument([replace(p, words=()) for p in doc.pages])
        version = getattr(engine, "version", None)
        if version and any(p.source is TextSource.ocr for p in doc.pages):
            with contextlib.suppress(Exception):
                out["engine"] = version()
        out.update(kind="ok", truncated=truncated, pages=_pages(doc))
    except OcrTimeout:
        out["kind"] = "ocr_timeout"
    except OcrUnavailable:
        out["kind"] = "ocr_unavailable"
    except UnreadableDocument as exc:
        out.update(kind="unreadable", error_class=type(exc).__name__)
    except BaseException as exc:  # noqa: BLE001 - only the class name leaves the child
        out["error_class"] = type(exc).__name__
    return out


def _pages(doc: ExtractedDocument) -> list[dict[str, Any]]:
    return [asdict(p) for p in doc.pages]


def main() -> None:
    request = sys.stdin.buffer
    path, job_dir, budget_s = pickle.load(request)  # noqa: S301 - from the parent
    sys.path[:] = [p for p in path if p]  # as multiprocessing "spawn" does
    _apply_limits(budget_s)
    out = _run(pickle.Unpickler(request), Path(job_dir))  # noqa: S301 - from the parent
    (Path(job_dir) / isolation.RESULT_NAME).write_text(json.dumps(out), "utf-8")


if __name__ == "__main__":
    main()
