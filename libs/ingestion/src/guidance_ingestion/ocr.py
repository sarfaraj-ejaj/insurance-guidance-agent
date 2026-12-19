"""OCR engine protocol and the Tesseract subprocess adapter.

Images are hostile input: fixed argument list, no shell, minimal environment, timeout, bounded
output, private temporary directory removed afterwards. Engine output and stderr are never logged.

The subprocess stays in the caller's process group on purpose, so that a caller which kills its
group (the worker's limited child) also kills Tesseract.
"""

import os
import shutil
import subprocess  # noqa: S404 - fixed argument list, no shell
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from guidance_ingestion.errors import OcrFailed, OcrTimeout, OcrUnavailable

PAGE_TIMEOUT_S = 30.0
MAX_OUTPUT_BYTES = 5_000_000
MAX_WORDS = 20_000
LANGUAGES = frozenset({"eng"})


@dataclass(frozen=True)
class Word:
    """One word as read.

    From an engine, ``bbox`` is (x0, y0, x1, y1) in pixels of the PNG it was given and
    ``start``/``end`` are unused. In ``PageText.words``, ``bbox`` is a fraction (0..1) of the page
    and ``start``/``end`` are offsets into ``PageText.text``. ``paragraph`` and ``line`` are
    reading-order counters: a change means a new paragraph or line.
    """

    text: str
    confidence: float | None
    bbox: tuple[float, float, float, float]
    start: int = 0
    end: int = 0
    paragraph: int = 0
    line: int = 0


class OcrEngine(Protocol):
    """Words in reading order.

    An engine may also offer ``detect_script(png, *, timeout_s) -> tuple[str, float] | None``
    (script name, confidence); it is used to recognise pages in an unsupported script.
    """

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]: ...


def _environment(temp_dir: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "OMP_THREAD_LIMIT": "1",
        "TMPDIR": temp_dir,
    }
    if "TESSDATA_PREFIX" in os.environ:
        env["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
    return env


def _parse_tsv(tsv: str) -> list[Word]:
    words: list[Word] = []
    lines: dict[tuple[str, ...], int] = {}
    paragraphs: dict[tuple[str, ...], int] = {}
    # Not the csv module: Tesseract does not quote, and a word may start with a quote mark.
    for row in tsv.split("\n")[1:]:
        cols = row.rstrip("\r").split("\t", 11)
        if len(cols) != 12 or cols[0] != "5" or not cols[11].strip():
            continue
        try:
            left, top, width, height = (int(c) for c in cols[6:10])
            confidence = float(cols[10])
        except ValueError:
            raise OcrFailed("the OCR engine gave unexpected output") from None
        words.append(
            Word(
                cols[11].strip(),
                max(0.0, min(confidence, 100.0)),
                (left, top, left + width, top + height),
                paragraph=paragraphs.setdefault(tuple(cols[1:4]), len(paragraphs)),
                line=lines.setdefault(tuple(cols[1:5]), len(lines)),
            )
        )
        if len(words) > MAX_WORDS:
            raise OcrFailed("the OCR engine gave too much output")
    return words


class TesseractOcr:
    """Runs the ``tesseract`` command line. ``temp_dir`` is where per-call directories go."""

    def __init__(self, *, binary: str = "tesseract", temp_dir: str | None = None) -> None:
        self._binary = binary
        self._temp_dir = temp_dir

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        if lang not in LANGUAGES:
            raise ValueError("unsupported OCR language")
        # psm 1: automatic layout with orientation detection (turns sideways pages upright).
        return _parse_tsv(self._run(png, ["-l", lang, "--psm", "1", "tsv"], "tsv", timeout_s))

    def detect_script(self, png: bytes, *, timeout_s: float) -> tuple[str, float] | None:
        try:
            out = self._run(png, ["--psm", "0"], "osd", timeout_s)
        except OcrFailed:
            return None  # too little text to tell
        found = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
        try:
            return found["Script"].strip(), float(found["Script confidence"])
        except (KeyError, ValueError):
            return None

    def version(self) -> str:
        """For example ``tesseract 5.5.0 eng``; to record with each OCR page."""
        env = {"PATH": os.environ.get("PATH", os.defpath)}
        out = self._call([self._resolve(), "--version"], env, 10, capture=True)
        return f"{out.decode('utf-8', 'replace').split(chr(10), 1)[0].strip()} eng"

    def _resolve(self) -> str:
        path = shutil.which(self._binary)
        if path is None:
            raise OcrUnavailable("the OCR engine is not installed")
        return path

    def _call(
        self, args: list[str], env: dict[str, str], timeout_s: float, *, capture: bool = False
    ) -> bytes:
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments, no user-controlled string
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise OcrTimeout("reading a page took too long") from None
        except OSError:
            raise OcrUnavailable("the OCR engine could not start") from None
        if done.returncode != 0:
            raise OcrFailed("the OCR engine failed on a page")
        return done.stdout or b""

    def _run(self, png: bytes, options: list[str], suffix: str, timeout_s: float) -> str:
        binary = self._resolve()
        with tempfile.TemporaryDirectory(prefix="ocr-", dir=self._temp_dir) as tmp:  # mode 0700
            source = Path(tmp, "page.png")
            source.write_bytes(png)
            out = Path(tmp, "out")
            self._call([binary, str(source), str(out), *options], _environment(tmp), timeout_s)
            result = out.with_suffix(f".{suffix}")
            try:
                if result.stat().st_size > MAX_OUTPUT_BYTES:
                    raise OcrFailed("the OCR engine gave too much output")
                return result.read_text("utf-8", "replace")
            except OSError:
                raise OcrFailed("the OCR engine gave no output") from None
