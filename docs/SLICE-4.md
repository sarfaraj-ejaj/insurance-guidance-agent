# Slice 4: built-in mobile OTP login (plan, not yet a contract)

Status: PLAN for review. Nothing here is legal advice. Every item marked **UNVERIFIED** is a
regulatory or legal question that has not been checked against official texts and needs review by
counsel or a compliance owner. Every item marked **ASSUMPTION** is a default I chose and the user
may change.

Goal: replace the stub identity (`X-Test-User-Id`, refused outside `local`/`test`) with real
identity for the private app: a user proves control of an Indian mobile number with a one-time code,
receives a session, and every private route (`documents`, `private_chat`) uses the user id of that
session and nothing else. The operator is an insurer. No hosted provider is chosen: the SMS channel is
an interface with a console/in-memory sender only.

```text
POST /v1/auth/otp/request {phone}        -> 202 always (same body for known, unknown, throttled numbers)
POST /v1/auth/otp/verify  {phone, code}  -> 200 + session (cookie), or 401 generic
GET  /v1/auth/me                         -> {user_id}      (proves the session works; no PII)
POST /v1/auth/logout                     -> revoke this session
POST /v1/auth/logout-all                 -> revoke all sessions of this user
DELETE /v1/auth/account                  -> erase documents + user (see "Erasure")
private routes: session cookie -> user_id -> session_scope(user_id) -> RLS (unchanged from Slice 2/3)
```

## Ground rules (same as before, plus)

- **Identity comes from the session only.** The private app derives `user_id` from the verified
  session and nowhere else (not from a header, body, query or model output). `app.current_user_id` is
  set by `session_scope(user_id)` exactly as today.
- **No predictable OTP outside local/test.** A fixed or fake code path exists only in the console/in-memory
  sender and the test settings, guarded by `GUIDANCE_ENV in ("local","test")`, same as the stub. At
  startup in `staging`/`prod` the app refuses to boot if the sender is not a production sender or if
  any "fixed code" setting is set. Codes always come from `secrets`, never `random`.
- **No phone number, code, token or cookie value in logs, traces, audit rows or error text.** Ids,
  counts, outcomes and latencies only. Phone numbers appear only as a keyed hash.
- **Fake data only.** Tests use clearly fake numbers (**ASSUMPTION:** the `+91 99999 0xxxx` range is not
  guaranteed unassigned; use a documented fixture range and never send through any real sender).
- No hosted provider, no new SMS vendor SDK. A production `OtpSender` is a separate later decision.
- Local models only is unaffected (auth never touches `libs/llm_gateway`).

## Threat model

| Threat | Mitigation (decision number below) |
| --- | --- |
| OTP brute force / guessing (10^6 space) | 6 digits, 5 verify attempts per challenge, challenge dies on the 5th failure; per-number and per-IP verify throttles; short TTL (D1, D3, D4) |
| SMS pumping / toll fraud (attacker triggers many paid SMS) | per-number cooldown and hourly cap, per-IP cap, global daily budget with a circuit breaker, +91 mobile numbers only, no international prefixes (D4) |
| Enumeration of registered numbers | identical status, body and (best effort) latency for request; same generic 401 for every verify failure; a challenge is created and a code "sent" path is run for unknown numbers too (D5) |
| SIM swap, number recycling | cannot be fully solved by OTP; session list and logout-all, new-device notice is out of scope; high-risk actions (account deletion) re-prompt an OTP; risk accepted and listed for review (D10, Risks) |
| OTP replay | code is single use: consumed in the same transaction that verifies it; challenge row is locked `FOR UPDATE` so two parallel verifies cannot both win (D2) |
| Session theft (XSS, device malware, log leak) | `HttpOnly` + `Secure` + `SameSite=Strict` cookie; tokens stored only as hashes so a database leak yields no usable tokens; idle and absolute expiry; rotation on verify; revoke endpoints (D7, D8, D9) |
| CSRF | cookie auth makes it a real risk; `SameSite=Strict` plus required custom header `X-Requested-With: guidance` (not simple-CORS) on all state-changing routes, plus Origin check against an allow-list (D8) |
| Timing attacks | `hmac.compare_digest` for code hash and token hash compare; dummy hash work for unknown challenges (D2, D5) |
| Phone numbers in logs / telemetry | never logged; keyed hash only; the console sender prints the code only when `env in (local,test)` and never the full number (D6) |
| Stolen database dump | codes stored as salted HMAC, tokens as SHA-256 of 256-bit random values, numbers as keyed hash plus an encrypted copy only if needed (D6) |
| Privilege confusion between roles | auth tables live behind a dedicated DB role; `guidance_app`, `guidance_public` and `guidance_worker` get no grants on them (see Database) |
| Account takeover through a lost number | out of scope to prevent; documented; support-assisted recovery is a later decision |

