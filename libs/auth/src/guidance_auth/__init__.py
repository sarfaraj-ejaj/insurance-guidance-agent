"""Pure OTP login logic. Standard library plus guidance_core only: no I/O, no database."""

from guidance_auth.codes import (
    hash_code,
    hash_phone,
    hash_token,
    mint_token,
    new_code,
    new_salt,
    verify_code,
)
from guidance_auth.limits import (
    Decision,
    Limits,
    RequestCounts,
    VerifyCounts,
    decide_request,
    decide_verify,
)
from guidance_auth.phone import mask_phone, normalise_phone_in
from guidance_auth.senders import (
    ConsoleOtpSender,
    InMemoryOtpSender,
    OtpSender,
    SenderNotAllowedError,
    SentOtp,
    assert_sender_allowed,
    fixed_code_allowed,
)
from guidance_auth.sessions import (
    SessionTimes,
    consent_ok,
    reauth_fresh,
    session_times,
    session_valid,
    should_touch,
    touch_times,
)

__all__ = [
    "ConsoleOtpSender",
    "Decision",
    "InMemoryOtpSender",
    "Limits",
    "OtpSender",
    "RequestCounts",
    "SenderNotAllowedError",
    "SentOtp",
    "SessionTimes",
    "VerifyCounts",
    "assert_sender_allowed",
    "consent_ok",
    "decide_request",
    "decide_verify",
    "fixed_code_allowed",
    "hash_code",
    "hash_phone",
    "hash_token",
    "mask_phone",
    "mint_token",
    "new_code",
    "new_salt",
    "normalise_phone_in",
    "reauth_fresh",
    "session_times",
    "session_valid",
    "should_touch",
    "touch_times",
    "verify_code",
]
