"""OTP sender interface and the two development senders. No hosted provider exists."""

import sys
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol, TextIO

from guidance_auth.phone import mask_phone

Purpose = Literal["login", "reauth"]
DEV_ENVS = ("local", "test")


class SenderNotAllowedError(RuntimeError):
    """Raised at startup when a development sender or fixed code is used outside local/test."""


class OtpSender(Protocol):
    def send(self, e164: str, code: str, *, purpose: Purpose) -> None: ...


@dataclass(frozen=True)
class SentOtp:
    e164: str = field(repr=False)
    code: str = field(repr=False)
    purpose: Purpose

    def __repr__(self) -> str:
        return f"SentOtp(purpose={self.purpose!r})"


class InMemoryOtpSender:
    """Records sends so tests can read the code."""

    dev_only: ClassVar[bool] = True

    def __init__(self) -> None:
        self.sent: list[SentOtp] = []

    def send(self, e164: str, code: str, *, purpose: Purpose) -> None:
        self.sent.append(SentOtp(e164, code, purpose))

    def last_code(self, e164: str) -> str | None:
        for item in reversed(self.sent):
            if item.e164 == e164:
                return item.code
        return None

    def __repr__(self) -> str:
        return f"InMemoryOtpSender(sent={len(self.sent)})"


class ConsoleOtpSender:
    """Prints the code for local development. The code is printed here ONLY because that is this
    sender's purpose; the number is masked to its last two characters."""

    dev_only: ClassVar[bool] = True

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def send(self, e164: str, code: str, *, purpose: Purpose) -> None:
        out = self._stream if self._stream is not None else sys.stdout
        print(f"[otp:{purpose}] to {mask_phone(e164)} code {code}", file=out)  # noqa: T201

    def __repr__(self) -> str:
        return "ConsoleOtpSender()"


def fixed_code_allowed(env: str) -> bool:
    return env in DEV_ENVS


def assert_sender_allowed(env: str, sender: object) -> None:
    """Refuse development senders (and by extension fixed codes) outside local/test."""
    if getattr(sender, "dev_only", False) is True and env not in DEV_ENVS:
        raise SenderNotAllowedError("development OTP sender is not allowed in this environment")
