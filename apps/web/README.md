# guidance-web

Plain TypeScript web front end (docs/SLICE-8.md). Dev dependencies only (`typescript`, `@types/node`).

## Unit tests and gates

In `apps/web`, on a host with Node 24 and `node_modules` installed. From the repository root the
container equivalents are `just web-setup`, `just web-check`, `just web-test`, `just web-build`.

```powershell
npm run typecheck
```

```powershell
npm test
```

```powershell
npm run check:static
```

```powershell
npm run check:contract
```

```powershell
npm run check:a11y
```

| Command | What it checks |
| --- | --- |
| `typecheck` | `tsc` over `src/` and `tests/` |
| `test` | all unit and view tests, the gate tests (with their broken variants), contract and accessibility tests |
| `check:static` | builds `dist/`, then: DOM sinks, storage, console, third-party URLs, forbidden wording, CSP, contrast, 44 px controls, runtime dependencies, JavaScript size |
| `check:contract` | every API call's method, path, query, JSON body and response type against `docs/api/*.openapi.json` |
| `check:a11y` | heading, label, name, landmark, tabindex and error-role structure of every screen (no axe-core) |

## Staff screens (library review, Slice 9)

A second bundle, `src/admin/` with its wording in `src/strings/admin.ts`, built to `dist-admin/` by the
same `npm run build`. It calls only `/library/*` and must be served by the library app's own origin.
The library app does not serve static files yet. For development, after `npm run build`, with the
library app on :8002 and `GUIDANCE_LIBRARY_ALLOWED_ORIGINS=http://localhost:3002`:

```powershell
npm run dev:admin
```

The customer size gate counts `dist/` only. The wording gate allows the API's exact values
`approve`, `approved`, `approver` in `src/admin/`; the screens say "Publish".

## Browser smoke test

Needs Edge or Chrome on the host and the fixture API (fake data, fake models, in memory; Python, so
it runs in the dev container). Without them it prints `skipped: <reason>` and exits 0. That is not a
pass. All commands are run from the repository root; the dev image and its `main` virtualenv must
exist (`just setup`), and ports 3000 and 18002 must be free.

1. Build the page (in `apps/web`):

```powershell
npm run build
```

2. Start the fixture API, the dev server and the control forwarder in one container (repository root;
   leave it running):

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm --no-deps --name guidance-web-smoke -p 127.0.0.1:3000:3000 -p 127.0.0.1:18002:18002 dev node apps/web/tools/smoke.mjs --serve
```

3. When it prints `SMOKE_READY`, run the test on the host (in `apps/web`, second terminal):

```powershell
node tools/smoke.mjs --app http://localhost:3000 --control http://127.0.0.1:18002
```

4. Stop the container:

```powershell
docker stop guidance-web-smoke
```

For another virtualenv, add `-e TASK=<id>` to step 2. If fixture API servers are reachable from the
host, the smoke test can start the dev server itself:
`node tools/smoke.mjs --public URL --private URL --control URL` (or `SMOKE_PUBLIC_API`,
`SMOKE_PRIVATE_API`, `SMOKE_CONTROL`, `SMOKE_APP`, `SMOKE_BROWSER`). The current fixture server binds
`127.0.0.1` only, so that form does not reach a server inside a container.

The smoke test signs in with a made-up number, checks that the `__Host-` session cookie survives a
reload on `http://localhost`, uploads a generated one-page PDF, asks a question, builds a checklist,
signs out, and checks for CSP violations, console errors, foreign requests, stored data, missing CSRF
headers and text in URLs. It prints step names and ids only. It does not force busy or timeout errors,
confirm a field, or run axe-core.