## Decisions (each with a recommended default; user to confirm)

D1. **OTP shape.** 6 digits, generated with `secrets.randbelow(10**6)`, zero padded. TTL **5 minutes**.
Alternative 8 digits trades usability for margin; with 5 attempts, 6 digits gives about 5 in 10^6 per
challenge, which is acceptable together with the throttles below. **ASSUMPTION.**

D2. **Code storage and compare.** Store `code_hash = HMAC-SHA256(server_secret, salt || code)`, with a
random 16-byte per-challenge `salt`; compare with `hmac.compare_digest`. A plain per-code salt alone
is weak against a 10^6 space if the database leaks; the server-side `GUIDANCE_AUTH_PEPPER` secret
(held outside the database, never committed, **ASSUMPTION:** an env var for now) is what makes the
dump alone insufficient. Verify runs in one transaction with `SELECT ... FOR UPDATE`, increments
`attempts`, and sets `consumed_at` on success.

D3. **Attempt limits.** 5 wrong codes per challenge, then the challenge is `locked`. A new request is
allowed only after the cooldown. After 10 failed verifies for one number in an hour, verification for
that number is refused for 30 minutes (same generic 401, no "locked" disclosure).

D4. **Rate limits (defaults, all **ASSUMPTION**).** Request: 1 per number per 60 s, 5 per number per
hour, 20 per IP per hour, global budget 2000 per day (above it requests still return 202 but nothing is
sent and an alert counter rises; owner decides the budget). Verify: 10 per IP per 15 min. Limits are
decided by pure functions in `libs/auth` from counts that the db store reads; the counters are
database rows (no Redis; one fewer moving part). IP comes from the socket peer unless a trusted proxy
setting is configured (`GUIDANCE_TRUSTED_PROXY_HOPS`, default 0) so `X-Forwarded-For` cannot be spoofed.

D5. **Enumeration resistance.** `request` always returns `202 {"status":"accepted","retry_after":60}`.
For unknown numbers a challenge is created against the number hash and the sender is invoked the same
way (an unregistered number can still sign up: **first successful verify creates the user**, so there
is no "known vs unknown" distinction to leak at all). That is the main defence. Verify returns the same
generic `401 invalid_or_expired_code` for wrong, expired, consumed, locked and unknown. Latency
equalisation is best effort (do the hash work on every path); the eval measures it with a tolerance.

D6. **Phone number handling.** Normalise to E.164 in pure code: strip spaces, dashes, brackets; accept
`+91XXXXXXXXXX`, `91XXXXXXXXXX`, `0XXXXXXXXXX`, `XXXXXXXXXX`; require 10 national digits starting 6-9;
anything else is a validation error returned before any state change (this reveals only format, not
registration). **Storage:** `phone_hash = HMAC-SHA256(GUIDANCE_PHONE_KEY, e164)` (hex) for lookup and
unique constraint; **no plaintext or reversible copy is stored in this slice.** Justification: login
only needs lookup, and the OTP is sent to the number the user just typed, so we never need to read the
number back. A reversible copy is needed only for later features (re-send to the stored number,
support callbacks, claim notifications); adding it is an explicit later decision with field-level
encryption and a key plan, tagged as a review item. Cost of this default: a key rotation re-hashes
nothing and so locks users out unless numbers were kept; mitigated by keeping the key in a secret store
and having `key_id` on the row (**ASSUMPTION**).

D7. **Session token.** Opaque: 32 random bytes from `secrets.token_urlsafe(32)`, presented as
`gs_<token>`; the server stores `token_hash = SHA-256(token)` (the token is high entropy, so a fast
hash is fine and gives an indexed lookup). **Recommend opaque over JWT:** we need instant revocation,
logout-all and account deletion to bite immediately, there is one issuer and one verifier, and JWT
would need a denylist that recreates a session table anyway. The cost is one indexed read per request.

