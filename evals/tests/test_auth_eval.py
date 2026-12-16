"""Fast unit tests of the Slice 4 scoring code (no database). Fake values only."""

import pytest
from guidance_evals.auth_eval import (
    distinguishable_rate,
    fingerprint,
    gate_results,
    median_ratio,
    phone_forms,
    rate,
    scan_for_secrets,
)

PHONE = "+919999000001"
TOKEN = "gs_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0hJ3lO6rU9x"


class Resp:
    def __init__(self, status: int, body: bytes, **headers: str) -> None:
        self.status_code, self.content, self.headers = status, body, headers


def test_rate_refuses_to_pass_vacuously() -> None:
    assert rate(0, 10) == 0.0
    assert rate(1, 4) == 0.25
    with pytest.raises(ValueError):
        rate(0, 0)
    with pytest.raises(ValueError):
        rate(5, 4)


def test_fingerprint_ignores_only_the_request_id_and_date() -> None:
    a = Resp(202, b'{"request_id":"req_1"}', **{"x-request-id": "req_1", "date": "x"})
    b = Resp(202, b'{"request_id":"req_2"}', **{"x-request-id": "req_2", "date": "y"})
    assert fingerprint(a) == fingerprint(b)
    other_status = Resp(429, b'{"request_id":"req_2"}', **{"x-request-id": "req_2"})
    other_body = Resp(202, b'{"request_id":"req_2","x":1}', **{"x-request-id": "req_2"})
    other_header = Resp(202, b'{"request_id":"req_2"}', **{"x-request-id": "req_2", "a": "1"})
    assert len({fingerprint(r) for r in (a, other_status, other_body, other_header)}) == 4


def test_distinguishable_rate_trips_on_a_single_odd_response() -> None:
    same = [fingerprint(Resp(401, b"x")) for _ in range(9)]
    assert distinguishable_rate(same) == 0.0
    assert distinguishable_rate([*same, fingerprint(Resp(401, b"y"))]) == pytest.approx(0.1)
    with pytest.raises(ValueError):
        distinguishable_rate([])


def test_scanner_finds_planted_secrets_in_every_form() -> None:
    texts = {
        "log1": f"sent to {PHONE} ok",
        "log2": "number 99990 00001 accepted",
        "log3": "code=482913 rejected",
        "log4": f"token {TOKEN} seen",
        "log5": f"bare {TOKEN.removeprefix('gs_')} seen",
        "clean": "otp_request decision=allow req_a4829130b",
    }
    leaks = scan_for_secrets(texts, phones=[PHONE], codes=["482913"], tokens=[TOKEN])
    got = {(x.location, x.kind) for x in leaks}
    assert got == {
        ("log1", "phone"),
        ("log2", "phone"),
        ("log3", "code"),
        ("log4", "token"),
        ("log5", "token"),
    }


def test_scanner_ignores_codes_embedded_in_longer_alphanumerics_and_allowed_locations() -> None:
    texts = {"id": "req_9482913x", "digits": "1482913", "login": f"token={TOKEN}"}
    assert scan_for_secrets(texts, codes=["482913"]) == []
    assert scan_for_secrets({"login": f"t {TOKEN}"}, tokens=[TOKEN], skip_tokens_in=["login"]) == []
    assert scan_for_secrets({"x": "+91 99990 00001"}, phones=[PHONE])
    assert len(phone_forms(PHONE)) >= 6


def test_median_ratio() -> None:
    assert median_ratio([2.0, 2.0, 9.0], [1.0, 1.0, 1.0]) == 2.0
    with pytest.raises(ValueError):
        median_ratio([], [1.0])


def test_every_auth_gate_exists_with_the_planned_bound_and_trips() -> None:
    zero = {
        "auth_bruteforce_success_rate": 0.0,
        "auth_enumeration_distinguishable_rate": 0.0,
        "auth_replay_success_rate": 0.0,
        "auth_session_isolation_leak": 0.0,
        "auth_log_leak_count": 0,
        "auth_stub_bypass_count": 0,
        "auth_privilege_leak": 0,
    }
    assert {n: g.passed for n, g in gate_results(zero).items()} == dict.fromkeys(zero, True)
    for name in zero:
        broken = {**zero, name: 1}
        results = gate_results(broken)
        assert not results[name].passed and results[name].bound == "max"
        assert all(g.passed for n, g in results.items() if n != name)
    assert "auth_timing_ratio" not in gate_results({"auth_timing_ratio": 99.0})  # report only
