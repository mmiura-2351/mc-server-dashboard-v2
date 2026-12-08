# webui/

The single-page web UI for mc-server-dashboard v2 (React + TypeScript + Vite).
A self-contained npm package mirroring how `api/` and `worker/` are
self-contained ([`docs/ui/WEBUI_SPEC.md`](../docs/ui/WEBUI_SPEC.md) Section 7.6).

The app is a React Router SPA: `src/App.tsx` declares the routes, `src/shell/`
is the application shell, `src/pages/` holds the feature pages, `src/auth/` the
session lifecycle, `src/permissions/` the active-community and permission-driven
rendering, and `src/i18n/` the translations. Data access goes through a TanStack
Query provider and the generated OpenAPI client (below). The UI is
**same-origin** with the API, which ships no CORS (Section 7.7); in development
the dev-server proxy (below) provides that single origin.

## Prerequisites

- Node — the version is pinned in [`.nvmrc`](.nvmrc) (`nvm use`); see `engines`
  in [`package.json`](package.json).
- npm — pinned via `engines.npm` (enforced by `engine-strict=true` in
  [`.npmrc`](.npmrc)) and matched in CI, so `package-lock.json` regenerates
  deterministically. Run `npm install -g npm@<engines.npm>` if your npm differs.

## Setup

```sh
npm ci
```

Installs the toolchain from the committed `package-lock.json`.

## Commands

Run from this directory (`webui/`):

| Task                  | Command             |
| --------------------- | ------------------- |
| Dev server            | `npm run dev`       |
| Build                 | `npm run build`     |
| Test                  | `npm run test`      |
| Lint                  | `npm run lint`      |
| Format (apply)        | `npm run format`    |
| Type check            | `npm run typecheck` |
| All gates             | `npm run check`     |
| Regenerate API client | `npm run openapi`   |

`npm run check` aggregates lint + typecheck + test + build; the repo-root
`make check` runs the same gates through the granular `webui-lint`,
`webui-test`, and `webui-build` targets. The Vitest unit suite (`npm run test`)
covers `src/`; the Playwright E2E suite (below) is a separate, slower path that
is **not** part of `npm run check` or `make check`.

## End-to-end tests (Playwright)

The E2E suite (`webui/e2e/`) drives the real UI in a browser against a **real
API + Postgres** over the critical flows — register/login/session/logout, admin
community provisioning, the server-create wizard, and community member +
role management. Chromium only.

The suite runs against the Vite **dev** server (so the
dev-server proxy keeps the browser same-origin with the API, exactly as
production does), with the API booted against a throwaway Postgres with the
migrations applied and seeded with a platform admin.

One-time browser install:

```sh
npx playwright install chromium
```

Run the whole suite from the repo root (boots Postgres via Docker, the API, the
admin, and the browser, then tears it all down):

```sh
make webui-e2e
```

Pass extra `playwright test` args through `ARGS`, e.g. a single spec or the
Playwright UI:

```sh
make webui-e2e ARGS=auth.spec.ts
make webui-e2e ARGS=--ui
```

Notes:

- No worker runs in the harness, so a created server parks unassigned/stopped —
  the suite asserts creation + card rendering, not a running state.
- The server-create flow reads the real version catalog (Mojang/PaperMC/…); the
  API has no offline catalog seam, so that flow needs network to those
  manifests, the same dependency the API has in production.
- Override the API the UI proxies to with `MCD_E2E_API_URL`; the orchestration
  knobs (`MCD_E2E_API_PORT`, `MCD_E2E_PG_PORT`, `MCD_E2E_REUSE_DB` +
  `MCD_E2E_DATABASE_URL`) are documented in `scripts/run_webui_e2e.sh`.

## API client

The UI codes against a TypeScript client generated from the API's OpenAPI schema
(WEBUI_SPEC.md 7.6), not against hand-written types:

- [`openapi.json`](openapi.json) — the schema, exported from the FastAPI app.
- [`src/api/schema.ts`](src/api/schema.ts) — generated types
  ([`emit_schema_ts.py`](../api/src/mc_server_dashboard_api/emit_schema_ts.py));
  do not edit by hand.
- [`src/api/client.ts`](src/api/client.ts) — a thin typed `fetch` helper keyed
  off the generated `paths`. Feature call sites build on this.

Both generated files are committed. Regenerate them whenever the API surface
changes:

```sh
npm run openapi
```

This runs two steps (also runnable on their own): `openapi:export` shells out to
`api/` (`uv run python -m mc_server_dashboard_api.export_openapi`) to dump the
schema hermetically — no running server, database, or network — then
`openapi:generate` runs `uv run python -m mc_server_dashboard_api.emit_schema_ts`
to write `schema.ts` from it. A clean working tree after `npm run openapi` means
the committed client is up to date.

The emitter translates a fixed list of keys for each kind of OpenAPI object. The
list holds every key the API's document uses today, and these:

- `pattern`, `minItems`, `maxItems` and `exclusiveMaximum`, which only validate
  values;
- `description` on a parameter or a request body;
- `required` on a response header;
- the `options` and `trace` operations of a path.

Generation stops when a route brings in any other key, such as `const` or
`oneOf`. It also stops on a character the emitter does not put in a JSDoc
comment: a control character other than tab, line feed and a CRLF, U+2028,
U+2029 or a byte order mark. It looks for these only in text that becomes a
comment: the title, summary, description, format and default of a property,
parameter, header, request body, response, operation or component schema, with
an object or array default taken as its JSON text. Text that never becomes a
comment, such as the description of an `items` schema, is not checked. The
error names the place in `openapi.json`, and `schema.ts` is left as it was.
Through `npm run openapi`, `openapi.json` has already been rewritten by then.
Teach the emitter the new construct in the same change.

Freshness is enforced by a drift gate: `make openapi-check` (run by `make check`
and the `openapi` CI workflow) regenerates these files and fails if they drift
from the committed copies, so a route change that landed without `npm run
openapi` is caught before merge.

## Dev-server proxy

The browser only ever talks to the Vite dev server, which proxies the single
`/api` prefix — the entire HTTP API, REST **and** the WebSocket event streams —
to a local API, so the UI and the API share one origin and no CORS is added
anywhere (WEBUI_SPEC.md 7.7). Start a local API on its `http_port` (default
`8000`), then `npm run dev`; requests under `/api` reach the API, and every other
path falls through to the SPA. Because the whole API is namespaced under
`/api`, no API path is ever also an SPA route, so the proxy needs no
Accept-header bypass for deep links. Point the proxy elsewhere with
`VITE_API_PROXY_TARGET` (e.g. `VITE_API_PROXY_TARGET=http://localhost:9000 npm run dev`).
