"""Run document parsing and OCR in a separate, limited process.

Uploads are hostile input. Each job gets:

- a new process image (``exec``) with an empty environment except ``PATH``, locale,
  ``OMP_THREAD_LIMIT=1`` and ``TMPDIR``: no database URL, no secrets;
- its own session, so that the whole group (``tesseract`` included) is killed when the job ends,
  times out or crashes;
- a private directory (mode 0700) for temporary files, removed by the parent in ``finally``;
- resource limits (below) and a wall-clock limit;
- a result that comes back as size-capped JSON, so that a subverted child cannot make the parent
  unpickle anything.

Limits:

- ``PARSE_TIMEOUT_S`` (60 s): documents that are only read from their text layer.
- ``DOCUMENT_BUDGET_S`` (10 min): the whole document, once the OCR engine has been called. It must
  stay well below the queue's stale-job reclaim time (20 min).
- ``MAX_PAGES`` / ``MAX_TOTAL_CHARS``: pages and characters kept.
- Library jobs pass their own ``limits`` and a 60 minute budget (``library``).
- ``MEMORY_LIMIT_BYTES`` (1.5 GiB address space), ``MAX_FILE_BYTES`` (64 MiB per file written),
  ``MAX_OPEN_FILES`` (128), CPU seconds equal to the document budget, no core dumps.

Not covered: the child can still use the network and read what this user can read. That needs a
separate unprivileged container.
"""

import contextlib
import json
import os
import pickle
import shutil
import signal
import stat
import subprocess  # noqa: S404 - fixed argument list, no shell
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from guidance_domain import PageQuality, TextSource
from guidance_ingestion import ExtractedDocument, ExtractLimits, OcrEngine, PageText, Word

MAX_PAGES = 40
MAX_TOTAL_CHARS = 400_000
PARSE_TIMEOUT_S = 60.0
DOCUMENT_BUDGET_S = 600.0
MEMORY_LIMIT_BYTES = 1_536 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024  # a page PNG can be about 12 MB
MAX_OPEN_FILES = 128
JOB_DIR_PREFIX = "guidance-job-"
LIBRARY_JOB_DIR_PREFIX = f"{JOB_DIR_PREFIX}lib-"  # these jobs run much longer
RESULT_NAME = "result.json"
OCR_MARKER = "ocr-started"

ParseFn = Callable[[bytes, str], ExtractedDocument]


@dataclass(frozen=True)
class ParseOutcome:
    """``kind``: ok | unreadable | timeout | ocr_timeout | ocr_unavailable | error.

    Only ``ok`` carries ``doc``; ``engine`` names the OCR engine if any page was read with it.
    """

    kind: str
    doc: ExtractedDocument | None = None
    truncated: bool = False
    error_class: str | None = None
    engine: str | None = None


def bound(
    doc: ExtractedDocument, max_pages: int = MAX_PAGES, max_chars: int = MAX_TOTAL_CHARS
) -> tuple[ExtractedDocument, bool]:
    """Apply the page and character caps; returns (bounded document, truncated?)."""
    pages: list[PageText] = []
    used = 0
    truncated = len(doc.pages) > max_pages
    for page in doc.pages[:max_pages]:
        room = max_chars - used
        if room <= 0:
            truncated = True
            break
        text = page.text[:room]
        truncated = truncated or len(text) < len(page.text)
        used += len(text)
        words = tuple(w for w in page.words if w.end <= len(text))
        pages.append(replace(page, text=text, words=words))
    return ExtractedDocument(pages), truncated


def _environment(job_dir: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "OMP_THREAD_LIMIT": "1",
        "TMPDIR": job_dir,
    }
    if "TESSDATA_PREFIX" in os.environ:
        env["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
    return env


def _page(raw: dict[str, Any]) -> PageText:
    words = tuple(Word(**{**w, "bbox": tuple(w["bbox"])}) for w in raw.pop("words"))
    return PageText(
        **{
            **raw,
            "source": TextSource(raw["source"]),
            "quality": PageQuality(raw["quality"]),
            "reasons": tuple(raw["reasons"]),
            "words": words,
        }
    )


def _read_result(path: str) -> ParseOutcome:
    """The child's answer. The directory was writable by it, so nothing here is trusted."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return ParseOutcome("error", error_class="BadResult")
            body = f.read(MAX_FILE_BYTES + 1)
    except OSError:
        return ParseOutcome("error", error_class="ChildDied")  # memory limit, crash
    try:
        raw = json.loads(body)
        pages = raw.pop("pages")
        doc = None if pages is None else ExtractedDocument([_page(p) for p in pages])
        return ParseOutcome(doc=doc, **raw)
    except Exception:  # noqa: BLE001 - a partial or forged answer
        return ParseOutcome("error", error_class="BadResult")


def _wait(
    proc: "subprocess.Popen[bytes]",
    payload: bytes,
    marker: str,
    timeout_s: float,
    budget_s: float,
) -> bool:
    """True if the child ended in time. The longer budget applies once OCR has started."""
    start = time.monotonic()
    try:
        proc.communicate(payload, timeout=min(timeout_s, budget_s))
        return True
    except subprocess.TimeoutExpired:
        if not os.path.lexists(marker):
            return False
    try:
        proc.communicate(timeout=max(0.0, budget_s - (time.monotonic() - start)))
        return True
    except subprocess.TimeoutExpired:
        return False


def parse_isolated(
    data: bytes,
    content_type: str,
    *,
    timeout_s: float = PARSE_TIMEOUT_S,
    budget_s: float = DOCUMENT_BUDGET_S,
    parse: ParseFn | None = None,
    ocr: OcrEngine | None = None,
    temp_root: str | None = None,
    limits: ExtractLimits | None = None,
) -> ParseOutcome:
    """Blocking; call from a thread.

    Without ``parse``, the child runs ``extract_text`` with ``ocr`` (default: ``TesseractOcr``
    writing inside the job directory). ``parse`` and ``ocr`` must be picklable.

    ``limits`` marks a library job: they replace ``MAX_PAGES`` / ``MAX_TOTAL_CHARS`` and word
    boxes are not sent back (nothing uses them, and 300 scanned pages would fill the result).
    """
    prefix = JOB_DIR_PREFIX if limits is None else LIBRARY_JOB_DIR_PREFIX
    job_dir = tempfile.mkdtemp(prefix=prefix, dir=temp_root)  # mode 0700
    try:
        payload = pickle.dumps((sys.path, job_dir, budget_s)) + pickle.dumps(
            (parse, ocr, data, content_type, limits)
        )
        proc = subprocess.Popen(  # noqa: S603 - fixed arguments
            [sys.executable, "-I", "-m", "guidance_worker.child"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,  # parser messages can contain document text
            env=_environment(job_dir),
            cwd=job_dir,
            start_new_session=True,
        )
        marker = os.path.join(job_dir, OCR_MARKER)
        try:
            finished = _wait(proc, payload, marker, timeout_s, budget_s)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)  # also anything the child left behind
            proc.wait()
        if not finished:
            return ParseOutcome("ocr_timeout" if os.path.lexists(marker) else "timeout")
        return _read_result(os.path.join(job_dir, RESULT_NAME))
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)