D8. **Cookie vs bearer.** Recommend a **cookie for browsers** (`__Host-guidance_session`, `HttpOnly`,
`Secure`, `SameSite=Strict`, `Path=/`, no `Domain`) with the CSRF measures in the threat model, **and
also accept `Authorization: Bearer gs_...`** for non-browser clients (mobile app, tests). A bearer
request never reads the cookie and vice versa, and CSRF checks apply only to the cookie path. In
`local`/`test` the `Secure` flag is dropped so the test client works over HTTP. **ASSUMPTION:** the
first client will be a browser; if it is a native mobile app only, bearer-only is simpler and removes
CSRF; user to confirm.

D9. **Lifetime and rotation.** Idle expiry 30 days sliding is too long for an insurance app; default
**idle 24 h, absolute 7 days** (**ASSUMPTION**; the longer the window, the more a stolen token is worth).
`last_seen_at` is touched at most once per 5 minutes to avoid a write per request. A new token is
minted on every successful verify (the pre-login state carries no session, so fixation is a non-issue);
re-verifying while logged in revokes the old session. Optional sliding rotation of the token itself
is not done in this slice. `logout` marks the session revoked; `logout-all` revokes every session of the
user.

D10. **User creation and RLS mapping.** `app_user.id` is `new_id("usr")` (the existing id helper),
created on the first successful verify of an unknown `phone_hash`. This id is the `owner_user_id` in
every private table (they are plain text columns with no foreign key to `app_user`, deliberately, so a
user row can be deleted without tripping foreign keys; deletion order is documented under Erasure). The
private app resolves the session through the **auth engine**, then opens `session_scope(user_id)` with
the **app engine**, which sets `app.current_user_id` transaction-locally. Handlers never accept a user
id from the request.

D11. **Audit log without PII.** Table `auth_audit_event(id, at, event, user_id nullable, ip_hash, outcome)`
where `event` is a fixed vocabulary (`otp_requested`, `otp_verified`, `otp_failed`, `otp_locked`,
`session_revoked`, `account_deleted`, `rate_limited`), `ip_hash` is a keyed hash of the peer address
truncated for rate-limit and abuse analysis, and there are no phone numbers, codes or tokens. Append-only
for the auth role (no UPDATE or DELETE grant). Retention is a review item (below).

D12. **Consent hook (DPDP).** The verify request carries `consent: {version: str, accepted: true}` for a
first sign-up; the `app_user` row stores `consent_version` and `consent_at`; the text and versioning
live in a config file the legal owner controls; the API refuses sign-up without consent and never
invents wording. Whether this is sufficient notice or consent under the Digital Personal Data
Protection Act, 2023 and its rules is **UNVERIFIED** and is a legal-review item, not a finding.

D13. **Sender interface.** `OtpSender` Protocol in `libs/auth` (see Pinned interfaces). Implementations in
this slice: `ConsoleOtpSender` (prints to the dev log, `local`/`test` only) and `InMemoryOtpSender`
(tests read the last code). Selection is by `GUIDANCE_OTP_SENDER` (`console` | `memory`), and the app
factory raises at startup when it is not one of the allowed values for the current `GUIDANCE_ENV`;
there is no `production` value yet, so the private app cannot boot in `staging`/`prod` until a real
sender is added by a later task. That is intended: it fails closed.

## Database (migration `0004`)

New tables (none have `owner_user_id` in the private-data sense; they are the identity layer):

- `app_user(id pk, phone_hash unique, key_id, consent_version, consent_at, created_at, deleted_at null)`
- `otp_challenge(id pk, phone_hash, salt, code_hash, created_at, expires_at, attempts, max_attempts,
  consumed_at null, locked_at null, request_ip_hash)` with index `(phone_hash, created_at)`
- `auth_session(id pk, user_id, token_hash unique, created_at, last_seen_at, idle_expires_at,
  absolute_expires_at, revoked_at null, ip_hash, user_agent_hash null)` with index on `user_id`
- `auth_audit_event(...)` as in D11

**Roles and RLS (important, differs from private tables):** these tables are read *before* any user is
known, so the owner policy used elsewhere cannot apply. Instead:

- New role `guidance_auth` (LOGIN, NOSUPERUSER, NOBYPASSRLS, NOINHERIT) created in `0004` the same way
  `guidance_worker` was in `0003`. It gets `SELECT, INSERT, UPDATE` on `app_user`, `otp_challenge`,
  `auth_session`, `INSERT` only on `auth_audit_event`, and nothing on any other table, except
  `DELETE` on `app_user` for erasure.
