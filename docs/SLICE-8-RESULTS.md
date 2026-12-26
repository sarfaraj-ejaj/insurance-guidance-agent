# Slice 8 results: web front end

Fake data only, scripted models only (no Ollama). Runs made 2026-12-26 on the Windows host (Node
24.18.0, headless Edge) and in the dev container. Plan and gate definitions: `docs/SLICE-8.md`.

These results prove the page's own rules on small fixtures written by the system's author. They say
nothing about live model output, real phones, screen readers or Safari.

## Gates

Judged by `python -m guidance_evals.web_eval` from the JSON reports of the node checks:
**19 passed, 0 failed, 0 missing, 1 not measured.** "Checked" is the sample size; a gate that checked
nothing counts as missing, not passed.

| Gate | Value | Max | Checked | Measured on |
| --- | --- | --- | --- | --- |
| `web_forbidden_wording_count` | 0 | 0 | 430 | source and built files, `strings.ts` entries, 28 rendered screens |
| `web_disclaimer_missing_count` | 0 | 0 | 16 | rendered answer screens (public and private, each behaviour) and ready claims |
| `web_scan_notice_missing_count` | 0 | 0 | 5 | rendered screens with an OCR reading (fields, chat, claim) |
| `web_ocr_shown_as_final_count` | 0 | 0 | 2 | unconfirmed OCR fields on the document screen |
| `web_provenance_label_wrong_count` | 0 | 0 | 7 | one field per D5 state, plus a second OCR field |
| `web_partial_answer_shown_count` | 0 | 0 | 4 | streams cut after `stage`, mid `final`, before the closing blank line, and an `error` event |
| `web_unsafe_dom_sink_count` | 0 | 0 | 80 | files in `src/`, `public/`, `dist/` |
| `web_storage_use_count` | 0 | 0 | 80 | same |
| `web_third_party_url_count` | 0 | 0 | 80 | same |
| `web_console_outside_logger_count` | 0 | 0 | 80 | same |
| `web_token_or_text_in_url_count` | 0 | 0 | 77 | requests and hash routes of the scripted screens |
| `web_csrf_header_missing_count` | 0 | 0 | 22 | non-GET requests of the scripted screens |
| `web_csp_violation_count` | 0 | 0 | 3 | the dev server's header and the HTML files (static) |
| `web_a11y_structure_violation_count` | 0 | 0 | 35 | 28 rendered screens and 7 CSS touch-target selectors |
| `web_contrast_violation_count` | 0 | 0 | 18 | 9 colour-token pairs, light and dark |
| `web_contract_mismatch_count` | 0 | 0 | 32 | client calls and types against `docs/api/*.openapi.json` |
| `web_axe_serious_count` | **not measured** | 0 | 0 | axe-core is not approved |
| `web_runtime_dependency_count` | 0 | 0 | 1 | `package.json` |
| `web_dist_js_bytes` | 136,993 | 200,000 | 38 | `.js` files in `dist/` |
| `web_isolation_violation_count` | 0 | 0 | 214 | Python sources naming `apps/web`; web imports leaving `apps/web` |

What the table does not say:

- The six gates W6 listed as covered only by view tests (disclaimer, scan notice, OCR shown as final,
  field badge, partial answer, plus CSRF and URL text) are now counted by
  `apps/web/tools/check-views.mjs`. It drives the built shell, views, API client and SSE parser with a
  scripted `fetch` and a minimal DOM. It is **not a browser**: no layout, CSS or real focus.
- `web_csp_violation_count`, `web_csrf_header_missing_count` and `web_token_or_text_in_url_count` also
  have a browser check in `tools/smoke.mjs`. Smoke writes no JSON report, so its counts are **not** in
  the table; it fails its own run if any is non-zero.
- The claim screen has no scan fallback line of its own. When the server sends no notice, the scan line
  under each OCR citation ("our reading of your scan") is what the gate accepts. The real API puts the
  notice in `notices[]`.
- `web_contract_mismatch_count` does not validate fixtures against the snapshot. `GET /v1/auth/me` is
  not verifiable (free-form object in the snapshot). `GET /healthz` is never called by the page.
- `web_isolation_violation_count` is not in the D14 table; it is the D1 guard the plan asks to name. It
  skips Python tests, and `.importlinter` cannot see TypeScript.
- The wording, disclaimer and notice gates see only fixture server text. A wording regression in the
  server must be caught by the server's own evals.
- D14's report-only figures (time to interactive, bytes and requests per screen, first-stage latency)
  were not measured.

Broken variants: `evals/tests/test_web_eval.py` shows every gate in the `web` section fails when its
value is over the bound, and that an unreported gate fails as missing. The node tests
(`tests/contract/gate-reports.test.mjs`, `static-gates.test.mjs`, `contract.test.mjs`,
`tests/a11y/checker.test.mjs`) show the measurements themselves can rise.

## Test and check runs

| Run | Result |
| --- | --- |
| `just web-test` | 247 tests, 247 passed |
| `just web-check` (type check only) | passed |
| `just web-gates` | passed |
| `just sh uv run pytest evals` | 243 passed, no skips |
| `just test` (whole Python suite) | 3097 passed, 255 deselected by the pytest configuration |
| `just lint`, `just types`, `just layers` | clean, 0 pyright errors, 3 contracts kept |
| Browser smoke (fixture container + host Edge) | 10 of 10 steps passed, 99 requests |

