"""Misbehaving OCR engines for the hostile-input eval. Module level, so the child can unpickle them.

Fake data only: the pages these "read" are made up. ``HangingOcr`` starts a helper process (a
``sleep``) and records its pid so the eval can prove that nothing was left running.
"""

import os
import subprocess  # noqa: S404 - fixed argument list, no shell
import time
from dataclasses import dataclass
from pathlib import Path

from guidance_ingestion.ocr import Word
from guidance_ingestion.testing import fake_words


@dataclass
class HangingOcr:
    """Starts a helper, records its pid, then never answers (``hang``) or answers leaving it."""

    pid_file: str
    hang: bool = True

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        helper = subprocess.Popen(["sleep", "60"])  # noqa: S607
        Path(self.pid_file).write_text(str(helper.pid))
        if self.hang:
            time.sleep(60)
        return fake_words("This fake page was read and a helper was left running")


@dataclass
class SlowOcr:
    seconds: float

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        time.sleep(self.seconds)
        return fake_words("This fake page took a long while to be read by the engine")


class CrashingOcr:
    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        os._exit(7)