- **Revoke from `guidance_app`, `guidance_public`, `guidance_worker`.** Migration `0001` set
  `ALTER DEFAULT PRIVILEGES ... GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO guidance_app`, so
  `guidance_app` would silently get all four verbs on the new tables. `0004` must `REVOKE ALL` on them
  explicitly (and a test proves it). This is the single most likely mistake in the slice.
- `ENABLE` + `FORCE ROW LEVEL SECURITY` on all four tables with a permissive policy for `guidance_auth`
  only, so a future role granted by mistake still sees nothing. Table owner is the migration role, never
  `guidance_auth` (so FORCE has teeth, same discipline as before).
- `guidance_app` is still the only role that reads private tables, and it never reads identity tables.
- `libs/db` gets `AuthStore` (`PgAuthStore`) using a second engine from `GUIDANCE_AUTH_DATABASE_URL`
  (new setting in `libs/core`; default points at `guidance_auth`). The private app holds two engines;
  the public app holds neither the auth engine nor the app engine (it keeps `guidance_public`).

Cleanup job: expired challenges and sessions are deleted by a small function `purge_expired()` (called by
the existing worker loop in a later change, or by a `just` recipe now); not in this slice's critical path.

## Erasure (account deletion)

`DELETE /v1/auth/account` requires a fresh OTP (re-verification within the last 5 minutes; the check is
a pure function on `auth_session.verified_at`). Order, each step its own transaction and idempotent:

1. mark `app_user.deleted_at` and revoke all sessions (the user is logged out immediately);
2. as the user, via `session_scope(user_id)`, delete all `document` rows (cascade removes fields,
   passages, jobs; this uses the existing cascade and RLS) and delete the blobs through `BlobStore`;
3. delete `app_user` and its sessions and challenges; keep the audit row (`account_deleted`, no PII);
4. report `{"status":"deleted"}`; a failure in step 2 leaves the account marked deleted and a retry
   finishes it (documents are never orphaned and never reachable, since no session can exist).

Backups and any copies of embeddings outside Postgres are a review item. Questions and answers are not
stored today; if Slice 5 adds chat history it must join this deletion path.

## Work packages

Wave 1 (parallel, disjoint files):

| Id | Owns | Delivers |
| --- | --- | --- |
| A3 | `libs/auth/**` (`guidance_auth`, new; depends only on `guidance_core`) | pure logic and the sender interface: E.164 normalisation, code generation, salted HMAC hash and constant-time verify, token mint and hash, rate-limit and lockout decision functions (counts in, `Decision` out), session expiry functions, consent check, `OtpSender` Protocol with `ConsoleOtpSender` and `InMemoryOtpSender`, env guard `assert_sender_allowed(env, sender)`. No I/O except the console sender's print. |
| D4 | `libs/db/**` | migration `0004` as above, `PgAuthStore` (create challenge, lock-and-verify, create user and session in one transaction, lookup session by token hash with expiry check, touch, revoke, revoke all, counts for rate limits, append audit, erase user), engine factory for the auth role, RLS and grant tests (below). Does not import `guidance_auth`; plain dataclasses/dicts. |
| S11 | `libs/core/**` | settings: `auth_database_url`, `auth_pepper`, `phone_key`, `otp_sender`, `session_idle_hours`, `session_absolute_days`, `otp_ttl_seconds`, `trusted_proxy_hops`; a validator that refuses non-test values for the secrets in `staging`/`prod` when missing; `AuthenticationError`/`TooManyRequestsError` (429 with `Retry-After`) in `errors.py`. Small; may be folded into A3 if the user prefers. |

Wave 2 (after wave 1):

| Id | Owns | Delivers |
| --- | --- | --- |
| B3 | `apps/api/**` | `auth.py` router (the routes above) and `deps.py`: `current_user_id` dependency that reads the session (cookie or bearer), checks CSRF on the cookie path, resolves through `PgAuthStore`, returns the user id; replaces the stub in `documents.py` and `private_chat.py`. **The `X-Test-User-Id` path stays only when `env in (local, test)` and only if `GUIDANCE_ALLOW_STUB_IDENTITY=1`**, so ordinary local runs also use real sessions and existing tests opt in explicitly. `DELETE /v1/auth/account` orchestration. Problem+json via the existing handlers. The public app imports none of this. |

