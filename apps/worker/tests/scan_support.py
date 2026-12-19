"""Scripted and misbehaving OCR engines. Module level so the child process can unpickle them."""

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from guidance_ingestion.ocr import Word
from guidance_ingestion.testing import fake_words


@dataclass
class HangingOcr:
    """Starts a grandchild, records its pid, then never answers (or answers, leaving it behind)."""

    pid_file: str
    hang: bool = True

    def read(self, png: bytes, *, lang: str, timeout_s: float) -> list[Word]:
        child = subprocess.Popen(["sleep", "60"])  # noqa: S607
        Path(self.pid_file).write_text(str(child.pid))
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


def is_running(pid: int) -> bool:
    """False once the process is gone (a zombie waiting to be reaped counts as gone)."""
    for _ in range(50):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return False
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
        time.sleep(0.05)
    return True