Smoke also confirmed that the `__Host-` session cookie (`Secure`, `HttpOnly`, `SameSite=Strict`) sticks
on `http://localhost` and survives a reload (risk R3 did not occur in Edge), and that there is no
sideways scroll at 360 px.

## The `model_failure` line in a passing smoke run

It is a gap in the test fixture, not a product fault. One line is logged per private chat question:
`task=verify`, `error=GatewayError` (reproduced against the fixture app; my smoke run logged it once).
After an "appears covered" result the private flow asks the model, with `Task.VERIFY`, for an opposing
clause (`_challenge` in `private_chat.py`). `fixture_server.py` scripts no `VERIFY` reply, so its
gateway raises, the flow ignores the failed check and answers with the verified quote.

Consequence: the smoke and fixture tests never exercise a successful challenge pass. Scripting
`Task.VERIFY: {"found": false}` in `PRIVATE_REPLIES` would remove the line (owner: `apps/api/tests`).

## Not exercised

- Busy (`503`) and timeout (`504`) screens in a browser: the fixture server cannot force them. They are
  covered by view tests with scripted responses only.
- Confirming, correcting or rejecting a field in a browser, against a real API.
- axe-core: not approved for download, so no axe audit.
- Real phones, screen readers, Safari, Firefox, Chrome.
- Live models: no web run used Ollama.
- The production reverse proxy; the private app has no allowed-origin setting for staging or
  production (R4).

## Open items

1. **Fixed after the runs above: edit buttons on `needs_review` documents.** The API accepts field edits
   only on `ready` documents (Slice 6), and `needs_review` means nothing could be read. The page no longer
   offers confirm, change or reject there and tells the user to upload a clearer copy or read it again.
   After the fix: `just web-test` 251 passed, `just web-gates` passed (not tried in a real browser).
   Still true for other API clients: the 409 says "not ready", which suggests waiting will help.
2. **Claim refresh is synchronous.** `POST /v1/private/claims/{id}/refresh` generates inside the request
   (create returns `202` and is polled). A slow refresh holds the connection with no progress.
3. **The fixture server has no `--host` option** (binds `127.0.0.1`), so a dev server on the host cannot
   reach a fixture in a container directly; `smoke.mjs --serve` works around it inside the container.
4. `just web-check` runs only the type check, while the Definition of done expects it to cover static
   gates, tests and contract tests. Today that is `web-check`, `web-gates` and `web-test` together.
5. No `just` recipe writes the JSON reports or runs the web gate evaluation, and `check-views.mjs` has
   no npm script; CI does not run `web_eval` through these commands.
6. The fixture `VERIFY` reply described above.

## Manual screen-reader checklist: NOT YET PERFORMED

Nobody has run this. Suggested pairs: NVDA with Edge on Windows, TalkBack with Chrome on Android,
VoiceOver with Safari on iOS. Use fake data only.

- [ ] Every screen announces its single heading on arrival, and focus moves to it after navigation.
- [ ] The skip link is first in tab order and lands in the main content.
- [ ] Login: phone and code inputs are announced with labels; errors are read once and focused.
- [ ] Documents: upload control, kind picker and each row's buttons say which document they act on.
- [ ] Fields: badge, "Needs your confirmation" and "not used until you confirm it" are read with their
      field; a scan reading does not sound confirmed.
- [ ] Field editor: the validation message is tied to the input.
- [ ] Chat: stage labels are announced politely, without repeats; the answer heading receives focus.
- [ ] Chat: scan notice and disclaimer are reachable and read in full.
- [ ] Citations: quote, page, and "highlight starts / ends" are announced around the marked text.
- [ ] Claim: progress is announced at a tolerable rate; each tick control names its item.
- [ ] Error boxes (busy, timeout, offline) are announced; "Try again" is reachable.
- [ ] Account: the delete flow states what will be deleted before it happens.
- [ ] At 200 % zoom and 320 px width, reading and focus order stay sensible.

## Reproduce

From the repository root, PowerShell, one command per block.

```powershell
$env:PATH = "$env:LOCALAPPDATA\Microsoft\WinGet\Links;" + $env:PATH; $env:TASK = "e8"
```

```powershell
just setup
```

```powershell
just web-setup
```

```powershell
just web-test
```

```powershell
just web-check
```

```powershell
just web-gates
```

```powershell
just sh uv run pytest evals
```

```powershell
just test
```

```powershell
just lint
```

```powershell
just types
```

```powershell
just layers
```

Gate reports (host Node, with `apps/web/node_modules` installed):

```powershell
npm --prefix apps/web run check:static -- --json ../../.data/web/static.json
```

```powershell
npm --prefix apps/web run check:contract -- --json ../../.data/web/contract.json
```

`check-views.mjs` reads `dist/`, which `check:static` has just built.

```powershell
node apps/web/tools/check-views.mjs --json .data/web/views.json
```

```powershell
just sh uv run python -m guidance_evals.web_eval .data/web/static.json .data/web/contract.json .data/web/views.json
```

Browser smoke (ports 3000 and 18002 free; build first, leave the second command running):

```powershell
npm --prefix apps/web run build
```

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm --no-deps --name guidance-web-smoke -e TASK=e8 -e UV_PROJECT_ENVIRONMENT=/opt/venv/e8 -p 127.0.0.1:3000:3000 -p 127.0.0.1:18002:18002 dev node apps/web/tools/smoke.mjs --serve
```

In a second terminal, after it prints `SMOKE_READY`:

```powershell
node apps/web/tools/smoke.mjs --app http://localhost:3000 --control http://127.0.0.1:18002
```

```powershell
docker stop guidance-web-smoke
```