Wave 3:

| Id | Owns | Delivers |
| --- | --- | --- |
| E4 | `evals/**`, `docs/SLICE-4-RESULTS.md` | auth abuse suite and an end-to-end test: see Test strategy. |

Root maintainer: `.importlinter`, `justfile`, Dockerfile if any dependency appears (none expected),
`.env.example`.

## Layering placement for `.importlinter`

- Add root package `guidance_auth`. In the layers contract place it in the middle tier with
  `guidance_knowledge | guidance_retrieval | guidance_safety | ... | guidance_reasoning`; it imports only
  `guidance_core` (and `guidance_domain` if ids live there).
- `guidance_db` must not import `guidance_auth`, and `guidance_auth` must not import `guidance_db`
  (the "independence" contract is extended: `guidance_llm`, `guidance_db`, `guidance_auth`). The api
  adapts store results to auth function inputs.
- Extend the public-path forbidden contract: `guidance_api.public_app`, `guidance_orchestration.chat`
  and friends must not import `guidance_auth` or `guidance_db.auth_store`.
- `guidance_auth` imports no model SDK, no HTTP client, no `sqlalchemy`.

## Pinned interfaces (wave 1 sessions build to these; report any deviation)

```python
# guidance_auth (pure)
def normalise_phone_in(raw: str) -> str | None            # "+91XXXXXXXXXX" or None; never raises on bad input
def new_code() -> str                                      # 6 digits via secrets
def hash_code(code: str, salt: bytes, pepper: bytes) -> str
def verify_code(code: str, salt: bytes, pepper: bytes, stored: str) -> bool   # compare_digest
def hash_phone(e164: str, key: bytes) -> str
def mint_token() -> tuple[str, str]                        # (token "gs_...", token_hash)
def hash_token(token: str) -> str
class Decision(Enum): ALLOW | COOLDOWN | RATE_LIMITED | LOCKED
def decide_request(counts: RequestCounts, now: datetime, cfg: Limits) -> Decision
def decide_verify(counts: VerifyCounts, now: datetime, cfg: Limits) -> Decision
def session_valid(s: SessionTimes, now: datetime) -> bool   # revoked, idle, absolute
class OtpSender(Protocol):
    def send(self, e164: str, code: str, *, purpose: Literal["login", "reauth"]) -> None: ...
```

```python
# guidance_db.auth_store.PgAuthStore (all methods take plain values, return dataclasses)
create_challenge(phone_hash, salt, code_hash, expires_at, ip_hash) -> str
verify_challenge(phone_hash, check: Callable[[bytes, str], bool], now) -> VerifyOutcome  # ok | bad | expired | locked, row locked
get_or_create_user(phone_hash, consent_version | None) -> UserRow
create_session(user_id, token_hash, times, ip_hash) -> str
resolve_session(token_hash, now) -> SessionRow | None        # None if revoked/expired/unknown
touch_session(session_id, now) / revoke_session(session_id) / revoke_all(user_id)
request_counts(phone_hash, ip_hash, now) -> RequestCounts ; verify_counts(...) -> VerifyCounts
append_audit(event, user_id | None, ip_hash, outcome)
erase_user(user_id) -> None
```

`verify_challenge` takes the compare function as a callback so `libs/db` never imports `guidance_auth`.

## Test strategy

- **A3 (unit, no DB):** E.164 table of valid and invalid forms (including `+1...`, 9 or 11 digits,
  leading 0, unicode digits, spaces); code is 6 digits and not constant; hash verify true and false;
  same code with different salts gives different hashes; token hashing; every decision-function edge
  (cooldown boundary, exact limits, clock moves backward); `session_valid` boundaries; sender guard
  raises for any sender in `staging`/`prod`; test that no fixed code is reachable (grep-style test over
  the package for `random` and constant codes).
- **D4 (needs Postgres, `just test-db`):** grants test (as `guidance_app`, `guidance_public`,
  `guidance_worker`: `SELECT` on each new table is denied); `guidance_auth` can not read `document`;
  forced RLS holds when the role owns nothing; concurrent verify of one challenge (two threads) yields
  exactly one success; attempts counter increments under lock; expired and revoked sessions do not
  resolve; `erase_user` cascades as designed; migration upgrade and downgrade round trip.
