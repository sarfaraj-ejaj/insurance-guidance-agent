"""Indian mobile number normalisation. Pure; never raises on bad input."""

import re

_STRIP = " \t-()"
_MAX_RAW_LENGTH = 32
_NATIONAL = re.compile(
    r"[6-9][0-9]{9}"
)  # explicit ASCII classes: str.isdigit accepts other scripts


def normalise_phone_in(raw: str) -> str | None:
    """Return ``+91XXXXXXXXXX`` for an Indian mobile number, else ``None``.

    Accepted: ``+91XXXXXXXXXX``, ``91XXXXXXXXXX``, ``0XXXXXXXXXX``, ``XXXXXXXXXX`` with spaces,
    dashes and brackets ignored. National part is 10 digits starting 6-9. Anything else is None.
    """
    if not isinstance(raw, str) or len(raw) > _MAX_RAW_LENGTH:
        return None
    s = raw.strip()
    for ch in _STRIP:
        s = s.replace(ch, "")
    if s.startswith("+"):
        if not s.startswith("+91"):
            return None
        national = s[3:]
    elif len(s) == 12 and s.startswith("91"):
        national = s[2:]
    elif len(s) == 11 and s.startswith("0"):
        national = s[1:]
    else:
        national = s
    if not _NATIONAL.fullmatch(national):
        return None
    return "+91" + national


def mask_phone(e164: str) -> str:
    """Mask all but the last two characters. Safe for any string; used only by dev senders."""
    if len(e164) <= 2:
        return "*" * len(e164)
    return "*" * (len(e164) - 2) + e164[-2:]
