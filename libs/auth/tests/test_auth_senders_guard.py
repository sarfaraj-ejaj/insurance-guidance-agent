import re
from pathlib import Path

import guidance_auth
import pytest
from guidance_auth import (
    ConsoleOtpSender,
    InMemoryOtpSender,
    SenderNotAllowedError,
    assert_sender_allowed,
    fixed_code_allowed,
)

PHONE = "+919999000001"
CODE = "424242"


class ProdLikeSender:
    def send(self, e164: str, code: str, *, purpose: str) -> None:
        return None


@pytest.mark.parametrize("env", ["local", "test"])
@pytest.mark.parametrize("sender", [ConsoleOtpSender(), InMemoryOtpSender(), ProdLikeSender()])
def test_dev_envs_allow_everything(env: str, sender: object) -> None:
    assert_sender_allowed(env, sender)
    assert fixed_code_allowed(env)


@pytest.mark.parametrize("env", ["staging", "prod", "production", "", "LOCAL", "Test", "dev"])
@pytest.mark.parametrize("sender", [ConsoleOtpSender(), InMemoryOtpSender()])
def test_dev_senders_refused_elsewhere(env: str, sender: object) -> None:
    with pytest.raises(SenderNotAllowedError):
        assert_sender_allowed(env, sender)
    assert not fixed_code_allowed(env)


def test_error_is_runtime_error_without_inputs() -> None:
    with pytest.raises(RuntimeError) as ei:
        assert_sender_allowed("staging", InMemoryOtpSender())
    assert "staging" not in str(ei.value)


def test_non_dev_sender_allowed_in_prod() -> None:
    assert_sender_allowed("prod", ProdLikeSender())


def test_in_memory_records_and_hides_secrets() -> None:
    s = InMemoryOtpSender()
    s.send(PHONE, CODE, purpose="reauth")
    assert s.last_code(PHONE) == CODE and s.last_code("+910000000000") is None
    for text in (repr(s), repr(s.sent), repr(s.sent[0]), str(s.sent[0])):
        assert PHONE not in text and CODE not in text and "9999000001" not in text


def test_console_repr_clean() -> None:
    assert PHONE not in repr(ConsoleOtpSender())


def test_no_randomness_or_fixed_codes_in_package() -> None:
    root = Path(guidance_auth.__file__).parent
    for path in root.glob("*.py"):
        src = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import random|from random)\b", src, re.M), path.name
        assert "random." not in src.replace("secrets.", ""), path.name
        assert not re.search(r"""["'][0-9]{6}["']""", src), path.name
        for banned in ("sqlalchemy", "httpx", "requests", "logging", "guidance_db"):
            assert not re.search(rf"^\s*(import|from) {banned}", src, re.M), (path.name, banned)