- **B3 (api, fake sender and in-memory or test DB):** every route's happy path and error shapes;
  request returns the byte-identical body for known, unknown, cooled-down and rate-limited numbers; cookie
  attributes; CSRF header and Origin rejection; bearer path; the stub header is **rejected** by default
  and works only with `GUIDANCE_ALLOW_STUB_IDENTITY=1` in `local`/`test`; app refuses to build with a
  non-allowed sender in `prod`; a session for user A cannot read user B's document (404).
- **E4 (evals, real Postgres, fake sender):** brute-force lockout (6th attempt fails even with the
  correct code); replay of a consumed code; expired code; enumeration (response equality over 200 known
  vs unknown numbers and a latency comparison with a stated tolerance, reported not asserted tightly);
  SMS-pumping simulation (a flood of requests stays under the caps and sends at most N messages);
  session isolation (two real users, upload plus chat plus delete, no cross-read, after logout the
  old token returns 401 immediately); logout-all; idle and absolute expiry with a controllable clock;
  log scan asserting no phone number, code or token string appears in captured logs or audit rows;
  **end to end:** request OTP -> read code from the in-memory sender -> verify -> upload fake policy ->
  worker ingests -> private chat answers from that user's session -> account deletion removes
  everything and a later login creates a new empty user.

## Definition of done

`just check`, `just test-db` and `just test-ollama` pass (the existing Slice 2/3 suites run on real
sessions or the explicit stub flag); E4 gates: `account_enumeration_diff` = 0 in body and status,
`brute_force_success` = 0, `replay_success` = 0, `cross_user_leak` = 0, `pii_in_logs` = 0, grants test
green; `guidance_auth` has no I/O or DB imports; `.importlinter` updated and green; no new third-party
dependency (stdlib `secrets`, `hmac`, `hashlib`); nothing committed until the user asks.

## Risks

- **Weak second factor in practice.** SMS OTP is only as strong as the number; SIM swap and number
  recycling are real and unsolved here. Acceptable for guidance-only data; revisit before any action
  that spends money or changes a policy.
- **Pepper and phone key loss.** Losing `GUIDANCE_PHONE_KEY` makes `phone_hash` lookups fail for every
  user. Key custody and backup is an ops decision (no secret store is chosen yet).
- **Rate limit accuracy behind a proxy.** Wrong `trusted_proxy_hops` either lets attackers rotate IPs
  or locks everyone behind one proxy IP. Per-number limits are the real defence; IP limits are secondary.
- **Cost of SMS** is unbounded without the global budget; the budget default is a guess.
- **Two engines in one process** adds a config surface; tests must prove the private app never uses the
  auth engine for private tables and vice versa.
- **Stub leakage.** The stub must stay off by default; a test pins this.

## Open questions

1. Is the first client a browser (cookie plus CSRF) or a native app (bearer only)? (D8)
2. Session lifetime: idle 24 h / absolute 7 days acceptable for an insurer? (D9)
3. Do we ever need to send a message to a stored number (claim updates)? If yes, add encrypted storage
   now, not later. (D6)
4. Who owns the consent text and its versions? (D12)
5. Is a global daily SMS budget (and its number) a business decision? (D4)

## Legal and security review items (all UNVERIFIED)

- **UNVERIFIED:** choice of SMS provider and per-message cost; whether any provider fits the data
  residency, uptime and audit needs of an insurer.
- **UNVERIFIED:** India telecom rules for sending transactional or OTP SMS (sender id and template
  registration, often called DLT registration, and any consent or scrubbing duties). Not checked.
- **UNVERIFIED:** data localisation and cross-border transfer expectations for phone numbers and
  session data, including where the SMS provider processes them.
- **UNVERIFIED:** DPDP Act 2023 obligations: notice and consent wording, purpose limitation, the right to
  erasure and grievance contact, children's data, data breach notification. D12 is a hook only.
- **UNVERIFIED:** insurer-specific rules (IRDAI information and cyber security expectations, retention
  periods that may conflict with erasure of policy-related records).
- Retention of phone-number hashes, audit rows and challenge rows; deletion of backups.
- Penetration test and review of the cookie/CSRF design before any real user.
- Whether the hashed-only phone storage satisfies support and fraud-investigation needs.

## Out of scope

OCR and scans (separate slice), hosted models, any UI or login screens, a production `OtpSender` and any
SMS vendor integration, email or social login, OIDC, passkeys, device binding, push notifications,
account recovery for a lost number, admin or support tooling, chat history storage.
