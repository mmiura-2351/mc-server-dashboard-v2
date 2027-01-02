# Auth API contract

> Status: **Reference** · Audience: contributors to `api/`, Web UI session layer
>
> The status-code and transport contract for the `/auth/*` endpoints (login,
> refresh, logout) and the `/users/me/sessions` session-management endpoints. It
> exists so contract changes have a place to land and a reviewer can diff a change
> against a documented baseline instead of re-deriving it from the router. **Code
> is the source of truth** (`api/src/mc_server_dashboard_api/identity/api/auth.py`
> and `.../identity/api/users.py`); where this doc and the router disagree, the
> router wins and this doc is stale.
>
> **Scope.** The `/auth/*` endpoints and the `/users/me/sessions` session
> endpoints (Section 7). Token issuance/verification semantics
> (FR-AUTH-2) live behind the `TokenService` Port
> ([`ARCHITECTURE.md`](ARCHITECTURE.md) Section 5.1); the brute-force / lockout
> behaviour that login participates in is owned by [`SECURITY.md`](SECURITY.md);
> the tunable token TTLs and cookie knobs are owned by
> [`CONFIGURATION.md`](CONFIGURATION.md) Section 5.3 and are referenced, not
> duplicated, here.

## Table of Contents

1. [Endpoints at a glance](#1-endpoints-at-a-glance)
2. [Error body shape](#2-error-body-shape)
3. [Token transport: body vs cookie](#3-token-transport-body-vs-cookie)
4. [Refresh rotation and the reuse grace window](#4-refresh-rotation-and-the-reuse-grace-window)
5. [CSRF posture](#5-csrf-posture)
6. [Audit events](#6-audit-events)
7. [Session management endpoints](#7-session-management-endpoints)
8. [Related documents](#8-related-documents)

## 1. Endpoints at a glance

The entire HTTP API is namespaced under `/api`, so the auth endpoints are
`/api/auth/*`. The reason codes and `/users` / `/admin/users`
paths referenced below carry the same prefix.

Request and response bodies, where an endpoint has one, are JSON. Success and
failure status codes of the four endpoints:

| Endpoint | Success | Body | Failure |
|---|---|---|---|
| `POST /api/auth/login` | `200` | access token only + `Set-Cookie` (always) | `401` invalid credentials |
| `POST /api/auth/session` | `200` | access token only; **no `Set-Cookie`** (does not rotate) | `401` invalid/expired/revoked cookie, **or** no cookie |
| `POST /api/auth/refresh` | `200` | access token, plus the rotated refresh token only if the request sent one in its body; `Set-Cookie` only if the request carried the cookie | `401` invalid/expired/revoked token, **or** no token in either transport |
| `POST /api/auth/logout` | `204` | empty; clearing `Set-Cookie` only if the request carried the cookie, and not another user's (below) | — (idempotent; see below) |

Notable contract points, each verifiable in the router:

- **`POST /auth/login`** returns the FastAPI default `200` on success with a
  `{access_token, token_type: "bearer"}` body (no `refresh_token` — the cookie is
  the sole refresh-token transport from login), and always sets the
  refresh cookie (it is the entry point that grants it). Both failure modes —
  unknown user and wrong password — collapse to a single `401` with no detail
  that distinguishes them (username-enumeration defence,
  [`SECURITY.md`](SECURITY.md) Section 2).
- **`POST /auth/session`** is the Web UI **bootstrap** path: it turns
  the httpOnly refresh cookie into a fresh **access token** and nothing more. It
  is cookie-only (no request body) and **does not rotate** — it emits no
  `Set-Cookie` and never mints a new refresh secret, so a page load / F5 cannot
  race an in-flight rotation and leave a revoked predecessor cookie in the jar (a
  torn rotation of that kind would revoke the token family and bounce the user to
  `/login`). A missing cookie, or an unknown / expired / revoked one, returns
  the uniform `401`. Because restore never rotates, a re-presented rotated
  predecessor is just an invalid token here — it does **not** trip
  reuse-detection and does **not** revoke the family (that responsibility stays on
  `/auth/refresh`; see Section 4). Non-browser clients do not use this endpoint;
  they use `/auth/refresh`, which rotates the refresh token they hold.
- **`POST /auth/refresh`** with an empty / `{}` body **and** no cookie returns
  `401` *without invoking the use case* — a uniform `401`, not the `422` a missing
  required field would otherwise produce. An
  unknown / expired / revoked token also returns `401`; the client cannot tell
  the cases apart.
- **`POST /auth/logout`** ends the presented token's whole sign-in session —
  every token rotated from the same login, including a successor whose refresh
  response has not reached the client yet — and leaves the user's other sessions
  alone (Section 4). With no token in either transport it returns `204`, not
  `422`. Logout is idempotent: with nothing to revoke it is a clean `204` and
  emits no enumeration signal. A token past its `expires_at` is an unknown one
  here too, as on refresh and restore: it revokes nothing, even when its
  session went on in a successor. The body may name the caller's own user in
  `user_id`, as the web UI does. The browser's tabs share the cookie, so it may be
  of another user, who has signed in in another tab since. Each presented token
  is then judged by itself: a session of another user than the named one is left
  alone. The `204` clears a cookie that the request carried unless its session was
  left alone, whatever became of the body token's. A logout is audited only when
  it ends a session (Section 6). The value is taken as given: it
  can only narrow what the presented tokens end. It does tell a caller who holds a
  token whether that is another user's. A malformed body (e.g. a
  present-but-empty `refresh_token`, which violates `min_length=1`) does fail
  validation with `422`.

The `401` responses carry `WWW-Authenticate: Bearer`.

A `POST /auth/login` `401` additionally carries `Retry-After: <delta-seconds>`
when brute-force protection ([`SECURITY.md`](SECURITY.md) Section 2) rejected the
request *before* the password was verified — that is, when the account is already
locked or the source IP is already throttled. The value is a
non-negative integer count of seconds — the `delta-seconds` form of
`Retry-After` (RFC 9110 Section 10.2.3), never an HTTP-date:

- **IP throttled** — the configured `ip_window_seconds` in full, not the time
  remaining in the window. The IP check runs first, so this value is the one
  reported when a locked account is also throttled by its source IP.
- **Account locked** — the seconds remaining until the lockout expires, rounded
  up, with a floor of `1`.

Every other login `401` omits the header: a plain credential failure (unknown
user, wrong password, deactivated account) has no throttle to report, and neither
does the attempt that *crosses* a threshold and triggers the lock — that attempt
is still verified and answered like any other, and only the attempts after it are
blocked and carry `Retry-After`. The header is likewise absent when brute-force protection is
disabled. `Retry-After` is unique to login: the `401`s from `/auth/refresh` and
`/auth/session` never carry it.

The header is the only way a client can tell a throttled rejection from a plain
one — the status code, the problem body, and the `invalid_credentials` reason are
deliberately identical across every failure path (Section 2).

## 2. Error body shape

Every error response across the HTTP surface is RFC 9457
`application/problem+json` (central module
`api/src/mc_server_dashboard_api/http_problem.py`). One body shape — the client
branches on exactly one contract:

```json
{
  "type": "urn:mcsd:error:<reason>",
  "title": "<HTTP status phrase>",
  "status": 401,
  "reason": "<reason>"
}
```

- `type` is a stable, non-resolvable `urn:mcsd:error:<reason>` URN; the machine
  code is its terminal segment **and** is surfaced verbatim as the `reason`
  extension member, so clients switch on `reason` without parsing the URI.
- A `422` validation failure adds an `errors` extension member (the per-field
  list) and uses `reason: "validation_error"`. A malformed (non-UUID) path id
  (e.g. `server_id`, `community_id`) is a standard FastAPI path-param validation
  error and likewise yields a `422`, reported once.
- A request string carrying a NUL (U+0000) or a lone surrogate, which
  PostgreSQL cannot store and UTF-8 cannot encode, is a `422`
  `validation_error` on every route, before the route's own checks (issue
  #4520). That covers every query and path parameter value, and every key and
  string value of a JSON body; a multipart or binary body is not inspected.
  The entry's `type` is `string_contains_nul` or `string_unicode`, and its
  `loc` names the place (a bad object key is named by its object).
- A `403` permission denial (the membership permission gate) keeps the stable
  `reason: "forbidden"` and adds a `permission` extension member naming the
  required permission code (e.g. `"permission": "server:start"`), so the Web UI
  can name the missing permission in its denial toast (WEBUI_SPEC.md Section 7.4).
  This exposes only which permission a known endpoint requires —
  static catalog data (WEBUI_SPEC.md Section 2.2) — not resource existence.
- A `503` with `reason: "worker_unavailable"` from a server's `start`, `stop`
  or `restart` adds a `worker_state` extension member when the API knows why
  the assigned Worker gave no answer: `"not_connected"` when it was not
  connected or its session ended while the command waited, `"no_answer"` when
  it is connected but the command was not answered in time, or when the final
  snapshot a stop of a held server took again failed with its upload still
  being committed at the end of the snapshot budget (issue #4004). The member is
  absent when the Worker itself answered that its container backend did not
  cooperate, and when a data-plane setting the API needs is missing. The two
  states need different recovery: a Worker that is not connected gets none on
  its own ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6, "A Worker that
  never reconnects"), so the Web UI words them apart (WEBUI_SPEC.md Section
  7.4). Other routes that answer `worker_unavailable` do not carry it. A
  `stop` of a server held by a refused final snapshot whose Worker is not
  connected also carries a `detail`: the stop released nothing, and the
  detail names what releases the server (issue #4111; CONFIGURATION.md
  Section 5.6).
- A `409` with `reason: "pinned_worker_unavailable"` from a server's `start`
  adds a `worker_state` member naming why the Worker a platform admin pinned
  the server to cannot take it (issue #4096): `"not_connected"` when it has
  not finished registering with the running API or its session is gone,
  `"draining"`
  when it is drained, and `"full"` when it is at its advertised server cap or
  lacks the memory the server declares. A pinned server is placed on no other
  Worker, so the server stays stopped and unassigned, and nothing is
  dispatched. Each start is refused so until that Worker can take the server
  or a platform admin changes the pin
  ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6).
- A `503` with `reason: "no_eligible_worker"` from a server's `start` adds a
  `worker_state` member naming why no Worker can take a server that is not
  pinned (#5787): `"not_connected"` when no Worker has finished registering
  with the running API or their sessions are gone, `"draining"` when none
  takes placements and one or more connected ones are drained,
  `"at_server_cap"` when every one that takes placements is at its advertised
  server cap, and `"insufficient_memory"` when one or more have a free slot
  but none of those the memory the server declares, or when none would have
  that memory even with nothing running, whatever its slots. The server stays
  stopped and unassigned, and nothing is dispatched. The state is about the
  Workers registered with the running API so far. Just after an API restart, any
  of the four can clear by waiting, once a Worker that can take the server
  registers. Otherwise only `"not_connected"` may.
- A `503` with `reason: "worker_not_yet_reconnected"` from a server's `stop`
  says the stop would have released the server from a Worker that has not
  registered with the API since it started, while less than
  `reconciler.grace_seconds` has passed since its control-plane listener
  started, and released nothing (issue #3966; CONFIGURATION.md Section 5.6).
  It carries `Retry-After: <delta-seconds>`, the seconds left until that
  grace ends, rounded up, and no other member.
- Some answers also carry RFC 9457's own `detail` member: an English text,
  for a person, that says what the `reason` alone does not. These carry it,
  and no others (issue #3876):
  - `409 server_assigned`, on every route that answers it: what holds the
    server and when to try again (WEBUI_SPEC.md Section 2.3).
  - `422 invalid_archive` from a backup upload (`POST …/backups/upload`): the
    refusal, and for a member its name and why. From a files upload with
    `extract=true`, only for a tar.gz past the header limits or the gzip
    member cap, naming the limit. Other `invalid_archive` answers, a server
    import's among them, carry none.
  - `409 backup_unreadable` from a restore (`POST …/backups/{id}/restore`)
    whose read found the backup's root `server.properties` past 4 MiB: that it
    is, and the cap (issue #5065). So does one whose read found that file
    would be past 4 MiB once this server's platform keys are written to it,
    by the restore and the server's next start: that it would be, and the cap
    (issue #5115). Other `backup_unreadable`
    answers carry none.
  - `409 store_not_owned` from `POST /versions/jar-pool/gc`: the store owner
    marker and both installations ([`STORAGE.md`](STORAGE.md) Section 4.3).
  - The held-stop `503 worker_unavailable` above.
- A `503` with `reason: "seed_failed"` from a server create or import adds a
  `server_id` extension member naming the server the request created: its row
  committed, but its working set or, for an import, its plugin rows did not
  finish. The member tells the caller which server it created, as a `201`
  would have, so the Web UI can open it (issue #4068). It is absent when a
  delete removed that server before the request ended, which leaves nothing
  to open (issue #4416). The same reason on other routes does not carry it.
  A `503` with `reason: "bedrock_port_range_exhausted"` from an import or a
  modpack creation adds it too (issue #5843): the server's Geyser found no free
  Bedrock port, so its plugin rows did not finish.
- A `409` with `reason: "plugin_jar_missing"` from a client-modpack download
  (`GET …/client-mods/download` and `…/client-mods/mrpack`) adds a `plugins`
  extension member: `{id, display_name}` of every plugin whose jar is missing
  (issue #5836). The same reason on other routes, which name one plugin in
  their path, does not carry it.
- A `413` with `reason: "credential_required_for_body"` refuses a body past
  64 KiB that carries no valid credential: none, an invalid one, an expired
  token, or a deactivated account's ([`SECURITY.md`](SECURITY.md) Section 5).
  It carries no other member. It stands in for the route's `401`, so a client
  refreshes its access token and sends the request again. Only a route that
  reads the body before it checks the caller gives it: one that declares a
  JSON body, or an upload route sent `multipart/form-data`. The data-plane
  snapshot route, a route that requires a credential and declares no body, and
  an upload route sent another content type answer their `401` first, at any
  size; a body that is not empty on a `GET`, `HEAD` or `OPTIONS` is
  `413 request_too_large` before any route runs. A body past the
  route's own cap is a different `413` reason (`request_too_large`,
  `file_too_large`, ...) and does not ask for a refresh. So is a request
  that would leave a file past its cap, such as a settings `PATCH` or a
  resource-pack change that would take `server.properties` past 4 MiB
  (`file_too_large`, issue #5125).
- A `503` with `reason: "database_unavailable"` can answer any request while
  the API's database is unavailable: it refuses the connection, is full, is
  starting up or shutting down, no pooled connection to it frees up in time, or
  the connection was lost mid-request. It carries `Retry-After: 5` and no
  other member; retrying later is the remedy.
  A write whose connection was lost during its commit may have been applied
  even so, as with any request that gets no answer. The API logs each cause of
  the outage (the error's type and the first line of its message) as one
  WARNING line at most every 30 s, with each request's traceback at DEBUG.
  Any other database failure, a protocol violation (SQLSTATE `08P01`) and a
  driver error on a live connection among them, stays a `500 internal_error`
  with its traceback logged. An outage during a lifecycle-lock check answers
  `503 lifecycle_lock_lost` instead ([`DATABASE.md`](DATABASE.md) Section 7),
  which is retryable as well.
- A `507` with `reason: "insufficient_storage"` says the API's temporary
  directory filled (`ENOSPC`, or `EDQUOT` for a quota) while an upload's file
  part was spooled there, on any of the six multipart upload routes, while a
  server import or a files upload's extract decompressed its archive's members
  there, while a resource-pack upload wrote a nested or repacked pack there, or
  while a creation from a modpack wrote its pack and the files it downloads
  there (issues #5056, #5459, #5659). No server, server file or resource pack is
  created or changed. A jar that a modpack creation had already downloaded stays
  in the plugin cache until its garbage collection. It carries no other member. The API logs one WARNING
  line naming the errno and the directory. Freeing space is the remedy; the
  same request then succeeds. A full store is not answered so: it keeps the
  answers its routes give ([`STORAGE.md`](STORAGE.md) Section 3). Any other
  failure of the temporary file an upload is spooled to is a `500
  internal_error`, with its traceback logged.

Reason codes the `/auth/*` endpoints emit:

| Status | `reason` | When |
|---|---|---|
| `401` | `invalid_credentials` | login failure, every refresh failure (missing / unknown / expired / revoked / reused token), **and** every session-restore failure (missing / unknown / expired / revoked cookie) — the router raises one uniform `401` for all of them, so the reason does not distinguish login from refresh from restore |
| `422` | `validation_error` | a malformed request body (e.g. login with an empty or whitespace-only `username` or one past 512 characters, an empty `password` or one past 1024 characters, or a present-but-empty `refresh_token` or one past 256 characters) |
| `503` | `password_verification_unavailable` | the password hashing service is unavailable: the hasher itself failed (e.g. argon2 out of memory or threads). Among the `/auth/*` endpoints, login only: the password could not be checked, which is not a credential failure, so the attempt leaves no record and no lockout of its own, though it counted toward the thresholds while it was being checked ([`SECURITY.md`](SECURITY.md) Section 2). Retrying is the remedy. Outside `/auth/*`, the endpoints that check or hash a password answer the same `503`: password change `PUT /users/me/password` and account deletion `DELETE /users/me` when their password re-check fails this way, and registration `POST /users`, password change and admin user creation `POST /admin/users` when hashing the new password does. A registration answered `503` has already used a slot of the per-IP registration cap, which records the attempt before hashing ([`CONFIGURATION.md`](CONFIGURATION.md) Section 7.4), so repeated retries from one IP can reach its `429 registration_throttled` |

Note the refresh failure path deliberately reuses the `invalid_credentials`
reason rather than a token-specific code: the contract leaks no signal that would
distinguish *why* a refresh was rejected.

The same problem+json shape carries the password-policy `422` reason codes
emitted outside `/auth/*` by the user-management endpoints (registration
`POST /users`, password change `PUT /users/me/password`, admin user creation
`POST /admin/users`). Those codes — `too_short`, `too_long`,
`too_long_for_bcrypt`, `insufficient_complexity`, `common_password`,
`contains_user_info`, `simple_pattern` — are enumerated in
[`SECURITY.md`](SECURITY.md) Section 1.

## 3. Token transport: body vs cookie

The refresh token rides two transports: the JSON body that non-browser clients
use, and an httpOnly cookie for the Web UI session
([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 7.1). Login returns only the access
token in the body and delivers the refresh token solely via the cookie. Refresh
answers in the transport the token came by: a request that sent a refresh token
in its body gets the full access + refresh pair in the body, and one that sent
only the cookie gets the access token alone, with the rotated refresh token in
the cookie. So the Web UI's page script never reads a refresh token.

**Cookie attributes** (set on login and on a password change):

```
Set-Cookie: <name>=<token>; HttpOnly; Secure; SameSite=Strict; Path=/api/auth; Max-Age=<refresh TTL>
```

The cookie name (`mcd_refresh` by default) and the `Secure` flag are operator
knobs (`auth.token.refresh_cookie_name`, `auth.token.refresh_cookie_secure`;
[`CONFIGURATION.md`](CONFIGURATION.md) Section 5.3). `Max-Age` tracks
`refresh_ttl_seconds`. `Path=/api/auth` and `SameSite=Strict` are fixed in the
router — the security posture, not knobs.

**Precedence and Set-Cookie emission** are two separate rules:

- **Body-token-wins precedence.** On refresh and logout, the body token is used
  when present; the cookie is a fallback for when the body carries none. If both
  are present, the body token is used, and the cookie-carried token (a different
  token) is **revoked as superseded** — the browser jar is overwritten with the
  body token's successor, so the cookie token is held by no client and would
  otherwise dangle valid server-side until its TTL. The revocation is stamped
  `revoked_reason = 'superseded'` (never graced). On refresh and on logout
  alike the cookie token's whole rotation chain is revoked (Section 4), so a
  successor that a rotation of the cookie minted — or is still minting — cannot
  outlive the request; tokens of that chain already revoked for another cause
  keep it. The one exception is a refresh whose cookie token belongs to the
  *body* token's own chain: that session goes on in the successor just issued,
  so only the cookie token itself is retired. A cookie that carried the *same*
  token as the body, or an unknown or expired one, revokes nothing more, and
  the request still succeeds.
- **Cookie emission follows cookie *presence*, not which token was used.**
  Refresh re-sets (rotates) the cookie, and logout clears it,
  **only when the request itself carried the cookie** (and, on logout, not when it
  is another user's than the body's `user_id`, Section 1). A body-only request
  therefore leaves the response headers byte-for-byte unchanged — no rotated or
  clearing `Set-Cookie` that a non-browser client never asked for. A request that
  carries *both* a body token and the cookie uses the body token **and** still
  rotates the cookie the browser sent (otherwise that browser would be left with
  a stale cookie). Login and a password change are the exceptions: they always set
  the cookie, because they start the session it belongs to.

### Caching: what may store these responses

Every response in this document's scope whose body is a credential, or is
specific to one user, declares `Cache-Control: no-store`. That is a contract a
client may rely on, not an implementation detail:

| Response | `Cache-Control` |
|---|---|
| `POST /auth/login` `200` | `no-store` |
| `POST /auth/session` `200` | `no-store` |
| `POST /auth/refresh` `200` | `no-store` |
| `POST /auth/logout` `204` | *(none)* |
| `PUT /users/me/password` `204` | `no-store` |
| `GET /users/me/sessions` `200` | `no-store` |
| `DELETE /users/me/sessions` `204` | `no-store` |
| `DELETE /users/me/sessions/{id}` `204` | *(none)* |
| every `401` / `404` / `422` in this scope | *(none)* |

No response in this scope sends `Pragma`, `Expires` or `Vary`. Each `no-store` is
declared by the route itself rather than by a path-matching middleware, so a
rename carries the declaration with it; the security-headers middleware stamps
no `Cache-Control` of its own.

The three token responses declare it because their bodies **are** credentials —
the access token from login, from restore and from refresh, which also returns
the rotated refresh token to a request that sent one in its body — and because
the same declaration covers the refresh cookie riding alongside, which the
cookie spec pointedly does not protect (RFC 6265 Section 3: the presence of a
`Set-Cookie` header field "does not preclude HTTP caches from storing and
reusing a response"). The guarantee is unconditional rather than contingent on
the credential the request carried: RFC 9111 Section 3.5 keeps a shared cache
from reusing a response only when the request carried `Authorization`, and the
Web UI reaches `/auth/session` and `/auth/refresh` with the refresh cookie
instead. `GET /users/me/sessions` is per-user data rather than a credential and
is treated the same way, for the same reason.

The responses that declare nothing have nothing a cache could hand to a second
client: a `204` carries no body, and the problem+json error bodies are identical
for every caller (Section 2) — no token, no per-user data, only the throttled
login `401`'s `Retry-After` header varying at all. Nor may a cache store them in
the first place. A `204` is heuristically cacheable (RFC 9110 Section 15.1), but
only "unless otherwise indicated by the method definition" — and both method
definitions here do so indicate: `DELETE /users/me/sessions/{id}` by Section
9.3.5, "responses to the DELETE method are not cacheable", and
`POST /auth/logout` by Section 9.3.3, which makes a POST response cacheable only
when it carries explicit freshness information **and** a `Content-Location` equal
to the target URI. Logout sends neither, so that covers the response carrying the
*clearing* `Set-Cookie` too — which in any case removes a credential rather than
granting one. `DELETE /users/me/sessions` declares `no-store` on its `204`
regardless, so both methods on that exact path state one policy; its per-id
sibling does not, and nothing turns on the difference. `PUT /users/me/password`
declares it for the refresh cookie its `204` sets.

### Download grants — the third credential kind

A browser cannot put an `Authorization` header on a plain navigation, so a
multi-GB download would have to be buffered into memory before it could be
saved — exactly the tab OOM the Web UI's download cap exists to prevent. The API
therefore mints a **download grant**: a short-lived JWT that the URL itself
carries, so the browser can stream the response straight to disk.

Three downloads mint one, each with its own endpoint:

```
POST …/servers/{sid}/backups/{bid}/download-grant   -> …/backups/{bid}/download?grant=…
POST …/servers/{sid}/export/download-grant          -> …/export?grant=…
POST …/servers/{sid}/files/download-grant?path=…    -> …/files/download?path=…&grant=…
```

```
-> 200 Cache-Control: no-store
   {"download_url": "<relative URL, grant included>", "expires_at": "<RFC 3339>"}
```

A grant is:

- **Scoped to one resource.** It is bound to exactly one of: a
  community/server/backup triple, a community/server export, or a
  community/server/`path` triple. It opens no other resource, no other server or
  community, and no other one of the three surfaces. The files grant binds the
  *decoded* `?path=` value by exact string equality — no normalisation, so a
  spelling other than the one the mint returned fails closed. That binding is
  containment, not a privilege boundary: `file:read` is server-scoped, so its
  holder could mint a grant for the other path directly.
- **Very short-lived.** `auth.token.download_grant_ttl_seconds`, 30 s by default
  ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.3) — long enough to hand the
  URL to the browser and nothing more.
- **TTL-only, not single-use.** Nothing is persisted, so nothing has to be pruned
  and nothing breaks with more than one API replica. Replay within the TTL is
  accepted: the grant is bound to one user, one resource and one purpose, and
  every redemption is re-authorized.
- **Identity, never authority.** The download re-runs its full permission gate
  (`backup:read` for a backup, `file:read` for an export or a file) on redemption
  with the grant's subject, so a permission revocation, a membership removal, or a
  deactivated account takes effect immediately even on a URL already minted
  (403 / 404 / 401 respectively). An export also asks, at the mint and again at
  the download, whether that subject holds `schedule:read` on the server: its
  `export_metadata.json` carries the server's schedules only then (issue #4988).
- **Not interchangeable with an access token, in either direction.** A grant
  presented as `Authorization: Bearer …` is 401 on every endpoint, and an ordinary
  access token presented as `?grant=` is rejected. Without that separation a grant
  leaking into a reverse-proxy access log would be a full session credential.

#### The download cookie — surviving an interrupted transfer

A grant's TTL *is* its exposure, and the window above is shorter than any
multi-GB transfer. A browser that loses a transfer and retries re-presents the
same URL, whose grant has by then expired; on the grant alone that retry would be
a 401 — which Chrome renders as "Sign in to the site, then try downloading
again" on a page the user is already signed into. Raising the TTL is not an
option: it would put a minutes-to-hours credential in every access log. Instead,
**a redeemed grant is exchanged for a cookie**:

```
GET …/backups/{bid}/download?grant=…
-> 200 Set-Cookie: mcd_dl=<jwt>; Max-Age=900; Path=…/backups/{bid}/download;
                   HttpOnly; Secure; SameSite=strict
```

The cookie carries the *same* resource-scoped authority as the grant, for
`auth.token.download_cookie_ttl_seconds` (default **900s**, the access-token TTL).
It is what the retry authenticates with, and it never appears in a URL — so the
query-string window is left exactly as it was, and the credential that outlives
the transfer is one no log, browser history or `Referer` ever saw.

- **Three transports, one gate.** The download route resolves its subject from
  `Authorization: Bearer`, then `?grant=`, then the cookie. A **Bearer header wins
  outright** and a bad one is a 401, never a fall-through: the other two are a
  browser's fallback transports, not a way around a refused session token. The
  grant → cookie fall-through is what makes a retry work, and widens nothing — the
  cookie is verified against the request's own resource, and whoever read a grant
  out of a log holds no cookie.
- **Non-interchangeable, in every direction.** A cookie presented as `?grant=` or
  as a Bearer token is rejected, and a grant presented as the cookie is rejected.
  The first is the point: the longer-lived credential must never be loggable.
- **Scoped to one resource, and to one URL path.** The `Path` is the download's
  own URL, so the browser attaches it only to that URL and the paths below it —
  not another backup. Below an export's URL lies its own mint endpoint,
  `POST …/export/download-grant`, which authenticates by Bearer alone and
  ignores the cookie. That is containment; the *authorization* is the
  signed resource claim, checked exactly as a grant's is. The `?path=` of a file
  download is not part of a cookie's `Path`, so two downloads on one server share
  the cookie slot and the second mint replaces the first — the displaced one's
  retry is the 401 it would have been anyway, never another resource's bytes.
- **Minted only by a grant redemption, and only on a 2xx.** A Bearer client gets
  no `Set-Cookie` it never asked for (the same emission-follows-presence posture
  as the refresh cookie above), a 403 / 404 /
  409 hands out no credential for bytes it did not serve, and a request that
  authenticated *with* the cookie does **not** renew it — no sliding window, so a
  cookie's life is bounded by the redemption that minted it.
- **Identity, never authority**, exactly like a grant: every request re-runs the
  full permission gate, so a revocation, a membership removal or a deactivated
  account invalidates the cookie immediately.
- **Never cached.** All three downloads declare `Cache-Control: no-store` on
  every `200` / `206`, whichever credential fetched them: the body
  is per-user, and a cookie-authenticated request carries no `Authorization`, so
  RFC 9111 Section 3.5's default protection from shared caches does not cover it.
  That same declaration covers the response carrying the `Set-Cookie`, which the
  cookie spec pointedly does not protect: RFC 6265 Section 3 states that the
  presence of a `Cookie` or `Set-Cookie` header field "does not preclude HTTP
  caches from storing and reusing a response".
- **Not cleared by logout.** Nothing enumerates the per-resource paths a jar might
  hold, so logout clears only the refresh cookie (`Path=/api/auth`). The residual
  is one resource, re-authorized on every read, for the cookie's TTL — the same
  posture the stateless access token has, which is why the TTL defaults to
  `access_ttl_seconds` rather than to something a long transfer would prefer.
  Raising the TTL widens exactly this window (on a shared browser, a leftover
  cookie plus the URL from history re-reads that one resource as the user who
  downloaded it).
- **No interaction with the SPA session.** The Web UI keeps its access token in
  memory and its refresh token in an `HttpOnly` cookie on `/api/auth`
  ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 7.1). The download cookie's path
  scope disjoins it from both: it is never sent to an auth endpoint, the only
  JSON API call it reaches is an export's own mint, which ignores it (above),
  JS cannot read it, and a token refresh neither needs nor is able to touch it.

Each mint endpoint is gated by the same permission its download is, and runs the
same pre-flight, so it returns the download's own errors: an unknown or
cross-server backup is 404 with no existence signal; a `?path=` that does not
exist is 404 and a traversal-unsafe one 422 `invalid_path`; an export or file
download of a running server is 409 `server_unsettled`. The backup and export
mints also make the store call their downloads make first: the backup mint
reads the archive's size, a stat or `HEAD`, and the export mint lists the
working set. So a backup whose archive is missing is 404, and a store
outage is 503 `storage_unavailable` at either mint. The export mint also
builds the export's `export_metadata.json`, so one the import would refuse is
409 `export_metadata_too_large` (issue #5025) and one of more schedules
than the import re-creates is 409 `export_too_many_schedules` (issue #4988),
and its listing counts the
files the export would write, so an archive past the import's caps is 409
`export_too_many_files` or `export_too_large` (issue #4988). Before that, the
export mint finishes the steps an interrupted backup restore or plugin change
left, as a server start does, and answers its 503 `seed_failed` or
`bedrock_port_range_exhausted` when it cannot, or 409 `server_busy` while
another operation holds the server (issue #5846). Issuance is
not audited on success: bytes leave the system at redemption, which records the
download's own operation with the grant's subject as actor. A mint that *fails*
its pre-flight does record the DENIED row the download would have recorded —
once a client mints first, the download is never reached, so the denial would
otherwise never appear in the audit log.

The `download_url` is same-origin relative by design
([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 7.7).

## 4. Refresh rotation and the reuse grace window

Each successful refresh **rotates**: the presented token is revoked and a fresh
access + refresh pair is issued in one transaction. Re-presenting an
already-rotated token is ambiguous — a legitimate concurrent refresh (two SPA
tabs, or a client retrying a refresh whose response was lost after the server
committed the rotation), or a replay of a leaked secret. A short **reuse grace
window** disambiguates (`auth.token.refresh_reuse_grace_seconds`, default
**60s**):

| Presented token | Within grace window | Outside window / any time |
|---|---|---|
| rotated predecessor (revoked by rotation) | `200` + fresh pair, **family intact** | `401`, **whole family revoked** + `auth:refresh_reuse` DENIED audit event |
| rotated token of a session kept by "revoke all others" (`rotated_ungraced`, Section 7) | `401`, **whole family revoked** + `auth:refresh_reuse` DENIED audit event | same |
| token revoked for any other cause | `401` (no family action, not audited) | same |
| unknown / expired token | `401` (no family action, not audited) | same |

Only a rotated predecessor is ever graced or taken for theft. A token revoked for any other cause — a password change
(`password_change`), a deactivation (`deactivated`), a logout (`logout`), a
session revoke (`user_revoked`, Section 7), the theft response (`family`) or a
cookie that lost to a body token (`superseded`, Section 3) — is a plain `401`
(`InvalidRefreshTokenError`), however recent the revocation. Its session was ended
on purpose, and a second device left open goes on presenting it, so taking that
for theft would end the sessions begun since (issue #5705). It is not graced
either, so an attacker cannot escape a revocation by re-presenting a just-revoked
successor. Each such revocation re-stamps the rotated predecessors of the
sessions it ends to its own cause, so none of those is graced or taken for theft
afterwards. The session that "revoke all others" keeps is still alive, so its
rotated predecessors only lose the grace (`rotated_ungraced`): a reuse of one is
theft at any time. Otherwise a thief who refreshed first could keep
that session and have the victim's next refresh answered as an ordinary sign-out.
The one the caller named in `refresh_token` keeps what is left of its grace
(Section 7). The
grace-window predecessor is **not** re-revoked, so repeated reuse cannot roll the window forward and keep a leaked token alive.

**Logout revokes the rotation chain.** Every refresh token belongs to the
*rotation chain* its login started; a rotation's successor joins the presented
token's chain. Logout revokes the presented token's whole chain as
`logout`-revoked, re-stamping its rotated predecessors too, so neither a
successor nor a grace-window predecessor of the logged-out session can refresh
afterwards. This closes the in-flight refresh: a browser whose refresh was rotated
but whose response is still in flight logs out with the *old* cookie, and the
late response's `Set-Cookie` then installs the successor — over the cookie of
whoever signs in next in that browser. The successor is already revoked, so the
worst case is that the next user is signed out, never that they act as the
logged-out user. Logout itself touches no other chain, so the user's other
sessions stay signed in, and re-presenting a token of the logged-out chain, to
`/auth/refresh` or `/auth/session`, is a plain `401` that revokes nothing.
A token past its `expires_at` names no session on any endpoint: as the table's
last row treats it on refresh, logout treats it as unknown and revokes nothing,
and so does a both-transports request whose superseded cookie has expired
(Section 3). Its session, if it went on in a successor, stays signed in.
A rotation serializes with logout, with a single-session revoke (Section 7) and
with every bulk revocation of the user's sessions (password change,
deactivation, account deletion, the theft response, "revoke all other
sessions"): a refresh that waited for one reads its token as revoked and is
refused as in the table above, and a revocation that waited for a refresh
revokes the successor it minted.

A login serializes with them too. It verifies the password first, then stores
the new session only if the user — re-read once no revocation of that user's
sessions is in flight — still has the verified password hash and is still
active. A login racing a password change, deactivation or deletion is therefore
either refused with the uniform `401`, or its new session is revoked along with
the others; it never leaves a session behind that the revocation did not see.

**A password change keeps the client that made it signed in** (issue #5705).
`PUT /users/me/password` revokes every session of the user, then starts a new one
and answers `204` with its refresh cookie, set as login sets it (Section 3). The
other devices are signed out: each one's next refresh is a plain `401`, which does
not end the new session. The new session has an `id` of its own (Section 7),
because the access token does not say which old session made the change, and the
refresh cookie, confined to `/api/auth`, is not sent.

**`/auth/session` does not rotate; the rotation/reuse-detection mechanism lives
entirely on `/auth/refresh`, and restore therefore lacks one *incidental* theft
signal.** Restore validates the cookie and mints an access
token without revoking or re-issuing the refresh token, so it can never create a
torn rotation in the first place — which is exactly why the Web UI bootstrap uses
it instead of `/auth/refresh`. Rotation and reuse-detection are entirely on
`/auth/refresh`, the periodic in-session path: against an *active* victim a
stolen refresh token is revoked when the legitimate holder's next *refresh*
rotates it, and re-presenting it to `/auth/refresh` after the grace window trips
the family revoke above. The gap is
the *idle* victim: a thief who replays the cookie **exclusively** against
`/auth/session` never collides with a rotation, so it raises no reuse signal and
can quietly mint access tokens until the refresh TTL expires.

That *detection* gap is closed by making the signal **explicit** rather than
incidental: every successful restore emits an `auth:session_restore` SUCCESS
audit row attributed to the session's user (see Section 6). The eviction model is
untouched — restore never revokes — but the gap is not *invisible*: a thief
minting access tokens against an idle victim leaves a per-user restore trail an
operator can review, and an anomalous burst (or restores while the legitimate
user believes they are logged out) is observable. This is proportionate to the
minor severity (the cookie is httpOnly, so the threat boundary is host/network
compromise). Two stronger measures are deliberately **not** taken: the
`refresh_token` row carries no `last_used_at` column — a single-signal gain the
audit row delivers without a schema column — and there is no restore-lifetime
cap. Restore deliberately does **not** trip reuse-detection: it has no rotation to
disambiguate, so a revoked/rotated cookie is simply an invalid token there (plain
`401`, no family action). Its read-only, no-rotation shape means a stolen cookie
replayed against `/auth/session` yields nothing the access-token TTL does not
already bound; it does not warrant rate-limiting beyond what `/auth/refresh`
carries.

### Guidance for the Web UI session layer

The httpOnly cookie is attached to refresh requests automatically, so concurrent
refreshes are easy to trigger. Within the grace window they are safe:

- **Concurrent tab refreshes** and **lost-response retries** within the window
  each get a fresh, valid pair and leave the family intact — they will not log the
  user out everywhere.
- **Beyond the window, serialize.** Two refreshes spaced further apart than
  `refresh_reuse_grace_seconds` that both present the same predecessor are treated
  as theft and revoke the whole family. Use a single-flight refresh mutex (one
  in-flight refresh per session; queued callers await its result) so a tab never
  replays a long-stale predecessor. This is the single-flight refresh the session
  lifecycle mandates ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 7.1).

## 5. CSRF posture

Baseline: `SameSite=Strict` + `Path=/api/auth` on the refresh cookie.
`SameSite=Strict` keeps the browser from attaching the cookie to
cross-site requests; `Path=/api/auth` confines it to the auth endpoints. The
residual surface is a forced same-site request: a refresh rotates the victim's own
session, and a logout ends it. A stricter posture — require a custom
`X-Requested-With` header that cross-origin callers cannot set without a CORS
preflight — is not provided.

The **download cookie** (Section 3) is the second ambient credential
and adds no CSRF surface worth mitigating. It carries the same `SameSite=Strict`,
so the browser never attaches it cross-site, and its `Path` is one download's own
URL, so the only other route it reaches is an export's `POST
…/export/download-grant`, which ignores it. The only request it authorizes is a
`GET` that changes nothing: a forced request would make the victim's own browser
re-download a file the victim was already authorized to read, and — unlike the
refresh cookie — it can rotate nothing and revoke nothing.

## 6. Audit events

The endpoints record audit events (FR-AUD-1) for forensics, independent of the
status code returned to the client:

| Endpoint / path | Operation | Outcome | Actor |
|---|---|---|---|
| login success | `auth:login` | `SUCCESS` | the authenticated user |
| login failure, its password judged | `auth:login` | `DENIED` | none (enumeration defence; the username / IP record lives in the `login_attempt` table) |
| refresh success | `auth:refresh` | `SUCCESS` | — |
| reuse of a rotated token past the grace window (family revoked, Section 4) | `auth:refresh_reuse` | `DENIED` | the affected user (target: user) |
| session restore success | `auth:session_restore` | `SUCCESS` | the session's user (target: user) |
| logout that ends a session | `auth:logout` | `SUCCESS` | — |
| revoke one session (hit) | `auth:session_revoke` | `SUCCESS` | the caller (target: user) |
| revoke all other sessions | `auth:session_revoke` | `SUCCESS` | the caller (target: user) |

A login that a lockout or the per-IP throttle refuses records **no** row: its
password was not judged, and a client could add rows as fast as it asks
([`SECURITY.md`](SECURITY.md) Sections 2 and 3). Its `login_attempt` row says why.
A logout that ends no session, because its token is unknown, expired, of a session
that has already ended or another user's (Section 1), records none for the same
reason.

A login answered `503 password_verification_unavailable` (Section 2) records
**no** row, and leaves no `login_attempt` row either: the password was never judged, so
it is neither a success nor a failure. Its trace is the ERROR line the API logs
for the failure.

A `DELETE /users/me/sessions/{id}` that misses (unknown / malformed id, or one
owned by another user — all `404`) records **no** row: it changed nothing and is
not a security signal. Listing (`GET /users/me/sessions`) is a read and is not
audited.

A refresh token that is unknown, expired, or revoked for any cause but rotation is
**not** audited — it is not a token-theft signal, so auditing it would be noise:
a device left open after a password change or a session revoke presents one. `/auth/session` follows the
same rule on failure: a missing, unknown, or revoked cookie stays a silent `401`
with no row (no enumeration signal). A *successful* restore, however, **is**
audited (`auth:session_restore`): restore never rotates, so it lacks the
incidental reuse signal `/auth/refresh` carries, and this explicit per-user
SUCCESS row stands in for it — it lets operators see session-restore activity
against an idle victim's cookie even though restore never revokes the family
(Section 4).

## 7. Session management endpoints

A **session** is one sign-in: the rotation chain of refresh tokens (Section 4)
that rotation makes from a login, each a persisted `refresh_token` row. These
endpoints let the authenticated caller see and revoke their own sessions. They
are on `/api/users/me/sessions`, so — unlike `/auth/*` — they authenticate by the
**access token** (`Authorization: Bearer <access token>`), the same as the rest of
`/users/me`. Code:
`api/src/mc_server_dashboard_api/identity/api/users.py`.

| Endpoint | Success | Body | Failure |
|---|---|---|---|
| `GET /api/users/me/sessions` | `200` | JSON array of the caller's active sessions | — (empty array if none) |
| `DELETE /api/users/me/sessions/{id}` | `204` | empty | `404` `session_not_found` (unknown / malformed id, a session that has ended or expired, **or** one owned by another user) |
| `DELETE /api/users/me/sessions` | `204` | empty | — |

Which of these three responses declares `Cache-Control: no-store` is stated with
the rest of this document's caching contract in Section 3.

**List** returns the caller's **active** sessions, those holding a non-revoked,
non-expired token, newest-first, one item per session. Each item is safe
metadata only — an opaque `id` that addresses a revoke, plus `created_at` and
`expires_at`. The `id` names the session and stays the same for its whole life,
across every refresh. `created_at` and `expires_at` are those of the session's
newest active refresh token, so every refresh of the session (Section 4) moves
them:
`created_at` to the time of that refresh, and `expires_at` to that time plus the
refresh-token lifetime. Both timestamps — like every UTC datetime field on the
HTTP surface — serialize as canonical RFC 3339 with the `Z` suffix and are
pinned `format: date-time` in the OpenAPI schema:

```json
[
  { "id": "<uuid>", "created_at": "2026-06-08T09:22:22Z", "expires_at": "2026-06-22T09:22:22Z" }
]
```

The raw refresh-token secret and its stored hash are **never** exposed. There is
no client-hint field because no such metadata is stored on the row.

**Revoke one** (`DELETE /users/me/sessions/{id}`) revokes a single session the
caller owns, stamping `revoked_reason = 'user_revoked'`. It takes the `id`
**List** returned, and serializes with a refresh of the session: a successor a
refresh minted after the listing, or is minting now, is ended with it. It
answers `204` for exactly the sessions **List** returns. The
operation is scoped to the caller's user id, so an id that is unknown,
malformed, **or** owned by another user all return the same
`404 session_not_found` — never `403` — so the endpoint leaks neither the
session's existence nor its owner; a session that has already ended, or whose
tokens have all expired, is a `404` too. A revoked session cannot refresh: its
next refresh is a plain `401`, which ends no other session (Section 4).

**Revoke all others** (`DELETE /users/me/sessions`) is everywhere-else logout. It
keeps the caller's **current** session alive and revokes the rest, also stamping
`revoked_reason = 'user_revoked'`. The kept session outlives the other devices'
next refreshes, which are plain `401`s (Section 4); it keeps its refresh token, so
the response sets no cookie. The kept session's own rotated tokens become
`rotated_ungraced` in both ways below: one that is presented again, even within
the grace window, is taken for theft and ends every session (Section 4). The
exception is the token the caller names in `refresh_token`, which is left as it
was: if it was already rotated, it keeps what is left of its grace, and the
successor it was rotated to is revoked with the rest. The
caller names the session to keep in an
optional JSON body, in one of two ways:

- `{ "refresh_token": "<secret>" }` — the session's refresh token. Only the row
  whose hash matches is spared, and a concurrent refresh of the session
  serializes with the revocation (Section 4). If the refresh rotates first, its
  new token is a different row and is revoked too. If the revocation runs first,
  the spared token is still active, so the refresh that waited rotates it and its
  new token stays valid.
- `{ "keep_session_id": "<id>" }` — a session `id` from **List**. The whole
  session is kept, a token a refresh minted after the listing included. An `id`
  that is unknown, malformed, or owned by another user keeps nothing.

With neither, the current session cannot be identified, so **all** the caller's
active sessions are revoked. This is the safe choice — it never revokes another
user's sessions. A browser request carries no refresh token here: these endpoints
authenticate by access token, and the refresh cookie is confined to `/api/auth`
(Section 3).

## 8. Related documents

- [`SECURITY.md`](SECURITY.md) — login's brute-force / lockout behaviour and the
  username-enumeration posture behind the uniform `401`.
- [`CONFIGURATION.md`](CONFIGURATION.md) Section 5.3 — token TTLs, the reuse grace
  window, and the cookie name / `Secure` knobs.
- [`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 7.1 (auth/session lifecycle) and
  Section 7.4 (the problem+json error layer) — how the Web UI consumes this
  contract.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — the `TokenService` Port behind token
  issuance / verification.
