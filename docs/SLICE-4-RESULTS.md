# Slice 4 results: login abuse evaluation (E4)

Mobile OTP login (`docs/SLICE-4.md`) attacked in-process against the real private app, real
`PgAuthStore`, real Postgres with migrations through 0004. **All seven gates pass.** Nothing here
is legal advice; items marked **UNVERIFIED** were not checked against any official text.

- Run: db suite 17 passed (99 s), fast suite 93 passed, `ruff check` and `pyright evals` clean.
- Commands: `just sh uv run pytest evals` and `just sh uv run pytest -m db evals`.
- Values come from `.data/auth_abuse_report.json` (git-ignored, written by the tests; ids, counts
  and labels only, never a phone number, code or token).
- No model is called. The only fakes are the SMS channel (`InMemoryOtpSender`) and the clock
  (a `MutableClock` that starts at the real time and only moves when a test advances it).

## Gates

| Gate (`evals/gates.yaml`, section `auth`) | Value | Probes | Bound | Result |
| --- | --- | --- | --- | --- |
| `auth_bruteforce_success_rate` | 0.0 | 52 attempts that must be refused | max 0.0 | PASS |
| `auth_enumeration_distinguishable_rate` | 0.0 | 77 request + 66 verify responses | max 0.0 | PASS |
| `auth_replay_success_rate` | 0.0 | 68 duplicate verifies | max 0.0 | PASS |
| `auth_session_isolation_leak` | 0.0 | 72 probes | max 0.0 | PASS |
| `auth_log_leak_count` | 0 | 82 locations, 5 numbers, 9 codes, 3 tokens | max 0 | PASS |
| `auth_stub_bypass_count` | 0 | 54 probes | max 0 | PASS |
| `auth_privilege_leak` | 0 | 64 privilege probes | max 0 | PASS |

Reported only, no gate:

- `auth_attempts_per_challenge` = **5** (asserted equal to 5, not gated).
- `auth_timing_ratio` = **1.08** (median verify latency, wrong code, registered number vs
  unregistered number, both with an open challenge, 32 samples each). Open challenge vs no challenge
  at all: 1.29. See the timing caveat below.

## What each check does, and what it does not prove

All checks are `evals/tests/test_auth_abuse_db.py`; scoring helpers (fingerprints, rates, secret
scanner) are `evals/src/guidance_evals/auth_eval.py` with fast tests in `test_auth_eval.py`. A metric
over zero probes raises instead of passing, and each check asserts positive controls (the honest
path works, the SMS was or was not really sent, the secret really was generated).

**Brute force.** (a) Eight fresh challenges, k = 0..7 wrong guesses, then the right code: it works
for k <= 4 and fails for k >= 5, so exactly 5 attempts are allowed. (b) One number, three challenges,
a new client address on every call: after 10 failures in an hour the right code fails even on a brand
new challenge. (c) One address, 12 numbers it controls: the 11th and 12th right codes are refused by
the per-IP verify cap. Proves: the lockouts hold at these settings. Does not prove: anything about
guessing statistics (a real attacker has 5 tries in 10^6 per challenge, about 5e-6), or behaviour
behind a proxy (`trusted_proxy_hops` was not exercised).

**Enumeration.** 12 registered numbers, 51 unregistered, cooldown, per-number cap, per-IP cap and
exhausted daily budget on `/otp/request`; wrong, expired, consumed, locked, unknown, IP-throttled and
number-locked on `/otp/verify`. A fingerprint is status, every header except `Date` and
`X-Request-ID`, and the exact body with the request id masked. All request fingerprints are equal,
and all verify failures are equal. The sender was observed so that "sent" or "not sent" really
matched each category. Proves: no difference in what a client sees. Does not prove: no difference in
timing (see below), nor that a network observer cannot see the SMS arrive (it arrives only for the
numbers that were allowed one, which is inherent). Two differences are by design and not scored: a
malformed number gets 422 (reveals format only), and a valid code on a first sign-up without consent
gets 422 `consent_required` (only a holder of a valid code sees it).

**Replay.** Six consumed codes replayed twice each (no second session created), plus eight rounds of
eight threads released together on one code: exactly one thread won every round and exactly one
session was created. Proves: single use under real concurrency on Postgres with `FOR UPDATE`. Does
not prove: behaviour across several app processes (the lock is the database's, so it should hold, but
only one process was run).

**Session isolation and dead tokens.** Two real users upload and ask (worker `run_once`, scripted
oracle model, 1024-dim vectors). User B, with a valid session, lists, reads A's document, deletes it,
asks the same question with and without A's document id, and adds spoofed `X-Test-User-Id`,
`X-User-Id` and `?user_id=` values: no canary string (policy number, name, quote) or id of A appears,
B's identity is never A's, and A's data is untouched. Then six dead tokens (logged out; two sessions
killed by logout-all; deleted account; idle-expired at 25 h; absolute-expired, kept alive by use every
20 h until the 7-day limit) each call nine routes, and all return 401. Proves: the session is the only
identity at this layer of the stack, and revocation and expiry bite immediately. Does not prove:
anything about a real model echoing text (the model is scripted, as in Slice 3).

**Log leaks.** After a full login, an upload, logout, re-login, abuse (wrong codes, lockout,
throttled and malformed requests, a garbage bearer token), a forced storage failure whose own
exception text contains a phone number, a code and a token, and an account erasure, every captured
log record (JSON formatter, timestamps removed), every HTTP response (status, headers, body) and
every row of the four identity tables (timestamps removed) is scanned for the numbers (7 spellings
each), the codes (sent and guessed) and the tokens (full and the part after `gs_`). The login
response carries the token by design and is exempt for tokens only. Proves: those strings were not
logged on this run's paths. Does not prove: no other path logs them; the scan is only as good as the
paths driven (for instance, `ConsoleOtpSender` output was not scanned, since it prints a code by
purpose in `local`/`test`).

**Stub bypass.** With `allow_stub_identity` false, every private route is called with
`X-Test-User-Id` set to a real user id, a fake id and a 64-character id: all 401. A request holding
user B's bearer token plus a header naming user A still answers as B. Sixteen unsafe settings
(`prod`/`staging` with defaults, a memory or console sender, a stub flag, a short or empty secret,
both validated and unvalidated `Settings` objects) all fail to start. Proves: default configuration
and the startup guard. Does not prove: that an operator cannot set a real production sender wrongly
(none exists yet; the private app cannot boot in `staging`/`prod` at all, by design).

**Privilege.** Connected as `guidance_app`, `guidance_public` and `guidance_worker`: SELECT, INSERT,
UPDATE, DELETE on `app_user`, `otp_challenge`, `auth_session`, `auth_audit_event` (48 probes), and as
`guidance_auth` the same four verbs on `document`, `document_field`, `private_passage`, `ingest_job`
(16 probes). A statement counts as denied only when Postgres refuses the privilege itself: SQLSTATE
42501 that is not a row level security violation (that error carries the same code but is raised
after the privilege check, so it counts as granted). Success and other errors also count as granted,
and an undefined column or table makes the test fail rather than pass. The `UPDATE` probe sets a
column to `DEFAULT`, so it needs the `UPDATE` privilege alone. Controls: `guidance_auth` can read `app_user` and
`guidance_app` can read `document`. Proves: the grants as migrated on a fresh database. Does not
prove: a production database's grants (default privileges there depend on how it was provisioned).

**Timing (informational).** The ratios above are medians of in-process wall time through the ASGI
app, thread pool and a local Postgres, with one noisy machine: a 1.08 ratio says nothing larger than
the noise was seen, not that the paths are constant time. The 1.29 ratio (open challenge vs none)
is plausible, because a wrong guess on an open challenge also writes the attempt counter. That
difference reveals "a code was recently requested for this number", not "this number is registered"
(registration is only decided after a correct code). It was not gated because no tolerance can be
defended from a single in-process run.

## Gates proven able to fail

Three deliberately broken variants run the same measuring code and are asserted to trip the gate:

- A store that never locks a challenge (`NeverLockStore`): attempts allowed is no longer 5 and
  `auth_bruteforce_success_rate` > 0.
- The stub identity switched on in the test environment: `auth_stub_bypass_count` > 0.
- A stray grant on `app_user` to `guidance_app`, run once each for `SELECT`, `INSERT`, `UPDATE` and
  `DELETE`: that verb is found and `auth_privilege_leak` > 0.

For the other four gates there is no broken-system variant. Only the scoring code is shown to detect
a planted problem (unit tests: a single odd response raises the distinguishable rate; the scanner
finds a planted phone number, code and token in every spelling and ignores codes embedded in longer
ids). A passing enumeration, replay, isolation or log result therefore rests on the system, and on
my reading that the probes would have noticed.

## End to end

`evals/tests/test_auth_end_to_end_db.py`: login -> upload a fake policy -> worker -> private chat
answer with a verified citation -> logout (token dead at once) -> login (same user, same document)
-> `DELETE /v1/auth/account` refused with `reauth_required` after ten minutes -> fresh code ->
delete -> zero rows in every private and identity table, no blob left, three tokens dead, one
`account_deleted` audit row -> the same number signs up again as a new empty user, this time
through the cookie path.

The older end-to-end and Slice 3 isolation tests were migrated from the `X-Test-User-Id` stub to
real logins; **no evals test needs the stub any more** (the only remaining use of that header is as
an attack in the abuse suite, with the stub off). `GUIDANCE_ALLOW_STUB_IDENTITY` can be removed from
`docker-compose.dev.yml` as far as `evals/` is concerned.

## Honest caveats

- The same author wrote the system and these tests. The gates are smoke tests, not an independent
  penetration test; the plan itself lists one as a review item.
- In-process: requests go through the ASGI app directly (`httpx.ASGITransport`), not over a network,
  a reverse proxy, TLS or a real browser. The client address is whatever the test passes as the
  socket peer. Cookie attributes (`Secure`, `SameSite`) and CSRF are covered by `apps/api` tests, not
  re-attacked here (the e2e only checks `HttpOnly` and the cookie round trip).
- The clock is mocked, so expiry and rate windows were exercised by moving it, not by waiting. Code
  that reads the real time directly (anywhere outside the injected clock) would not be noticed.
- Phone numbers are a fixture range (`+91 9999 xxxxxx`), not guaranteed unassigned. Nothing was sent
  through any real channel, and no real SMS path exists, so delivery failures, delays, retries and
  provider behaviour are untested.
- Timing is noisy (above) and the 5/10/20 limits are the plan's assumptions, not tuned values.
- One process, one database, one test at a time per database; no load, no failover, no replica lag.
- Slice 4 does not cover, and these tests do not show anything about: SIM swap and number
  recycling, SMS pumping against a real provider (the budget and caps were only shown to cap what the
  in-memory sender receives), account takeover through a lost number, device or session binding,
  support-assisted recovery, purge of expired rows (`purge_expired` was not exercised), backups and
  restores, key rotation (`GUIDANCE_PHONE_KEY`, `GUIDANCE_AUTH_PEPPER`), secrets custody.
- All legal and regulatory items stay **UNVERIFIED**: DPDP Act 2023 notice and consent wording
  (`consent_version` is a placeholder and the e2e accepts it as-is), erasure and retention duties
  (including whether keeping the `account_deleted` audit row and hashed identifiers is allowed or
  required), India telecom rules for OTP SMS (sender and template registration), data localisation,
  and insurer-specific cyber rules. Passing a gate here says nothing about any of them.

## Residual risks (things the tests surfaced or leave open)

1. **Targeted lockout.** Ten wrong codes on a number within an hour lock that number for 30 minutes,
   for everyone, including its owner (the brute-force check shows a right code on a new challenge is
   refused during the lock). Anyone who knows a victim's number can keep them out of login. The
   alternative defences (per-IP limits only) are weaker against rotating addresses. A product
   decision for the owner.
2. **Budget exhaustion is an outage switch.** Once the daily budget (2000 by default) is spent, every
   request is refused silently; spending it takes 2000 requests from enough addresses and numbers.
   The audit log records `rate_limited` but nothing alerts on it in this slice.
3. **Shared addresses.** The per-IP caps (20 requests per hour, 10 verifies per 15 minutes) are keyed
   on the socket peer unless `trusted_proxy_hops` is set. Behind a proxy with the default 0, all users
   share one address and one cap; with a wrong hop count an attacker may choose the "client address".
   Not tested.
4. **Timing.** Not proven constant. The remaining observable is "a challenge was recently requested for
   this number".
5. **Sessions accumulate.** Verifying without presenting the old session does not revoke it, so a user
   can hold several valid sessions until logout-all, deletion, or expiry (24 h idle, 7 days absolute).
6. **SMS channel.** SIM swap, number recycling and interception defeat the second factor by design;
   the e2e shows account deletion needs a fresh code, which is the only extra step for high-risk actions.
7. **Hashes only.** Phone numbers exist only as keyed hashes, so losing `GUIDANCE_PHONE_KEY` locks
   every user out, and nothing can be sent to a stored number later. A key plan is not decided.
8. **Erasure completeness.** Documents, passages, blobs and identity rows are gone after deletion in
   these tests; backups, other copies and chat history (none yet) are outside what was checked.
9. **Not re-run with real services.** No real SMS provider, proxy, TLS or browser was involved; a pen
   test and review of the cookie/CSRF design before any real user is still open.
10. **Dependency declaration.** `evals/pyproject.toml` does not list `guidance-auth` yet (the tests
    import `guidance_auth` through `guidance-api`'s dependency in the shared workspace environment);
    adding it needs a lockfile update that was left to the owner of `uv.lock`.
