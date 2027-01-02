# Web UI — Feature Inventory, Screen Map, and Spec

> Status: **Design** · Audience: contributors to `webui/`, `api/`
>
> This document inventories the v2 API surface, derives the full UI feature
> list from it, and specifies the screen structure and per-screen specs for the
> Web UI. A static mockup (no real API calls) accompanies it under
> `docs/ui/mockup/` and is kept as a design reference.
>
> The Web UI is built **in this monorepo** under `webui/`, alongside `api/`,
> `worker/`, and `proto/` (REQUIREMENTS.md Section 1.2). Section 9 records the
> decisions this specification rests on.

## Table of Contents

1. [Decisions](#1-decisions)
2. [API surface inventory](#2-api-surface-inventory)
3. [Personas and capability scoping](#3-personas-and-capability-scoping)
4. [UI feature list](#4-ui-feature-list)
5. [Screen map](#5-screen-map)
6. [Screen specs](#6-screen-specs)
7. [Cross-cutting concerns](#7-cross-cutting-concerns)
8. [Out of scope](#8-out-of-scope)
9. [Design decisions](#9-design-decisions)

---

## 1. Decisions

| Topic | Decision |
|---|---|
| Visual tone | Dark operations-console style (Grafana/Portainer family). |
| UI language | English and Japanese, with all strings behind an i18n dictionary and a language switch in the shell (Section 7.5). |
| Mockup form | Multiple static HTML pages + shared CSS/JS, mock data embedded in JS. No real API calls. |
| Placement | `webui/` in this monorepo, alongside `api/` / `worker/` / `proto/`. The mockup stays under `docs/ui/mockup/` as a design reference. |
| Stack | React + TypeScript + Vite (Section 7.6). |
| Session storage | Refresh token in an httpOnly cookie (Section 7.1), carried by the API's cookie transport (AUTH_API.md Section 3). |

## 2. API surface inventory

Complete endpoint list (generated from the FastAPI OpenAPI schema).
`[A]` = platform-admin axis. Three kinds of route need no community
permission: the unauthenticated ones (`POST /users`, the four `/auth/*` routes,
`/healthz`, `/readyz`, and `GET` / `HEAD /public/resource-packs/{id}/{filename}`);
the ones any signed-in user may call (`/meta`, `/users/me` and the paths below
it, `GET /communities`, `/ports/check/{port}`, `/ports/available`,
`GET /versions`, `GET /versions/{type}`, `GET /resource-packs`, and `GET` /
`HEAD /resource-packs/{id}/download`); and the resource-pack upload and delete,
which have gates of their own (2.5). Every other route without `[A]` is
community-permission-gated, except `/communities/{cid}/me/permissions`, which
needs only membership.

> **`/api` prefix.** The entire HTTP API — every path in the tables
> below, the WebSocket endpoints in 2.6, and the OpenAPI schema/docs — is
> namespaced under `/api` so it can never collide with an SPA client-side route
> (see 7.7). Paths are written here without the prefix for brevity; the real path
> is `/api` + the listed path (e.g. `/api/auth/login`,
> `/api/communities/{id}`). The typed client carries the prefix automatically:
> the generated schema paths already include `/api`.

### 2.1 Identity & auth

| Method | Path | Notes |
|---|---|---|
| POST | `/users` | Register (username, email, password). Public. |
| POST | `/auth/login` | username + password → `{access_token, token_type}` (bearer); refresh token via cookie only. |
| POST | `/auth/session` | refresh cookie → `{access_token}` only; non-rotating bootstrap (7.1). |
| POST | `/auth/refresh` | refresh token → new access token (rotates). The cookie's successor comes back in the cookie only; a token sent in the body gets its successor in the body (AUTH_API.md Section 3). |
| POST | `/auth/logout` | `{user_id}` → invalidates the refresh token, unless it is another user's (7.1). |
| GET / PATCH / DELETE | `/users/me` | Profile read / update (username, email) / account deletion. |
| PUT | `/users/me/password` | Change password (current + new). Ends every session of the user and sets the refresh cookie of a new one, so this browser stays signed in and the other devices are signed out at their next refresh (#5705). |
| GET / DELETE | `/users/me/sessions[/{id}]` | List the caller's sessions / revoke one, or every one but the current ([AUTH_API.md](../app/AUTH_API.md) Section 7). The account page does not offer them (Section 8). |
| GET | `/admin/users` `[A]` | Paginated user list (`limit`/`offset`, returns `total`, `active`, `created_at`). |
| POST | `/admin/users` `[A]` | Create a user (username, email, password); exempt from the open-registration switch and per-IP cap. |
| POST | `/admin/users/{id}/deactivate` · `/reactivate` `[A]` | Suspend / restore login. |
| PUT | `/admin/users/{id}/platform-admin` `[A]` | Grant/revoke the admin flag. |
| DELETE | `/admin/users/{id}` `[A]` | Delete a user. |

### 2.2 Communities, members, roles, grants

| Method | Path | Notes |
|---|---|---|
| GET | `/communities` | Communities the caller belongs to (membership-scoped; the admin axis does not pierce isolation). |
| GET | `/admin/communities` `[A]` | All communities with `member_count`/`server_count` (`limit`/`offset`, returns `total`); the platform-axis listing. |
| GET | `/admin/communities/{cid}/servers` `[A]` | A community's servers for a platform admin, member or not (#3275): per server only `id`, `name`, `desired_state`, `observed_state`, `worker_assigned`, `final_snapshot_refusal` and `working_set_torn_worker_id`, what a stop, a delete and a clear of a torn hold need. Not audited. The member list and read stay membership-scoped (SECURITY.md Section 7). |
| POST | `/admin/communities/{cid}/servers/{sid}/stop` `[A]` | The graceful stop of the member route (`StopServer`, same answers, no `force`), answering the same seven fields. Recorded as `server:admin_stop`, `success`, `denied` or `error`, with the admin as actor. |
| DELETE | `/admin/communities/{cid}/servers/{sid}` `[A]` | The member route's `DeleteServer` (same at-rest gate, same retention, same answers), `204`. Recorded as `server:admin_delete`, with the admin as actor. |
| POST | `/admin/communities/{cid}/servers/{sid}/clear-torn-working-set` `[A]` | Clear the hold of a server whose world a Worker found damaged (`working_set_torn_worker_id`, #3204), once the world is recovered ([STORAGE.md](../app/STORAGE.md) Section 4.7). Idempotent, `204`; `404` for a server not in the community. Recorded as `server:admin_clear_torn_working_set`, with the admin as actor. |
| POST | `/communities` `[A]` | Provision a community + initial owner. |
| GET / PATCH / DELETE | `/communities/{cid}` | Read / rename / delete. A community's name, on provision and rename, follows the server-name rule: one that is over 100 characters, counted as code points once trimmed (#4521), is blank, shows as empty (no character outside Unicode `Cf`, `Zs`, `Zl` and `Zp`, such as a lone U+200B; a format character beside a visible one, as in a ZWJ emoji, stays, #4002), or carries a control character, a line or paragraph separator (U+2028, U+2029) or a lone surrogate is a `422` (`invalid_name`), and a community stored with such a name before the rule keeps it (#3988). Delete also allows a platform admin to remove any community (orphan cleanup); read/rename stay membership-scoped. Delete answers 409 `community_has_servers` while the community holds any server: its servers are deleted first, by a platform admin who is not a member through the `/admin/communities/{cid}/servers` routes above. |
| GET / POST | `/communities/{cid}/members` | List (with `username`, `roles`: each `id` and `name`) / add an existing user by exactly one of `user_id` or exact `username`. |
| GET | `/communities/{cid}/me/permissions` | Caller's own effective set: community-wide codes + per-resource grants. Membership-gated only (Layer-1). |
| DELETE | `/communities/{cid}/members/{uid}` | Remove member (revokes roles & grants). |
| PUT | `/communities/{cid}/members/{uid}/roles` | Replace the member's roles with `role_ids`, all or nothing (`role:manage`), `204`. `expected_role_ids` are the roles the caller last read: when the member holds other roles by now, `409 roles_changed` and nothing changes (#4097), so a concurrent change of the same member is never undone unseen. A member who already holds `role_ids` answers `204` whatever was expected, so a request can be sent again. Refused like each role on its own: `404` for a role or member the community does not have, `403 permission_ceiling` when a role it assigns carries a permission the caller lacks (a role the member keeps or loses is not checked), `409 last_owner` when it takes the preset Owner role from its only holder. Audited as one `role:assign` or `role:unassign` row per role changed. |
| GET / POST | `/communities/{cid}/roles` | List / create custom role (name + permission codes). |
| GET / PATCH / DELETE | `/communities/{cid}/roles/{rid}` | Read / update / delete. Preset `Owner` role is `is_preset`. A role's name, on create and update, follows the community-name rule (`422 invalid_name`, #3988); a role stored with such a name before the rule keeps it, and the Roles tab sends the name on an edit only when it changed, so its permissions can still be edited. An update replaces the whole permission set with `permissions`, which needs `expected_permissions`, the set the caller last read (one without the other is a `422`): when the role holds another set by now, `409 permissions_changed` and nothing changes (#5667), so a permission removed in between is never given back unseen. A role that already holds `permissions` answers `200` whatever was expected. |
| GET / POST | `/communities/{cid}/grants` | List (`?user_id=` filter) / create per-resource grant. `resource_type` = `server` only; permission families `server:*`, `file:*`, `backup:*`, `plugin:*`, `schedule:*`. |
| DELETE | `/communities/{cid}/grants/{gid}` | Revoke. |

Permission catalog (community axis, 35 codes — the role/grant editor's source
of truth): `server:{create,read,update,delete,start,stop,restart,command}`,
`file:{read,edit,history,rollback}`, `backup:{create,read,restore,delete,schedule}`,
`member:{read,add,remove}`, `role:{read,manage}`, `grant:{read,manage}`,
`group:{read,manage}`, `community:{read,update,delete}`, `audit:read`,
`session:read` (relay game-session moderation surface — player IPs are PII,
RELAY.md Section 8; seeded on the Owner role),
`plugin:{read,manage}` (plugin/mod content management; seeded on the Owner
role), `schedule:{read,manage}` (general scheduler CRUD; seeded on the Owner
role).
Platform axis (flag-driven, not assignable to roles): `worker:manage`,
`community:provision`, `platform:monitor`.

### 2.3 Servers (lifecycle, console, files, backups, groups)

| Method | Path | Notes |
|---|---|---|
| GET / POST | `/communities/{cid}/servers` | List / create (`name`, `mc_edition`, `mc_version`, `server_type`, `config`, `accept_eula`, optional `game_port`). A `config` that breaks the blob's bounds is a `422` naming the rule it broke — `config_invalid_shape` / `config_null_value` / `config_too_large` (the rules and their limits are in DATABASE.md Section 7); a NUL or a lone surrogate in it is refused first as `422 validation_error`, as in any request string (#4520). One that carries a `server.properties` key the platform manages (`server-port`, `enable-rcon`, `rcon.port`, `rcon.password` or a resource-pack key) is a `422` (`platform_managed_key`) whose `key` member names it (#5856). A `"config": null` is refused the same way, as `config_invalid_shape`: leave `config` out instead (DATABASE.md Section 7, #3063). The `name` is stored trimmed; one that is blank, shows as empty (no character outside Unicode `Cf`, `Zs`, `Zl` and `Zp`, such as a lone U+200B; a format character beside a visible one, as in a ZWJ emoji, stays, #4002), or carries a control character (C0, DEL or C1), a line or paragraph separator (U+2028, U+2029, #3988) or a lone surrogate is a `422` (`invalid_server_name`), with no server created (#3957). So is a name over 100 characters, counted as code points once trimmed (#3915); the `server.name` column has no limit of its own. It is refused before the edition, the server type, the version and the per-key config rules are checked (#3988). A NUL or a lone surrogate never reaches that check: the request rule refuses either one in any request string as `422 validation_error` (#4520, AUTH_API.md Section 2). |
| POST | `/communities/{cid}/servers/import` | ZIP import (multipart) of an export, or of a server folder or world from elsewhere (#4988). The server is read from R, the ZIP's single top-level folder when its root holds no file and exactly one folder other than `__MACOSX`, else its root; each member is written, and judged by every check below, at its path relative to R, and a member outside R is left out. An archive with no `export_metadata.json` at R takes the optional `server_type` and `mc_version` form fields, checked as create's are: with `server.properties` at R it is written as a server folder, else with `level.dat` at R under `world/`, else it is a `422` (`unrecognized_archive_layout`); a root `__MACOSX/` is left out; and each jar directly in the type's content directory gets a plugin row as a backup restore gives one, a jar over 512 MiB being a `413` (`file_too_large`). A field such an archive is sent without is detected from it, the type from the names of a server folder's files and the version from `Data.Version.Name` in its world's `level.dat`, and passes create's checks as a sent one does; one the archive does not tell is a `422` (`missing_server_type` or `missing_mc_version`) ([`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 11, "What is detected"); an archive with a descriptor sent with either field is a `422` (`descriptor_present`). Each is refused before the server row is created ([`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 11, "An archive from elsewhere"). The `name` form field is refused as create's `name` is (`422 invalid_server_name`, or `422 validation_error` for a lone surrogate), before an archive-upload slot is taken or the archive is read (#3957, #3988). Each plugin entry of the archive's metadata is checked before the server row is created (#3988): its file name is taken as a catalog install takes one (below), and one the plugin upload's rule (below) still refuses (over 246 bytes in UTF-8, #4232), a path that is not a safe relative one, and an entry that is not an object or lacks either are a `422` (`invalid_export_metadata`). So are a path that is not `<content dir>/<name>` for the archive's server type (`mods/` or `plugins/`; a vanilla archive carries no plugin entry), a path whose `<name>`, less the `.disabled` a disabled plugin's carries in any case (#4566), is over 246 bytes (#4232), a path whose `<name>` does not end in `.jar` or `.jar.disabled`, in any case (#4504), a path another entry names, a `loader_type`, `source` or `side` that is not one of its values, and a NUL or a lone surrogate at any depth of a field stored as it is given (#4002), and a `size_bytes` that is neither `null` nor a 64-bit integer, a `sha256` over 64 characters, a `checksum_sha512` over 2,692 bytes in UTF-8, and a NaN or an infinity at any depth of a JSON field (#4262), and a field nested more than 8 levels deep, a scalar counted as one level and each list or object around it as one more (#4332), and a `provides` or `mc_versions` that is not a list of strings, or a `dependencies` or `catalog_dependencies` that is not a list of objects (#4504), and a `source_project_id`, or a `project_id` in a `catalog_dependencies` or `dependencies` entry, over 64 characters, the most a catalog route takes (#5108). Its display name, which the importing user did not type, is made to fit the display-name rule rather than refused, as a catalog title is; a `null` one is taken as missing (#4002). A member named `server.properties/…` would publish that name as a directory, which the platform's own writes cannot survive — it is a `422` (`platform_managed_path`), refused before the server row is created, so nothing is left behind. Only the root name is guarded: a nested `backups/server.properties/…` member is ordinary user data. A traversal (zip-slip) member is a `422` (`invalid_path`) the same way. A member at a root name starting `.mcsd_generation` — the Worker's generation marker — or under one is a `422` (`reserved_name`), refused the same way rather than dropped. A member the member-name rule refuses ([`STORAGE.md`](../app/STORAGE.md) Section 6.2) — more than 128 directory levels deep, a component over 255 bytes in UTF-8 or a path over 847 bytes — is a `422` (`path_too_deep`, `name_too_long` or `path_too_long`), refused before the server row is created (#3973). The characters the files-API writes refuse are not refused here: an export carries the names its working set held, except that it leaves out a file or directory whose own name carries a C0 control character or DEL, and a name that is not UTF-8 (a directory with everything below it, either way), and logs a `WARNING` naming each (#4814, #4991, #4586). A member whose name carries a C0 control character or DEL, which the write that publishes the member refuses ([`STORAGE.md`](../app/STORAGE.md) Section 6), is a `422` (`invalid_archive`), refused before the server row is created (#4008), and so is a member that names the working-set root, `.` say (#4002), or one below a path another member is the file at, `a/b` beside `a` (#4255). A body the zip reader fails on — not a zip at all, cut short, damage the reader detects in a member, or an encrypted member, the metadata included — is a `422` (`invalid_archive`), refused before the server row is created. An archive whose members decompress to more than 8 GiB in all, that holds more than 10,000 members (directories and `export_metadata.json` included), whose zip directory is larger than 10,000 members' (2 KiB each), or whose root `server.properties` is over 4 MiB is a `413` (`file_too_large`), refused before the server row is created; so is one whose root `server.properties` the platform keys would take over 4 MiB, as the import and the server's first start write them (#5115), and a file part over the route's limit below (#4988). The metadata's `config` and `backup_retention` become the new server's (#4988): a `config` that is not an object, is over 64 KiB as DATABASE.md Section 7 measures it (#5082), nests more than 8 levels, or holds a `null`, a NaN or an infinity, a NUL or a lone surrogate, and a `backup_retention` that is no retention policy, are a `422` (`invalid_export_metadata`), refused before the server row is created. The keys only a start writes are dropped, as on create, and so is a value create would refuse with a `422` (`backup_interval_hours`, and a `snapshot_interval_seconds`, `memory_limit_mb` or `cpu_millis` of a bad shape or out of range, such as a memory limit over `memory_limit.max_mb`), with a `WARNING` naming the key, so the deployment's default applies; a `backup_retention` with a count over 10,000 is dropped the same way. The metadata's `schedules` become the new server's, each created disabled (#4988): more than 1,000, one a schedule create would refuse (its cadence, cron expression, timezone, action, payload or name), and two of one name are a `422` (`invalid_export_metadata`), refused before the server row is created, and the schedules are added in the transaction that adds the row. The import counts toward the archive-upload limit it shares with `…/backups/upload`, `…/files/upload?extract=true`, `…/servers/modpack` and `…/servers/modpack/catalog`: at most four archive uploads at a time across the five routes. One past that is a `503` (`upload_busy`), refused before its body is read and before the server row is created; sending it again shortly is the remedy (#3912). |
| POST | `/communities/{cid}/servers/modpack` | Create a server from an uploaded Modrinth modpack, a `.mrpack` (multipart: `file`, `name`, `accept_eula`, `memory_limit_mb`), gated by `server:create` (#4987). The server's type and version are the pack's: `fabric-loader` makes a `fabric` server and `forge` a `forge` one; any other loader, none or two is a `422` (`unsupported_modpack_loader`) whose `loaders` member lists the pack's. The server runs the loader build the platform resolves, and the answer's `modpack.loader_version` shows the pack's. A jar directly in `mods/` becomes a plugin row, `modrinth` when Modrinth knows its SHA-512 and `unknown` when not; one the pack's `env` or its Modrinth project marks unsupported on a server is a row with side `client`, not deployed, and any other such file is not downloaded. `overrides/` and then `server-overrides/` are copied over the files. The pack's `server.properties` has its `server-port`, `enable-rcon` and `rcon.port` replaced with the server's and its resource-pack keys cleared; an `rcon.password` it sets stays in the file until the server's first start writes a fresh one. Its `eula.txt` is not written. The `201` answer is `{server, modpack}`: the server as create answers it, and the pack's `name`, `version_id`, `loader`, `loader_version` and the counts `mods`, `client_only`, `files` and `skipped`. Every refusal comes before the server is created, so it leaves none: `422 invalid_server_name` before a slot is taken, and `422 invalid_memory_limit` and `409 server_name_exists` before any download; `503 upload_busy` as for the import, whose archive-upload limit it shares; `503 plugin_cache_store_unavailable` on the `fs` and `remote-fs` backends; `413 file_too_large` for a body over 512 MiB, more than 10,000 members or a zip directory larger than 10,000 members' (2 KiB each), more than 1 GiB unpacked, a jar of the overrides over 512 MiB or a root `server.properties` over 4 MiB, as it is, with the server's port and RCON settings written to it, or once its first start writes them before and after the file's other lines, with a 43-character password (#5050, #5125); `413 modpack_too_large` for an index over 2 MiB, more than 2,000 files or more than 2 GiB to download; `422 invalid_archive` for a body the zip reader fails on; `422 invalid_modpack_index` for a missing or malformed index; `422 unknown_version` and `503 catalog_unavailable` as create; `422 modpack_host_not_allowed`, whose `host` member names the host, for a file with no HTTPS URL on `cdn.modrinth.com`, before any download; `422` `invalid_path`, `platform_managed_path`, `reserved_name`, `path_too_deep`, `name_too_long`, `path_too_long` or `invalid_filename` for a path the working set cannot hold; `502 checksum_mismatch` for a download whose SHA-512 is not the pack's; `502 catalog_upstream_failed` when Modrinth or a download fails or the fetch passes 45 minutes; and the import's `409 port_taken` / `slug_taken` and `503 port_range_exhausted` / `slug_exhausted`. A failure after the server is created is `503 seed_failed`, or `503 bedrock_port_range_exhausted` when the pack's Geyser finds no free Bedrock port (#5843), as for an import ([`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 13). |
| POST | `/communities/{cid}/servers/modpack/catalog` | Create a server from a pack picked on Modrinth (JSON: `name`, `project_id`, `version_id`, `accept_eula`, `memory_limit_mb`), gated by `server:create` (#4987). `project_id` is the project's id or slug and `version_id` the version's, as the two `…/modpacks` routes below list them; each is 1 to 64 characters, or a `422` (`validation_error`). The API takes the version's `.mrpack`, its primary file or else its first `.mrpack`, fetches it from `cdn.modrinth.com` under the rules a pack's files are fetched by, and checks it against the SHA-512 Modrinth gives. From there the creation is the upload's above, with the same `201` answer and the same refusals, each before the server is created. Beside them: `404 catalog_project_not_found` when the project, the version or a `.mrpack` in it is not on Modrinth, after the name and memory-limit checks and before any download; `413 file_too_large` when the `.mrpack` passes 512 MiB, its download stopped there; `422 modpack_host_not_allowed` when its URL is not one a pack's file may be fetched from; `502 checksum_mismatch` when its SHA-512 is not Modrinth's; and `502 catalog_upstream_failed` when Modrinth or the download fails. It holds its archive-upload slot through the download too. |
| GET | `/communities/{cid}/modpacks/search?q=&limit=&offset=` | Search Modrinth for modpacks to create a server from, gated by `server:create` (#4987): modpack projects with a version for Fabric or Forge, the loaders a pack can make a server of. `q` is at most 256 characters, `limit` 1 to 100 (default 20) and `offset` 0 or more, or a `422` (`validation_error`) before Modrinth is asked. The answer has the catalog search's shape (`hits`, `total_hits`, `offset`, `limit`); `502 catalog_upstream_failed` when Modrinth fails. |
| GET | `/communities/{cid}/modpacks/projects/{project_id_or_slug}` | A modpack project on Modrinth and every version of it, gated by `server:create` (#4987). `project_id_or_slug` is 1 to 64 characters, or a `422` (`validation_error`) before Modrinth is asked. The answer has the catalog project detail's shape (`project`, `versions`). Each version carries its `loaders` and `game_versions`; one none of whose loaders is `fabric` or `forge`, the loaders a pack can make a server of, is listed too, and a creation from it is a `422` (`unsupported_modpack_loader`). `404 catalog_project_not_found` when Modrinth has no such project, `502 catalog_upstream_failed` when it fails. |
| GET / HEAD | `…/{sid}/export` | ZIP export (download). Accepts the Bearer access token, or a `?grant=` download grant so the browser can stream a multi-GB export straight to disk, or the `HttpOnly` download cookie a redemption sets so an interrupted transfer can be retried. The response declares `Cache-Control: no-store` under every credential. `HEAD` is the metadata probe: the same gate and the same headers with no body — including no `Content-Length`, since the zip is built incrementally and the `GET` declares none either — and it neither builds the zip nor records a `server:export` audit event. The `GET` begins the zip **before** the response headers, so a storage outage is a `503` (`storage_unavailable`) rather than a `200` whose body never arrives (#3317). A failure once the body is flowing closes the connection with the body unfinished, so the client sees an incomplete transfer, never a complete archive (#3321). So does a delete of the server that lands while the archive is sent: the delete removes the files the export has not read yet, so the archive would lack them. One that lands after the export's checks and before its first byte is a `404` (#6292). A single file deleted during the export does not end it, and the archive lacks that file if the export had not read it yet. A server whose create seed or import did not finish (`creation_incomplete`, DATABASE.md Section 7) is `409 creation_incomplete`: its archive would import as a whole server that can start (#4069). A server whose delete did not finish is `409 deletion_incomplete` (below, #4813). A server whose `export_metadata.json` would pass the 2 MiB the import reads, once its plugin entries have given up the fields the export may leave out ([`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 11), is `409 export_metadata_too_large`, before any byte is sent: the import would refuse the archive, and the export never leaves plugin rows out to fit (#5025). The descriptor carries the server's schedules only when the caller also holds `schedule:read` on the server, checked for the same user as `file:read`; without it there is no `schedules`, and the import creates none (#4988). One that carries more than the 1,000 schedules the import re-creates is `409 export_too_many_schedules` the same way (#4988). So is an archive past the import's caps (its row above), counted by listing the working set, and the plugin cache for client-only mods, before any byte is sent: more than 9,999 files and client-only mods' jars is `409 export_too_many_files`, and ones that with the `export_metadata.json` take more than 8 GiB are `409 export_too_large` (#4988). A `HEAD` answers the same 409s, and a store outage while the files are counted is the `503` (`storage_unavailable`) above. |
| POST | `…/{sid}/export/download-grant` | Mint that grant: `{download_url, expires_at}`, `Cache-Control: no-store`. Same `file:read` gate as the export, and the same pre-flight — a running server is 409 `server_unsettled`, a server whose creation did not finish is 409 `creation_incomplete`, a server whose delete did not finish is 409 `deletion_incomplete` (#4813), a server whose interrupted backup restore or plugin change cannot be finished first is 503 `seed_failed`, 503 `bedrock_port_range_exhausted` or 409 `server_busy` (#5846), a descriptor the import would refuse is 409 `export_metadata_too_large` (the mint builds the descriptor the export would write, #5025), a server of more than 1,000 schedules is 409 `export_too_many_schedules` when the caller holds `schedule:read`, which decides whether the export carries them (#4988), an archive past the import's caps is 409 `export_too_many_files` or `export_too_large` (the mint counts the files the export would write, #4988), a store outage is 503 `storage_unavailable` (the count lists the working set, which the zip does first, #4758), and no grant is issued; `auth.token.download_grant_ttl_seconds`, 30 s by default (AUTH_API.md Section 3). |
| GET / PATCH / DELETE | `…/{sid}` | Read / update (name, config, game_port) / delete. Every PATCH edit needs `server:update`. A `name` that is blank, shows as empty (#4002) or carries a control character, a line or paragraph separator or a lone surrogate, or is over 100 characters (#3915), is a `422` (`invalid_server_name`), with nothing changed (#3957, #3988); a NUL or a lone surrogate is refused first as `422 validation_error`, as in any request string (#4520). The check is on the name sent, even when it equals the stored one. The Settings tab sends the name only when it changed (#3988), so a server stored with such a name before the rule still saves its other settings, and the `game_port` only when it changed (#4002), so a safe-keys-only edit of a running server is not refused for a port it did not touch; a rename onto a name another server of the community holds is a `409` (`server_name_exists`), shown as its own toast. Reads return a stored name as it is. A `config` that carries a key the platform manages is `422` (`platform_managed_key`, with the `key`), as on create (#5856). `backup_interval_hours` is not a config key; a PATCH carrying it is `422` (`retired_config_key`; DATABASE.md Section 7) — backup cadence is a `backup` schedule. A `config` breaking the blob's bounds is a `422` naming the rule it broke, the same three reasons create answers with — `config_invalid_shape` / `config_null_value` / `config_too_large` (rules and limits: DATABASE.md Section 7); a NUL or a lone surrogate in it is refused first as `422 validation_error`, as in any request string (#4520). Every field of the PATCH reads `null` as not sent, so `"config": null` leaves the stored config as it is; `"config": {}` clears it (DATABASE.md Section 7, #3063). `expected_config`, sent beside `config`, is the config the caller last read: when the server holds another one by now, and not the one asked for either, the edit is refused with `409 config_changed` and nothing changed, rather than undo the edit that made it so (#5818). The system-written `resolved_jar_*` keys are left out of the comparison. Without `expected_config` the config is replaced whatever it holds; `expected_config` without `config` is a `422 validation_error`. A `game_port` change against a server whose `server.properties` is missing is a `409` (`server_properties_missing`): the rewrite preserves the file's other keys, so it refuses rather than republish one without `rcon.password`. An edit whose rewrite of `server.properties` would leave it over 4 MiB, the most the Worker reads at start, as written or once the server's next start writes its port and RCON settings over it, before and after its other lines with a 43-character password, is a `413` (`file_too_large`), measured with the new port for a `game_port` change, with nothing changed (#5125). The Settings tab shows it as its own toast. So is an edit whose rewrite would leave a file in which Java 7, 8 or 11 (Minecraft 1.16 and older), once the next start writes its port and RCON settings, would read a `server-port` other than the one written, or another platform-managed key otherwise than before: a `422` (`platform_managed_key`, with the `key` member), with nothing changed (#5128). The file is read as the files guard reads a write (the `PUT` row), so fixing its lines in the Files tab is the remedy. A DELETE needs the server at rest (`409 server_not_stopped` otherwise) and no Worker assigned: a stop holds its Worker until the final snapshot settles and the server is released, which can wait for the reconciler, and a delete before then is a `409` (`server_assigned`) whose `detail` says what holds the server and when to try again. A DELETE that waited out the lifecycle lock's acquire budget behind another lifecycle operation is the `409 server_busy` instead, which a retry in a moment clears. |
| POST | `…/{sid}/start` · `/stop?force=` · `/restart` | Lifecycle. Stop supports force. A stop of a server already `desired=stopped` but still assigned to a Worker (a drained server still running, a stop left half-done) is accepted and converges it at once, as the reconciler would after its grace window; with no Worker assigned it is `409 invalid_transition`, and while another stop of that server is still converging, or its Worker is not connected and the API is still committing an upload of it from that Worker (#4483), it is `409 transition_conflict`. Right after an API restart, such a stop whose Worker is not connected and has not registered with the new API yet releases nothing and is `503 worker_not_yet_reconnected`, with `Retry-After`, until the reconciler's grace has passed since the restart (#3966). A stop of a server `desired=running` with no Worker assigned yet withdraws the start intent and dispatches nothing. A stop whose final snapshot the Worker refuses `BUSY` or `UNAVAILABLE` still answers `200`, with the server stopped, still assigned and `final_snapshot_refusal` set; the API retries the snapshot on its own, and a stop of such a server retries it at once and is `409 final_snapshot_refused` when the Worker refuses it again (#4056). A stop the Worker refuses `UNAVAILABLE` because it cannot end a container of the server it does not track is `503 worker_unavailable` and records that refusal too (#4596); such a server that reads neither `stopped` nor `crashed` is sent the stop again instead, not the snapshot, by the API on its own and by a stop of it alike, and that stop is `503 worker_unavailable` when the Worker refuses it again. While that Worker is not connected, the stop releases nothing and is `503 worker_unavailable` with `worker_state: "not_connected"` and a `detail` naming what releases the server: the Worker's return, the reconciler's full grace, or the release without the snapshot below (#4111). A start of a server whose create seed or import did not finish (`creation_incomplete`, DATABASE.md Section 7) is `409 creation_incomplete`, with nothing written or dispatched: its working set is only what was written, and no retry clears it, so the remedy is to delete the server and create or import it again. A start of a server whose delete did not finish is `409 deletion_incomplete`, with nothing written or dispatched (below, #4813). A start whose stored files hold a folder nested deeper than 128 levels or a path longer than 847 bytes is `409 member_name_refused` (#3976): the Worker refused to load a tree it could never snapshot, the start is compensated back to stopped, and no retry clears it, so the remedy is to delete or move that folder while the server is stopped. A start or a restart whose launch must write the server's `ops.json` or `whitelist.json` where a folder sits at that name is `409 launch_file_is_a_directory` (#3299, #4608): no retry clears it, so the remedy, with the server stopped, is to delete that folder and start again, or just to start again if the Files tab does not show the folder: on object storage an empty folder is gone once the stop's final snapshot is stored (Section 7.4). A start or a restart over a world its Worker found damaged is `409 working_set_torn` (#3204): the Worker keeps that world as it is, and a start is compensated back to stopped. The API then holds the server (`working_set_torn_worker_id`), so every start of it is `409 working_set_torn`, on any Worker and with nothing sent, until a platform administrator has recovered the world and cleared the hold ([STORAGE.md](../app/STORAGE.md) Section 4.7). A `503 worker_unavailable` from any of the three carries a `worker_state` member, `not_connected` or `no_answer`, when the API knows why the Worker gave no answer ([AUTH_API.md](../app/AUTH_API.md) Section 2); Section 7.4 says how the UI uses it. A start of a server pinned to a Worker (`…/{sid}/worker` below) that cannot take it is `409 pinned_worker_unavailable` with a `worker_state` member, `not_connected`, `draining` or `full`; the server stays stopped and unassigned, nothing is dispatched, and no other Worker is tried (#4096). |
| GET / PUT | `…/{sid}/worker` | The Worker the server is pinned to, `{worker_id}`, or `null` for automatic placement (#4096). Both need `worker:manage`, which only the platform-admin flag gives, beside `server:read` for the `GET` and `server:update` for the `PUT`: a member without one is `403` naming it, and a non-member, a platform admin included, is `404`. The `PUT` takes the same body; its `worker_id` key is required, and any well-formed id is accepted, a Worker that has not registered with the running API included. It changes the pin only while the server is stopped and released (`409 server_not_stopped`, `409 server_assigned`), and is audited as `server:set_worker`. The server read does not carry the pin. |
| POST | `…/{sid}/release-without-snapshot` | Release a server whose Worker refused its stop's final snapshot (`final_snapshot_refusal` set), or whose final snapshot keeps meeting the end of its Worker's session (`final_snapshot_failure` is `session_ended`, #4007), without that snapshot (#4055). Needs `server:stop`; no body; answers the server, unassigned, with `final_snapshot_refusal: null` and no `session_ended`. It sends the Worker nothing but the close of the server's Bedrock tunnel, as every release does, and cannot be undone; what it gives up is in "A stopped server a Worker still holds", below. It is `409 invalid_transition` unless the server is `desired=stopped`, at rest (`stopped`, `crashed` or `unknown`), still assigned to a Worker and holds a refusal or `session_ended`, or awaits its hydrate held by a refused stop whose write failed, which the API remembers until it restarts or until the next stop sent to the server writes that refusal (CONTROL_PLANE.md Section 5, #4635, #4643): a server held for any other reason waits for its snapshot. It is `409 transition_conflict`, with nothing changed, while a stop of the server is still converging, its final snapshot is still in flight or the API is still committing an upload of it from its Worker (#4478), or when a Worker report lands as it releases. Recorded as `server:release_without_snapshot`, `success` or `denied`. |
| GET | `…/{sid}/sessions?limit=&offset=` | The server's recorded game sessions, newest first (`session:read`, community-level, since player IPs are PII; [RELAY.md](../app/RELAY.md) Section 15). |
| POST | `…/{sid}/command` | RCON line → `{output}`. `line` is at most 1,446 UTF-8 bytes (`422`; "Console lines" below). |
| GET | `…/{sid}/files?path=&list=` | Read file (base64) or list directory (entries + `truncated`). A file over 4 MiB is `413 file_too_large`, running or stopped: the Worker refuses it for a running server, and the API for a stopped one, from the size the store reports before any of the file is read (#5044). Such a file is downloaded instead (`…/files/download`). |
| PUT / DELETE | `…/{sid}/files?path=` | Write (base64, versioned) / delete. The root `server.properties` is guarded on **every** files-API write path — `PUT`, `DELETE`, either end of a rename, an upload (direct or archive member), and a rollback: an operation that would change or drop a platform-managed key — `server-port`, the RCON triple, the resource-pack keys — is a `422` (`platform_managed_key`) naming it in the `key` member. A resource-pack key the file does not hold counts as the default the server reads for it (empty, and `false` for `require-resource-pack`): the server adds those lines at its first start, so a version from before it rolls back (#5854). A change is one any Java the server may run on reads, in the file the server starts on: each start of a server with an assigned port first replaces the file's port and RCON lines with its own, before and after the rest ([`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5, `StartServer`), and for a server without one the file as written counts too, since it starts on that until a port is assigned. A start also replaces the file's resource-pack lines with those of the server's pack, or drops them for a server with no pack (#6314, #6349), and the comparison reads the file as that start leaves it, with the assigned pack's lines as the start writes them on the current `server.public_base_url`: Java 7, 8 and 11 still hold them in their line buffer when they read the file's lines after them. Java 7, 8 and 11 read a few crafted files otherwise than later versions do, and where `Properties.load` throws on a line, what counts is what it read before the line, which a server up to Minecraft 1.13.2 starts with (#5050). A write that leaves those Javas reading a key as the API does, or as they read it before the write, is not a change, so a file they throw on can be repaired, and one they already read otherwise can still be edited. Files-API writes are compared, and so are a settings `PATCH` and a resource-pack assign or unassign (their rows, #5120, #5128). A file that comes in through an import, a creation from a modpack or a restore, and what the server's own code writes are not, so on Java 7, 8 or 11 such a file can still hold a line read as a platform-managed key until it is fixed here. At rest a different `rcon.password` is not a change: every start writes a fresh one over it (#4769), so only the running branch of a `PUT` compares it. For a server with a port, a `PUT`, an upload, a rename or a rollback that would leave the root `server.properties` a file that start takes over 4 MiB, the most the Worker reads, is a `413` (`file_too_large`), as one over 4 MiB is, with nothing written (#5125, #5127). The guard is over the keys, not the filename: editing the file's other keys is unaffected, and a root `server.properties` that carries none of those keys still deletes and still renames away. A `PUT` to a path **under** that name is a `422` (`platform_managed_path`) instead — the write creates the name as a directory, which the key guard cannot see and the platform's writes cannot survive. A `PUT` to a root name starting `.mcsd_generation` — the Worker's generation marker — or under one is a `422` (`reserved_name`), running or at rest; a `DELETE` of such an entry stays allowed, so one planted before the guard can be removed while the server is stopped. So is a `PUT` whose path has a component named exactly `.dir`, at any depth and on either storage backend: the object store keeps a new folder as a `.dir` marker, which its listing hides and a later mkdir writes again (#4538). A `.dir` entry made before stays readable and deletable. A `PUT` whose path the member-name rule refuses ([`STORAGE.md`](../app/STORAGE.md) Section 6.2) is a `422`, running or at rest and on either storage backend: `path_too_deep` for a file more than 128 directory levels deep (the root is level 0 and only directories count, so a file path may have 129 components), `name_too_long` for a component over 255 bytes in UTF-8, `path_too_long` for a path over 847 bytes. One whose path carries a `\`, a C1 control character, a line or paragraph separator, a lone surrogate or a Unicode noncharacter in any component is a `422` (`invalid_name_character`); C0 and DEL stay `invalid_path` (#3969, #3973); a NUL in a request string is refused first as `422 validation_error` (#4520). A `DELETE` does not ask, so a name created before the rule, or by the running server, can still be removed. |
| POST | `…/{sid}/files/directories?path=` | mkdir. The root `server.properties` path — and anything under it, whose missing parents are created — is a `422` (`platform_managed_path`): the platform's own writes publish a file there, so no directory may stand in its place. A root name starting `.mcsd_generation`, or a path under one, is a `422` (`reserved_name`), and so is a path with a component named exactly `.dir`, at any depth (#4538). The path is judged by the same name rule as a `PUT`, the new directory counting as a level, so it may have 128 components (#3973), and held to 842 bytes, the path cap less the 5 bytes of the `.dir` marker the object store keeps it as (`path_too_long`, #3979). A path that is a file, or lies below one, is a `409` (`destination_exists`) on either storage backend, with nothing created (#4324). |
| GET / HEAD | `…/{sid}/files/download?path=` | Raw download (file bytes, or a streamed ZIP for a directory). Accepts the Bearer access token, or a `?grant=` download grant so the browser can stream a multi-GB directory straight to disk, or the `HttpOnly` download cookie a redemption sets so an interrupted transfer can be retried. The response declares `Cache-Control: no-store` under every credential. `HEAD` is the metadata probe: the same gate and the same headers with no body — a file's `Content-Length` when it is known, none for the incrementally built directory ZIP — and it neither opens the download stream (no directory ZIP is built, no file bytes are streamed) nor records a `file:download` audit event. The file/directory dispatch itself is the `GET`'s, unchanged: resolving which branch a path takes reads the parent listing and, for a file, pulls one chunk to confirm it is readable. The `GET` then begins its stream **before** the response headers, so a path that went away after that dispatch is a `404` and a storage outage a `503` (`storage_unavailable`) rather than a `200` whose body never arrives. A failure once the body is flowing closes the connection with the body unfinished: a directory ZIP ends without its final chunk and a file short of its `Content-Length`, so the client sees an incomplete transfer, never a complete file (#3321). A directory ZIP ends so too when a delete of the server lands while it is sent, and one that lands after the download's checks and before its first byte is a `404` (#6292). |
| POST | `…/{sid}/files/download-grant?path=` | Mint that grant: `{download_url, expires_at}`, `Cache-Control: no-store`. Same `file:read` gate as the download, and the same pre-flight — missing path 404, traversal 422 `invalid_path`, running server 409 `server_unsettled`. `path` is a **query** parameter so mint and redemption bind the identical string; `auth.token.download_grant_ttl_seconds`, 30 s by default (AUTH_API.md Section 3). |
| POST | `…/{sid}/files/upload?path=&extract=` | Multipart upload, optional ZIP extract. An upload landing on the root `server.properties` — directly or as an archive member — that changes a platform-managed key is a `422` (`platform_managed_key`), `rcon.password` excepted, as at rest under `PUT`; an offending archive member is caught before any write, so the whole extract is refused with nothing written. For a server with a port, one that the server's next start would take over 4 MiB, the most the Worker reads, is a `413` (`file_too_large`), caught the same way (#5127). An upload landing **under** that name — `path` naming it, or a member named `server.properties/…` — is a `422` (`platform_managed_path`), caught in the same pre-write scan; the check is on the resulting path, so the same member under a subdirectory is ordinary user data. An upload or member landing at a root name starting `.mcsd_generation`, or under one, is a `422` (`reserved_name`), caught in the same scan, and so is one whose resulting path has a component named exactly `.dir`, at any depth (#4538). The one exception is on extract: an empty member whose last component is `.dir` is the folder marker a backup of the object store holds an empty folder as, so it makes that folder, judged as a mkdir of it is, on either backend, and is not written as a file. A `.dir` member with content is still refused. The resulting path of the upload, and of each member once joined to `path`, is judged by the same name rule as a `PUT` in the same scan (`path_too_deep`, `name_too_long`, `path_too_long`, `invalid_name_character`), so one refused member refuses the whole extract with nothing written; a member name with a C0 or DEL character is a `422` (`invalid_path`) there too (#3973). A member landing on the working-set root or a directory is a `422` (`invalid_path`), and one landing below a file a `409` (`destination_exists`), whether the store holds that directory or file already or an earlier member creates it; every member is judged before the first write, so nothing is written. Duplicate members are admitted, and the last one wins (#4317). An upload whose `path` is a file, or lies below one, is a `409` (`destination_exists`) on either storage backend, with nothing written (#4318). With `extract=true`, a body the zip / tar.gz reader fails on — not an archive at all, cut short, damage the reader detects, an encrypted member or an unsupported compression method — is a `422` (`invalid_archive`); the whole archive is read before the first write, so nothing is written. A tar.gz is read to its gzip end, so a header past the first that does not read, no end-of-archive marker, anything but zeros past it, a gzip CRC32 or ISIZE that does not match, and bytes after the gzip stream that are neither another gzip member nor zero padding are a `422` (`invalid_archive`) too (#3778), and so are a sparse member whose map reaches past its stored data, which would make the reader seek back, or has more than 10,000 regions (#3869), a chain of extended headers too long for the reader, and a walk over the header limits, whose `detail` names the limit: more than 1 MiB of headers before a member, extended headers (PAX records, long names) included, or members that hold more than 32 PAX records each, global ones included, or more than 8 Mi characters of names, link names and PAX records in all (#3810), or more than 1,000,000 GNU sparse regions in all (#3869). With `extract=true`, an archive of more than 10,000 members, directories included, or whose members decompress to more than 512 MiB in all, is a `413` (`archive_too_large`, #5760), refused in the same read before the first write, so nothing is written. So is a zip whose directory is larger than 10,000 members' (2 KiB each), or holds more records than that, before the archive is opened (#5802). Every byte a tar.gz decompresses counts toward the extracted-size cap, headers, extended-header data and skipped member data included (#3810). With `extract=true` the upload counts toward the archive-upload limit it shares with `…/backups/upload`, `…/servers/import`, `…/servers/modpack` and `…/servers/modpack/catalog`: at most four archive uploads at a time across the five routes. One past that is a `503` (`upload_busy`), refused before its body is read and before anything is written; sending it again shortly is the remedy (#3843). An upload without `extract` is never refused this way. The part's filename names the file written under `path`, so one that cannot name a file is a `422` (`invalid_filename`), refused before the upload is read (and, with `extract=true`, before an archive-upload slot is taken), with nothing written: a name that is blank, carries a control character (C0, DEL or C1), a line or paragraph separator (U+2028, U+2029, #3988), a lone surrogate or a Unicode noncharacter, contains `/` or `\`, or is over 255 bytes in UTF-8 (#3922). The path rules above still apply to a name that passes. |
| POST | `…/{sid}/files/rename` | `{from, to}`. Both ends are guarded against the root `server.properties`: renaming it away is refused when it holds a platform-managed key, and renaming another file onto that name is refused when that file carries one — either is a `422` (`platform_managed_key`) naming the key. `rcon.password` does not count, as at rest under `PUT`. A rename **onto** that name whose source exceeds the edit cap is a `413`, since the guard compares the source bytes rather than scanning an unbounded body, and so, for a server with a port, is one whose source the server's next start would take over 4 MiB, with nothing moved (#5127). Renaming a **directory** onto that name, or anything — a file included — to a path **under** it, is a `422` (`platform_managed_path`) — a directory there breaks the platform's writes; moving one already standing there away still works. A destination at a root name starting `.mcsd_generation`, or under one, is a `422` (`reserved_name`), and so is a destination with a component named exactly `.dir`, at any depth (#4538); the source is not guarded, so such an entry can still be renamed away. The destination is judged by the same name rule as a `PUT`, its depth and length only where the move grows them: the depth when it has more components than the source, a directory's destination counting as a level, and the length when it has more bytes. A directory rename also judges the names the move creates below the destination the same way, so a subtree that would end up more than 128 directory levels deep or with a path over 847 bytes is a `422` (`path_too_deep` / `path_too_long`) with nothing moved. A name already past a limit can still be renamed at its own level, to a longer name too; the names below are measured as stored and not judged by their characters, so one no path can spell moves with the rest. The source is not judged, so a name created before the rule can be renamed to one it admits (#3973). |
| POST | `…/{sid}/files/search` | `{query, by, max_results}` → matching paths. At most 500 results, 10,000 files scanned and 60 s (#5790); past any of them the answer has what was found, with `truncated` set and `stopped_by` naming the limit: `results`, `files` or `time` (#5824). A client that disconnects ends the search. |
| GET | `…/{sid}/files/history?path=` | Retained versions, newest first, each `{version_id, size, changed_by, changed_by_username, operation}`. A version is the content from before a change; `changed_by` is the user who made that change and `operation` its audit operation code: `file:write`, `file:upload`, `file:delete` or `file:rollback`. All three are `null` when no origin is recorded: a version retained before origins were, one another dashboard write captured, or one a running server's edit captured that the Worker then refused or did not confirm, or whose origin could not be recorded after the Worker applied the edit. A recorded origin naming any other operation lists as none. `changed_by_username` is resolved at read time and is `null` for a user who no longer exists. Gated by `file:history` alone, so it shows each version's size and author without `file:read` or `audit:read`, as the Backups list shows each backup's author (#4989). |
| GET | `…/{sid}/files/version?path=&version_id=` | One retained version's content (base64), read-only, for a preview before a rollback and for the history's diff view (#4989). Gated by `file:read`, as the current-file read is: `file:history` lists versions but grants no content. A version over 4 MiB is `413 file_too_large`, as the file read above refuses a file, from the size the store reports before any of it is read (#5044). |
| POST | `…/{sid}/files/rollback?path=` | `{version_id}`. Rolling the root `server.properties` back to a version whose platform-managed keys differ from the file's current ones — a stale `server-port`, say — is a `422` (`platform_managed_key`); a version differing only in the user's own keys, or in `rcon.password`, which every start replaces (#4769), rolls back normally. For a server with a port, a version of it that the server's next start would take over 4 MiB is a `413` (`file_too_large`), with nothing written (#5127). A path at a root name starting `.mcsd_generation`, or under one, is a `422` (`reserved_name`), even for a version retained before the name was reserved, and so is a path with a component named exactly `.dir`, at any depth (#4538). A rollback of a file that no longer exists creates its name again, so a path the member-name rule refuses ([`STORAGE.md`](../app/STORAGE.md) Section 6.2) is a `422` (`path_too_deep`, `name_too_long` or `path_too_long`) then (#4008); a file still there rolls back in place whatever its name. A rollback whose path now lies below a file — `a/b.txt` after `a` became one — is a `409` (`destination_exists`) on either storage backend, with nothing written (#4318). One whose path is now a directory is a `422` (`invalid_path`) on either backend, with nothing written. |
| GET / POST | `…/{sid}/backups` | List / create on-demand backup. A working set whose archive would decompress past the 8 GiB backup cap is a `409` (`working_set_too_large`), with nothing written: such a backup could be neither restored nor uploaded again (#3859). So is one whose archive would hold more than 1,000,000 members, files and folders, the upload's entry cap: such a backup could not be uploaded again (#3932). A backup of a running server whose files hold a folder nested deeper than 128 levels or a path longer than 847 bytes is `409 member_name_refused`, with nothing written: the Worker's snapshot refused that tree, and no retry clears it while the folder is there (#3342). |
| GET | `…/{sid}/backups/statistics` | count / total bytes / newest / oldest. |
| POST | `…/{sid}/backups/upload` | Upload an off-host backup archive. A restore republishes the archive's members verbatim as the working set, so a member named `server.properties/…` — or a directory member named `server.properties` — is a `422` (`platform_managed_path`), refused before the archive is stored; a nested `backups/server.properties/…` member is ordinary user data. A member at a root name starting `.mcsd_generation`, or under one, is a `422` (`reserved_name`), refused before the archive is stored. A member the member-name rule refuses ([`STORAGE.md`](../app/STORAGE.md) Section 6.2) — more than 128 directory levels deep, a component over 255 bytes in UTF-8 or a path over 847 bytes — is a `422` (`invalid_archive`) whose `detail` names the member and the reason (`path_too_deep`, `name_too_long` or `path_too_long`), refused before the archive is stored (#3973). The characters the files-API writes refuse are not refused here: a backup the platform wrote of names a running server created uploads again. A non-archive or otherwise unsafe member stays a `422` (`invalid_archive`), whose `detail` names the refusal (for a member, its name and the reason; a name over 256 characters is cut to its first 256 and marked `…(truncated, N chars)`). An archive of more than 1,000,000 members, files and directories, is a `422` (`invalid_archive`) too; no backup the platform writes holds more (#3932). The archive is read to its gzip end, so a header past the first that does not read, no end-of-archive marker, anything but zeros past it, a gzip CRC32 or ISIZE that does not match, or bytes after the gzip stream that are neither another gzip member nor zero padding is a `422` (`invalid_archive`) too (#3778), and so are a sparse member whose map reaches past its stored data, which would make the reader seek back, or has more than 10,000 regions (#3869), a chain of extended headers too long for the reader, and a walk over the header limits, whose `detail` names the limit: more than 1 MiB of headers before a member, extended headers (PAX records, long names) included, or members that hold more than 32 PAX records each, global ones included, or more than 8 Mi characters of names, link names and PAX records plus 16 Ki a member, or more than 1,000,000 GNU sparse regions in all, the limits restore holds a backup to (#3810, #3932, #3869). The archive is published under the server's lifecycle lock, so while another lifecycle operation holds that lock past its acquire budget the upload is a `409` (`server_busy`), refused without being stored; the operator retries. The upload counts toward the archive-upload limit it shares with `…/files/upload?extract=true`, `…/servers/import`, `…/servers/modpack` and `…/servers/modpack/catalog`: at most four archive uploads at a time across the five routes. One past that is a `503` (`upload_busy`), refused before its archive is read and without being stored; sending it again shortly is the remedy (#3843). Once its body is read, an upload whose client disconnects still runs to its end and is stored. |
| GET / HEAD | `…/{sid}/backups/{bid}/download` | Download archive. Accepts the Bearer access token, or a `?grant=` download grant so the browser can stream a multi-GB archive straight to disk, or the `HttpOnly` download cookie a redemption sets so an interrupted transfer can be retried. **Resumable**: the response declares `Accept-Ranges: bytes` and a strong `ETag`, and a single `Range` request is served `206` with `Content-Range` over a ranged read (`416` + `Content-Range: bytes */<size>` when unsatisfiable; a malformed or multi-range `Range` is ignored and the whole archive served). `If-Range` is honoured, so a resumed request that names a stale representation gets the current archive whole. The browser's own retry of an interrupted transfer authenticates with the `HttpOnly` download cookie a grant redemption sets, since the `?grant=` in the retried URL has expired by then (AUTH_API.md Section 3). The response declares `Cache-Control: no-store` on both the `200` and the `206`, under every credential. `HEAD` is the metadata probe a resumable client sends first: the same gate and the same headers with no body, so `Content-Length`, `Accept-Ranges` and the `ETag` are learned without starting a transfer. It never opens the archive stream and records no `backup:download` audit event; `Range` is not honoured on it (RFC 9110 Section 14.2 defines range handling for `GET` only), so a probe always reports the whole archive. |
| POST | `…/{sid}/backups/{bid}/download-grant` | Mint that grant: `{download_url, expires_at}`, `Cache-Control: no-store`. Same `backup:read` gate as the download, and the same pre-flight (the row lookup, then the archive's size, a stat or `HEAD`) — an unknown backup or one whose archive is missing is 404, a store outage 503 `storage_unavailable`, and no grant is issued (#4758); `auth.token.download_grant_ttl_seconds`, 30 s by default (AUTH_API.md Section 3). |
| POST | `…/{sid}/backups/{bid}/restore[?force=true]` | **Server must be stopped.** `?force=true` overrides the quarantine gate. |
| DELETE | `…/{sid}/backups/{bid}` | Delete. |
| PUT / DELETE | `…/{sid}/backups/retention` | Set / clear the scheduled-backup retention policy: `{keep_last}` (≥ 1) XOR `{daily, weekly, monthly}` (each ≥ 0, one > 0); an invalid shape is 422 `invalid_retention_policy`, and a count above 10,000 is 422 `validation_error` (#4519). Gated by `backup:schedule`. Applies only to `source=scheduled` backups — manual/uploaded rows are never auto-deleted. The tiered form keeps one backup of each of the most recent `daily` UTC days, `weekly` ISO weeks and `monthly` calendar months that hold a scheduled backup; a day, week or month that holds none does not count (#5453). Scheduled backups are chosen as keepers in three ranks: first those whose `size_bytes` is recorded and whose `health` is `healthy`, `unknown` or `unreadable`, then a `quarantined` one whose `size_bytes` is recorded, then one whose `size_bytes` is null, whatever its `health`. A backup keeps a keep-N slot only when too few backups of the ranks above it are left to fill the N, and a day, week or month only when it holds none of them. Setting starts a prune at once; thereafter each successful scheduled backup run prunes (each deletion audited as `backup:delete`, no actor). The prune runs in the background (#4168): the `PUT` answers `200` with the policy once it is committed, before the prune ends, so a backups list read right after can still hold backups the prune has yet to delete. The writes made while the server's prune runs get one more prune when it ends, which applies the newest policy (#4506). The running prune reads the policy again before each deletion and deletes a backup only while that policy, applied to the backups left, selects it, so a policy cleared or raised during it applies from its next deletion (#6313). A change committed after the re-read for a deletion does not stop that deletion: one more backup can still go. With `only_if_unset: true` in the `PUT` body (#4168) the policy is set only while the server has none: a server that has one by then answers `409 retention_already_set`, and nothing is written or pruned. The check is the write itself, so of two such writes at once only one sets the policy. Policy readable as `backup_retention` on the server read; null while unconfigured. |
| GET | `…/{sid}/groups` | Groups attached to this server. |
| GET / POST | `/communities/{cid}/groups` | Player groups (`kind`: `op` \| `whitelist`). A group's name, on create and rename, follows the server-name rule: one that is over 100 characters (#4521), is blank, shows as empty, or carries a control character, a line or paragraph separator or a lone surrogate is a `422` (`invalid_group_name`), and a group stored with such a name before the rule keeps it (#4002). |
| GET / PATCH / DELETE | `…/groups/{gid}` | Read / rename / delete. |
| POST / DELETE | `…/groups/{gid}/players[/{uuid}]` | Add / remove player (uuid + username). |
| GET | `/communities/{cid}/player-profiles/{username}` | Look a Java Edition username up at Mojang for the add-player form (`group:manage`): `{uuid, username}`, with the account's own spelling of the name. Nothing is stored and the read is not audited. A name of `[A-Za-z0-9_]{1,16}` that no account has is `404 player_not_found`. A name outside that pattern is never sent to Mojang, and the web UI does not look one up (Section 6.10). Any other failure (a refusal or rate limit from Mojang, a timeout, a body it cannot read) is `502 player_lookup_failed` (#4984). |
| GET / PUT / DELETE | `…/groups/{gid}/servers[/{sid}]` | List / attach / detach server. |
| GET / POST | `…/{sid}/schedules` | List / create a per-server schedule (`name`, `action` ∈ command\|start\|stop\|restart\|backup, `cron` XOR `interval_seconds`, `timezone`, `enabled`, `command` for `command`, `warning_steps` for stop/restart, `only_when_running` for backup — defaults to `true`, skipping an occurrence that finds the server stopped; rejected on any other action). Reads need `schedule:read`; writes need `schedule:manage` **and** the action's own permission (`command`→`server:command`, `start/stop/restart`→`server:{start,stop,restart}`, `backup`→`backup:schedule`) — anti-escalation. Authorization is write-time only: the runner executes as the system, so revoking a permission does not stop existing schedules. `next_run_at` is null while disabled, recomputed on enable. A `name` over 100 characters, counted as code points once trimmed, is `422 invalid_schedule_name` on create and edit (#4521); a schedule stored with a longer name before that rule keeps it. An `interval_seconds` past 2,147,483,647, the column's largest value, is `422 validation_error` (#4521). A `cron` over 1,024 characters is `422 validation_error` on create and edit, before anything parses it (#5095); a schedule stored with a longer one before that rule keeps it. |
| GET / PATCH / DELETE | `…/{sid}/schedules/{scid}` | Read / edit (partial; action immutable) / delete a schedule. |
| GET | `…/{sid}/schedules/{scid}/runs` | Execution history newest-first (`schedule:read`). |
| POST | `…/{sid}/schedules/preview` | The next 5 occurrences of a cadence (`cron` or `interval_seconds`, and `timezone`) without creating a schedule (`schedule:read`); an invalid one is the create's 422 (`invalid_cron`, `invalid_cadence`, `invalid_timezone`, or `validation_error` for an `interval_seconds` past its maximum or a `cron` over 1,024 characters). An interval cadence lists the grid a schedule fires on: `epoch + k × interval`, shifted by the schedule's own fixed offset, which is below 10% of the interval (#4796). With the optional `schedule_id`, which the edit dialog sends, the list is that schedule's exact next runs; the id only seeds the offset and is not looked up. Without it, as in the create dialog, the grid is unshifted and each run of the saved schedule comes its offset after a grid instant. The first run can then come before the first listed time: at 00:30 UTC with a 24 h interval the list starts at 00:00 the next day, and a schedule whose offset is 1 h 9 min 53 s first fires at 01:09:53 the same day. |

**A stopped server a Worker still holds.** A stop keeps its Worker assigned
until the final snapshot settles, and that snapshot then replaces the
authoritative copy (REQUIREMENTS.md Section 6.9). Until the server is released,
every write to its working set — a file write, upload, rename, delete, mkdir or
rollback, a restore, a plugin or resource-pack change, a PATCH that is not
safe-keys-only — and a manual backup, an export and its grant are
`409 server_assigned`, with a `detail` that says the server stays assigned until
its final snapshot is taken, and, if the Worker refuses the snapshot, until a
retry succeeds or someone allowed to stop it releases it without the snapshot
(#3998, #4056). Reads are served. A scheduled backup waits for the release by
itself, for up to `reconciler.grace_seconds`, and then records a `skipped` run
with the detail `server_assigned` (CONFIGURATION.md Section 5.14). The server
read's `final_snapshot_refusal` says when the Worker has refused that final
snapshot (`busy` / `unavailable`) rather than not answered it yet (#4054). A
retry of it left unanswered keeps the refusal, since the snapshot is still owed
(#4111). A stop the Worker refuses because it cannot end a container of the
server it does not track records `unavailable` too, the refusal that snapshot
would draw (#4596). The API retries a refused snapshot on its own, with no bound
(CONFIGURATION.md Section 5.6), so such a hold lasts until a retry succeeds or
the release below.
While a refusal is recorded, a holder of `server:stop` can release the
server without the snapshot (`…/release-without-snapshot`, above; #4055), and
so while the server records that its final snapshot keeps meeting the end of
its Worker's session (`final_snapshot_failure` is `session_ended`, #4007),
since that hold has no bound either.
Its confirmation must say the three things the release gives up:

- the progression since the last snapshot, which is lost once the server
  starts on another Worker, or once a write to its files advances the store
  and the same Worker then hydrates over it at a start. A Worker that finds
  the set damaged keeps it instead and does not start the server until a
  platform administrator has recovered the world (#3204);
- a copy of the server may still run on the old Worker until that Worker
  next starts the server, reclaims it or boots, so a start elsewhere can run
  the world twice;
- it cannot be undone.

The confirmation is its own dialog, never the force-stop one and never an
entry of the Stop menu (Section 6.4; #4057): title "Release this server
without its final save?"; body the lead "This cannot be undone. The host has
not saved this server's latest world, so changes since the last snapshot can
be lost.", then three list items: "If the server next starts on another host,
those changes are gone. A copy may still be running on the old host, so the
same world could run twice."; "If it starts on the same host, they are
replaced when its files were edited or restored first, or when a player-group
change made since the last start is not yet written to its files."; "If that
host finds the files damaged, it keeps them and does not start the server
until a platform administrator has recovered the world."; confirm (danger)
"Release without saving"; Cancel has the default focus.

**A server whose delete did not finish.** A delete packs the server's working
set into the `final.tar.gz` it keeps, removes the rest, and then deletes the
row. The row is marked once the pack is done (`deletion_incomplete`, DATABASE.md
Section 7, #4813), so when a later step fails the server stays listed. Every write
to its working set, a PATCH that is not safe-keys-only, a manual backup, an
export and its grant, and a start then answer `409 deletion_incomplete`: a new
working set would be packed over `final.tar.gz` by the next delete. Reads are
served, and the delete is the one action left; it keeps the first pack. A
scheduled start or backup records a failed run.

**Request body limits.** Every route reads at most a fixed amount of request
body and answers a larger one **413**, by `Content-Length` before reading
anything and by streamed size otherwise — so a body is never buffered, parsed or
spooled to disk past its route's limit. The limits are constants:

| Routes | Most body read | 413 `reason` |
|---|---|---|
| Every route not listed below (all JSON routes) | 1 MiB | `request_too_large` |
| `PUT …/files` | 11,250,352 bytes: twice the base64 of a 4 MiB file (2 × 5,592,408 characters) + 64 KiB. Twice, because a JSON encoder may write the `/` of base64 as `\/`, and a file of all `0xFF` bytes is nothing but `/`; a body that `\uXXXX`-escapes its characters is not provided for | `file_too_large` |
| `POST …/files/upload`, `POST …/servers/modpack` | 512 MiB file + 1 MiB of multipart envelope | `file_too_large` |
| `POST …/servers/import` | 8,618,803,200-byte file (8 GiB + 8 MiB + 10,000 × 2 KiB: what the export writes of a server at the import's caps, #4988) + 1 MiB | `file_too_large` |
| `POST …/backups/upload` | 8 GiB + 8 MiB file + 1 MiB: what the backup writers can write (#3932) | `too_large` |
| `POST …/plugins` | 512 MiB jar + 1 MiB | `file_too_large` |
| `POST /resource-packs` | 256 MiB pack + 1 MiB | `too_large` |
| `POST /data-plane/…/snapshot` (Worker only) | 50 GiB, with its own `Content-Length` gate | `snapshot_too_large` |

Each listed limit is the route's own cap plus room for its envelope, so the
route's own check still decides at the cap and the answer is the same reason
however far past it the body was. No route reads a body on a `GET`, `HEAD` or
`OPTIONS` request: one that carries a body is answered `413 request_too_large`
before any route runs, credential or not. With a `Content-Length` above zero,
none of the body is read. With `Transfer-Encoding`, the body is read until its
first bytes arrive and no further, and one that ends without any is no body: the
request gets its route's answer. A request that carries
`Transfer-Encoding` has no declared length,
whatever `Content-Length` it also carries (the server frames it as chunked and
ignores the length): it is bounded by streamed size only. An edit's `content_base64` longer than 5,592,408 characters is
refused 413 `file_too_large` before it is decoded; one that decodes to more than
4 MiB is refused the same way after.

Every 413 of the API carries a reason. One without comes from a proxy in front
of it, such as the tunnel's cap of about 100 MB, so the uploads (files, plugins,
resource packs, backups, imports and modpacks) say that the upload was refused
as too large before it reached the dashboard, and name no limit of the API's
(#5752, #5758).

**A body sent without a credential is held to 64 KiB.** The credential is
checked from the request's headers alone, before its body is read. A valid user
access token or the Worker credential keeps the route's limit above. Any other
request is held to **64 KiB** of body, or to its route's limit if that is
smaller: no `Authorization` header, a malformed or invalid one, an expired
token, or a deactivated account's token. Past 64 KiB such a request is answered
`413 credential_required_for_body`, by `Content-Length` before reading anything
and by streamed size otherwise. That reason is distinct from the route's own cap
(`request_too_large` and the reasons in the table above). Within the limit the
body is read and the route answers as usual, with its `401`, after the read. A
route that checks the caller before it reads any body answers its `401` first
instead, whatever the body's size, and the route reads none of it: the snapshot
route above, an upload route sent a request whose `Content-Type` is not
`multipart/form-data`, and every route that requires a credential and takes no
body, such as a server's start (on a `GET` or `HEAD`, a body gets the `413`
above first). The
routes that take a body without a credential are `POST /users`, `POST
/auth/login`, `/auth/refresh` and `/auth/logout`, and their bodies are far below
the limit. A caller with a valid credential whom the route refuses gets its
`403` or `404` once the body, within the route's limit, has been read. An upload
or a large edit sent with an expired access token is therefore answered `413
credential_required_for_body`, not `401`; the client refreshes and sends it
again, as on a 401 (Section 7.1).

**An answer given before the body was read through** — the refusals above, a
`413`, or any response to a request whose body was not read, on any method and
whether or not a route matched (a `404` or `405` included) — is delivered in one
of two ways. If at most **16 MiB** of the declared body is still unread, the
server reads and drops it (for at most 10 seconds) and then answers, so the
client finishes sending, receives the answer, and the connection stays usable.
Otherwise — a longer rest, a transfer-encoded body (no declared length, even
beside a `Content-Length`), a rest that does not arrive in time, a body the
client is holding back for `100 Continue`, or the rest of a body refused on a
`GET`, `HEAD` or `OPTIONS` (its `413` above) — nothing more is read: the response carries
`Connection: close` and the connection is closed once it is sent, so a client
does not decide how long it stays open. A request with no body (neither header,
or a length of zero) is never affected, nor is a `GET`, `HEAD` or `OPTIONS` whose
transfer-encoded body was empty. A client still writing a large body at that moment may see
the connection reset before it reads the answer; a client that must have the
answer for a large upload sends `Expect: 100-continue`, or reads while it writes.

**Console lines.** A console line is one RCON command, and the game server
accepts at most **1,446 UTF-8 bytes** of command (a longer packet makes it drop
the connection without answering). `POST …/command`'s `line` and a schedule's
`command` are held to that, and a schedule warning step's `message` to 1,442
bytes (it is broadcast as `say <message>`); past it they are a `422`
`validation_error` whose entry is `string_too_long`. The limit is in bytes, so
non-ASCII text reaches it in fewer characters. A schedule stored before the
limit existed is not rewritten: an over-long command fails its run with the
detail `console_line_too_long`, and an over-long warning is not broadcast.
On a network path that splits the command packet (a smaller MTU than Docker's
default bridge), the game server can drop a command near the limit by closing
its console connection without answering; that command fails with `409`
`command_dropped` (`CONTROL_PLANE.md` Section 3.1), and the Console tab says so
instead of reporting a failed connection. A server that ran the command and
then crashed looks the same, so the line says the outcome is unknown and asks
the user to check the console output and server state before retrying.

**A refused `server.properties`.** The server's own code can replace its
`server.properties` with a symbolic link, a FIFO or other special file, or a
file over 4 MiB, and the host then refuses to read it (`SECURITY.md`
Section 6). A start, a restart (on its relaunch), a console command and a
backup of the running server each need that file, and each fails with `409`
`server_properties_unreadable` (`CONTROL_PLANE.md` Section 7) instead of
`command_failed`. The response carries only the reason: which refusal it was,
and the host path, stay in the logs, and nothing of the file's content is ever
sent. The lifecycle toast and the Console line tell the user to restore a
regular `server.properties` while the server is stopped, giving a backup
restore as the example. They do not point at the Files tab: a snapshot leaves a
link or special file out, so the stored copy then has no `server.properties`
at all, and the Files tab refuses to recreate the platform-managed keys
(`server-port` among them) that a backup restore re-applies. The Backups tab
says a stopped server can still be backed up, since that backup needs no
console connection. A graceful **stop** of such a server is not refused: it
skips the final save-all the platform sends first, which needs RCON, and falls
back to a stop signal. The Worker waits while the server's own shutdown save
keeps writing, but a server killed after the idle window or at the cap is left
with a partial save (issue #3436). The stop answers `200` as usual; only the
host log says the flush was skipped.

**A command the host did not get to.** The host runs one server's commands one
at a time, and its long-running ones share a few slots with other servers'
work, so a command can wait there (`CONTROL_PLANE.md` Section 5, "Expiry"). A
command still waiting when the API's own deadline is about to pass is answered
without being run. A start, a stop, a restart, a console command and a backup
of a running server then fail with `409` `command_expired` instead of
`command_failed`: nothing was applied, so retrying is safe. The lifecycle toast
and the Console line say the host was busy and ask the user to try again; the
Console line does not say the console connection failed, since it was never
opened. A start stays pending on its host, whether its start command or its
hydrate expired, since the answer does not rule out an instance of the server
there, and the system retries it (`CONTROL_PLANE.md` Section 5). So its toast
says that instead of asking for another try (Section 7.4). A stop keeps its
intent, so the system replays it on its own as well. The Files
tab keeps its generic failure message, and a backup keeps the Backups tab's
generic one. A stop's final snapshot never fails this way: it runs however long
it waits.

**Storage outages on the working-set routes.** When the store holding a
server's working set cannot serve the request, these routes answer **503
`storage_unavailable`** — retry the same request unchanged:

- every read: `GET …/files` (read and list), `…/files/history`,
  `…/files/version`, `…/files/search`, `…/files/download` and its
  `download-grant`, and `GET …/export`;
- the writes a repeat completes: `PUT …/files`, `…/files/upload` (archive
  extract included — the repeat rewrites every member) and
  `…/files/directories`. The interrupted attempt may already have applied the
  change (a file can be replaced before its write reports the outage);
  repeating it completes it. Each attempt that got as far as replacing a file
  retained the content it replaced, so a repeat can use up one more slot of
  that file's bounded version history than a first-time success would;
- `POST …/start`: the EULA check, and the `accept_eula` write, both run before
  anything is started.

`DELETE …/files`, `…/files/rename` and `…/files/rollback` answer the same
**503 `storage_unavailable`** (#3317), but check what stands before you retry:
the interrupted attempt may already have applied the change, in part or in
full. A repeat converges. It finishes the change, or answers what the failed
attempt left:

| Route | What the interrupted attempt can leave | The repeat answers |
|---|---|---|
| `DELETE …/files` (a file or a directory) | nothing deleted, part of a directory, or all of it | `204`, or `404` once all of it is gone |
| `…/files/rename` (a file or a directory) | nothing moved; the move done; or, on the object backend, which copies and then deletes, files under both names. For a directory, the destination can be complete while the source is partial, or the reverse | `204`, `409 destination_exists` while both names stand, or `404` once the source is gone |
| `…/files/rollback` | the file unchanged, or holding the restored content | `204`: a failed edit evicts no version, so the version is still there to restore ([`STORAGE.md`](../app/STORAGE.md) Section 5, #4475) |

After a failed directory rename, check both names before deleting either:
either one can hold the only copy of some files. On the filesystem backend a
rename is one `rename(2)`, so it never leaves both names. The Files tab says
that the change may have been applied and fetches the listing again, so the
user sees what stands. After a rollback it also fetches the history and the
open file again; an unsaved draft stays in the editor over it. A delete or
rename closes the open file as it does on success (Section 6.6).

`PATCH …/{sid}` answers **503 `storage_unavailable`** when the store fails
while it reads `server.properties` before its commit, which an edit carrying
`game_port` or `config` does on a server no Worker holds (#5125): nothing
changed, so retry the same request unchanged. The Settings tab shows its
generic error toast for it. Once the edit has committed, a store failure reading or writing that file answers
503 `seed_failed` instead: the edit stands, and the same request sent again
once the server is stopped rewrites the file (#2825). A `config` writes its
overrides only when it changes them or equals the stored one, so the repeat
does not write them when a save in between changed only other `config` keys,
such as the memory limit. It cannot remove an
override the failed request removed, as the stored config no longer names that
key: delete its line in the Files tab. A `config` that writes overrides first
finishes the steps an interrupted backup restore or plugin change left
(DATABASE.md Section 7, `restore_incomplete`, #5863). The overrides then follow
the restored file, so a tab that still shows the old ones gets `409
config_changed`. When the steps cannot be finished, the answer is 503
`seed_failed` too, or 503 `bedrock_port_range_exhausted` when a restored Geyser
finds no free Bedrock port, and nothing of the edit has changed. A `config` that
changes only other keys, such as the memory limit, does not wait for the steps.
The Settings tab has a toast for each of the two. These statuses hold on both storage
backends: the object backend reports a store that fails to answer as an outage,
and the filesystem backend a transient device or mount fault, such as `EIO` or
a stale network mount. A standing fault of the store's filesystem, such as a
permission error or a full disk, is a 500, since a retry would not clear it.
The API's own temporary directory is not the store: an upload whose file part
fills it while it is spooled answers 507 `insufficient_storage`, on any
multipart upload route, and so does a server import that fills it while it
decompresses the archive's members, before the server is created (#5056), a
creation from a modpack that fills it with the pack or its files (#5459), and a
files upload's extract or a resource-pack upload that fills it before anything is
stored (#5659).

**A lost lifecycle lock.** A route that runs under the server's lifecycle lock
(DATABASE.md Section 7) answers **503 `lifecycle_lock_lost`** when the lock's
database session ended before a write that relied on the lock: it stopped
before that write. Retrying takes the lock afresh. What it wrote before
stopping stands, as after any other failure at that point. A restore that had
already published answers **503 `restore_incomplete`** instead (Section 6.7).
A create or an import whose server already exists, and an update whose row
change has committed, answer 503 `seed_failed`, as for a write that fails
after that commit. A create or import that answers it leaves a server that
cannot start (`creation_incomplete`), and its 503 names that server in a `server_id` member
([AUTH_API.md](../app/AUTH_API.md) Section 2, #4068). Once a create's or
an import's lock is lost, a delete can take it and remove the server before
the creation ends. The request then answers the same 503 without a
`server_id`, and leaves nothing: creating or importing again is the remedy
(#3065, #4416). A loss found only when
the operation releases the lock,
after its last write, changes nothing: the operation answers as it finished.

Server response fields: `id`, `community_id`, `name`, `mc_edition`,
`mc_version`, `server_type`, `config` (full blob),
`memory_limit_mb` (derived from `config['memory_limit_mb']`, null when unset:
the server then runs under `/meta`'s `max_memory_limit_mb` when that is set,
and with no limit otherwise; #4772; a stored value above `max_memory_limit_mb`
is returned as stored while the server runs at the max; #5042),
`cpu_millis` (derived from `config['cpu_millis']`, null when unset),
`game_port`, `slug` (relay hostname prefix, auto-generated at create,
renameable via PATCH), `join_hostname` (`<slug>.<base_domain>` when relay
enabled, else null), `bedrock_address` / `bedrock_port` (Bedrock join address:
non-null only while the deployment's Bedrock gate is on AND the server carries
a Geyser copy that it loads: enabled, with a side other than `client` (#5867) —
see `BEDROCK.md`; the end-to-end
Bedrock join is verified on Paper only, BEDROCK.md Section 1),
`desired_state`, `observed_state`, `observed_at`,
`assigned_worker_id`, `crash_reason` and `crash_detail` (the last crash's
reason and the Worker's detail, both null unless the server is crashed;
DATABASE.md Section 7), `crash_not_restarted` (whether the reconciler leaves
that crash alone, false under a stopped intent; CONFIGURATION.md Section 5.6),
`final_snapshot_refusal` (`busy` / `unavailable`: why the assigned Worker
refused the stop's final snapshot, null otherwise; DATABASE.md Section 7),
`final_snapshot_failure` and `final_snapshot_failed_worker_id` (why the last
stop was released without its final snapshot, or `session_ended` for a stop
still held whose final snapshot keeps meeting the end of its Worker's session,
and the Worker that still holds the working set, both null otherwise;
DATABASE.md Section 7),
`working_set_condition` (the snapshot last refused for the server's working
set: `{reason, affected_count, directories: [{directory, missing}],
truncated}`. With `reason` `working_set_incomplete` the rest is what the data
plane's `422` said, each path and name escaped as the Files tab lists it; with
`working_set_corrupt`, a region check that found corrupt region files, the
other three are null. Null otherwise; DATABASE.md Section 7, STORAGE.md
Sections 4.5 and 8),
`creation_incomplete` (whether the server's create seed or import has yet to
finish: true while it runs, and for good once it failed or was interrupted,
when a start or an export is `409 creation_incomplete`; DATABASE.md Section 7),
`working_set_torn_worker_id` (the Worker that holds the server's world torn,
while a start is `409 working_set_torn` until a platform administrator clears
it; null otherwise; DATABASE.md Section 7, STORAGE.md Section 4.7),
`backup_retention` (the scheduled-backup retention policy; null while
unconfigured),
`has_enabled_backup_schedule` (whether the server has an enabled `backup`
schedule, read from its schedules at the time of the read; #4167).

Server state model: `desired_state` ∈ {running, stopped};
`observed_state` ∈ {starting, running, stopping, stopped, restarting, crashed,
unknown} + `observed_at` + `assigned_worker_id`.
Server types: vanilla / paper / fabric / forge / neoforge.
Execution backend: `container` (the only backend provided).

### 2.4 Versions, ports, fleet, audit, platform

| Method | Path | Notes |
|---|---|---|
| GET | `/versions` | Catalogued server types. |
| GET | `/versions/{type}` | Version list for a type. |
| POST | `/versions/refresh` `[A]` | Invalidate catalog cache (`?server_type=` optional). |
| GET | `/versions/jar-pool/stats` `[A]` · POST `/versions/jar-pool/gc` `[A]` | JAR pool size / garbage collection. |
| GET | `/ports/available?count=` · `/ports/check/{port}` | Free-port discovery / conflict check. |
| GET | `/workers` `[A]` | Fleet list: status, `drained`, capabilities (drivers, max_servers, cpu/mem), assigned_count, heartbeat. `status` is `online`, `draining` or `offline`, and liveness wins: a drained worker that has disconnected or missed its heartbeats reads `offline`. `drained` is the drain flag on its own, true from a drain until it is cleared, also while the worker is offline (#4804). |
| PUT / DELETE | `/workers/{wid}/drain` `[A]` | Set / clear drain. Set MARKS the worker's running servers `desired=stopped` and returns `servers_stopped` (the count marked, not yet stopped); the reconciler then stops each + takes the final snapshot ASYNCHRONOUSLY (on the first reconciler tick once [`reconciler.grace_seconds`](../app/CONFIGURATION.md#56-divergence-reconciler) has elapsed since the drain (or since a later worker report for that server), so 660–720 s after the drain at the stock 660 s grace and 60 s `reconciler.interval_seconds`) and only while the worker stays connected — keep the worker up until convergence. If the worker disconnects first and stays gone, the reconciler releases each server `reconciler.grace_seconds` after the disconnect (the disconnect restarts the wait; after an API restart, no earlier than the API start plus `reconciler.grace_seconds`) without its final snapshot: the snapshot is skipped, not deferred, so a later start on another worker begins from the server's last published snapshot. If the drained worker comes back, is un-drained and is given the server again, the start reuses the scratch that worker kept, when it is at least as new as the store, instead of hydrating. Confirm convergence PER SERVER (each reaching unassigned, at `observed=stopped`, `crashed` for one that crashed, or `unknown` when its worker went away first), NOT by assigned load: drain decrements the load synchronously, so it drops to 0 before any stop runs. An operator stop of such a server skips the wait and stops it at once (`…/{sid}/stop`). Clear only re-enables placement (does not restart them; un-draining before convergence transiently oversubscribes the worker). Drain is persisted: it survives an API restart as well as a worker reconnect, and a drained worker re-registers `draining` until cleared. Set and clear answer `404` for a worker that has not registered with the running API, so a worker that went away before an API restart can no longer be drained; move its servers with a stop and a start instead ([CONFIGURATION.md](../app/CONFIGURATION.md#56-divergence-reconciler) Section 5.6, "A Worker that never reconnects"). A server pinned to the drained worker (`…/{sid}/worker`) is stopped too but starts nowhere else: its start is `409 pinned_worker_unavailable` until the drain is cleared or a platform admin changes the pin (#4096). |
| GET | `/audit` `[A]` | Global audit (`community`, `operation`, `actor`, `since`, `until`, `limit`, `offset`). A `since` or `until` with no UTC instant is `422 validation_error`: one whose offset moves it before year 1 or past year 9999 in UTC, or one with no offset, which is read as the API host's local time, on the first or the last day of that range, as is an `offset` past 2^63-1, PostgreSQL's largest `bigint`, here and on `/communities/{cid}/audit`, `/admin/users`, `/admin/communities` and `…/{sid}/sessions` (#4521). |
| GET | `/communities/{cid}/audit` | Community-scoped audit (same filters minus `community`). |
| GET | `/backups/statistics` `[A]` | Global backup statistics. |
| GET | `/admin/servers/statistics` `[A]` | `{running}`: the number of servers whose `observed_state` is `running`, in every community (#4805). The other six observed states are not counted, whatever the desired state. After an API restart, or for a Worker that is offline, the count reflects what the Workers have reported (Section 2.6). Not audited. |
| GET | `/storage/capacity` `[A]` | The store's free space as last measured (#4151): `{level, probe, total_bytes, free_bytes, measured_at, warn_below_percent, refuse_below_percent}`. `level` is `low` below `refuse_below_percent` free, where scheduled backups are skipped ([`CONFIGURATION.md`](../app/CONFIGURATION.md) Section 5.14), `warn` below `warn_below_percent`, `ok` at or above it, and `unknown` with no probe (`probe` null), before the first reading, or when the last one is more than five minutes old; the figures are then the last reading's, null before there is one. Always 200: it answers from the API's cached reading ([`STORAGE.md`](../app/STORAGE.md) Section 7.5). |
| GET | `/healthz` · `/readyz` | Liveness / readiness (ops-facing, not UI-core). The Prometheus exposition is not on this API — it has its own listener. |
| GET | `/meta` | Deployment facts the Web UI reads before a server exists: `{relay_enabled, bedrock_enabled, default_memory_limit_mb, max_memory_limit_mb}`. Requires authentication. Used by the create wizard to decide whether to surface the game-port control (relay mode auto-allocates), and by the plugins tab to decide whether to show the Bedrock/Geyser discovery hint (`bedrock_enabled` = `relay_enabled` AND the deployment's Bedrock capability flag). |
| GET | `/version` `[A]` | `{version}`: the version the API was built from, its image's `VERSION` build arg. That is the release tag for a release deploy, `git describe --tags --always --long` for a deploy of `main`, which is never a bare tag, and `0.0.0-dev` for an image built without the arg or an API run from source ([`RELEASING.md`](../dev/RELEASING.md) Section 4.1). |

### 2.5 Resource packs

Global resource pack library (not community-scoped) and per-server assignment.

| Method | Path | Notes |
|---|---|---|
| POST | `/resource-packs` | Upload a resource pack (multipart; requires `server:update` through a role in at least one community, where a per-server grant of it does not count, or the platform-admin flag). An object-store outage answers 503 `storage_unavailable`: the file is stored before the pack row is inserted, so no pack was created and the upload is safe to send again (each attempt uses a fresh id). The failed attempt can leave a stored file no pack references — never served, and reclaimed by the resource-pack GC ([`STORAGE.md`](../app/STORAGE.md) Section 4.3). The filename becomes the last segment of the pack's storage key and of its public URL, so one that cannot be that is a 422 `invalid_filename`, refused before the upload is read, and nothing is stored: a name that is blank, carries a control character (C0, DEL or C1), a line or paragraph separator (U+2028, U+2029, #3988), a lone surrogate or a Unicode noncharacter (U+FFFE, U+FFFF and the other 64, #3922), contains `/` or `\`, or is over 255 bytes in UTF-8. Any other Unicode name is accepted, an unassigned code point included. A name not ending `.zip` is a 422 `filename_not_zip`. Packs stored before the filename check keep their names, and list, download and GC as before. The `display_name` is stored stripped; stripped, one that is empty or shows as empty (no character outside Unicode `Cf`, `Zs`, `Zl` and `Zp`, such as a lone U+200B; a format character beside a visible one, as in a ZWJ emoji, stays, #4002), over 200 characters, or carries a control character, a line or paragraph separator or a lone surrogate is a 422 `invalid_display_name`, refused before the upload is read (#3922, #3988). The upload counts toward a limit it shares with `POST …/plugins`, apart from the archive uploads' limit: at most four uploads at a time across the two routes. One past that is a `503` (`upload_busy`), refused after the two names are checked and before the upload is read, with nothing stored; sending it again shortly is the remedy, and the page's message says so (#3917). |
| GET | `/resource-packs` | List all resource packs (authenticated). `can_upload` says whether the caller may upload one, by the rule `POST /resource-packs` enforces; the Resource packs page shows its Upload button only when it is `true`. |
| DELETE | `/resource-packs/{id}` | Delete a resource pack (uploader or platform admin; 409 when still assigned to a server). The pack row is deleted first and the stored file's removal is best-effort, so an object-store outage still answers 204 — the pack is gone and a repeat is a 404 — and leaves an orphaned file that is logged, never served, and reclaimed by the resource-pack GC ([`STORAGE.md`](../app/STORAGE.md) Section 4.3). |
| GET / HEAD | `/resource-packs/{id}/download` | Download (authenticated). The response declares `Cache-Control: no-store`. `HEAD` is the metadata probe: the same gate and the same headers with no body, so a client learns the `Content-Length` without starting a transfer; it never opens the blob nor records a `resource_pack:download` audit event. |
| GET / HEAD | `/public/resource-packs/{id}/{filename}` | Public download (no auth) — the URL Minecraft clients fetch. Validates `filename` matches the stored name. `filename` is the rest of the path, so a name stored with a `/` before the upload refused one matches too, escaped as `%2F` or not (#3922); it is only compared with the stored name, so a path shaped like a traversal names nothing. The two statuses declare different caching policies, because the URL ends in the stored filename and an undeclared policy is decided by the edge's extension heuristic instead: the `200` declares `Cache-Control: public, max-age=3600, immutable` — a pack is immutable and the game client verifies it against `resource-pack-sha1`, so the max-age bounds only how long a deleted pack stays fetchable from a cache — and the `404` declares `Cache-Control: no-store`, since a pack's id and filename are both fixed at creation and a URL that 404s can never later become a `200`. `HEAD` is the metadata probe: this is the unauthenticated URL a resumable-download client probes before a transfer, and it declares a `Content-Length`, so it has a real reason to. The probe answers each status with the `GET`'s headers — the same `Cache-Control` per status — and no body, so an edge does not cache a probe differently from the download; it never opens the blob. |
| POST | `…/{sid}/resource-pack` | Assign a resource pack to a server (`server:update`). Body: `{resource_pack_id, require_resource_pack, resource_pack_prompt}`. A storage failure writing `server.properties` answers 503 `seed_failed`: the assignment is committed before the write, so it stands, and the card shows it. The file may not carry the new pack keys yet; assigning again writes them, and unassigning clears them (#4496). Whatever the file holds, the server's next start launches it with the new pack's keys when the server has an assigned port (#6314). A storage outage while **reading** `server.properties` answers 503 `storage_unavailable`; that read precedes the assignment, so nothing changed. A `server.properties` the pack keys would take over 4 MiB, the most the Worker reads at start, as written or once the server's next start writes its port, RCON and resource-pack settings over it, is a `413` (`file_too_large`), before anything changes, shown as its own toast (#5125). A `server.properties` in which Java 7, 8 or 11 would read the pack keys otherwise than the assign writes them, as written or once the next start writes its port, RCON and resource-pack settings, or would read another platform-managed key otherwise than before, is a `422` (`platform_managed_key`, with the `key` member), before anything changes, shown as its own toast (#5120, #5128). |
| DELETE | `…/{sid}/resource-pack` | Unassign (`server:update`). A storage outage reading or rewriting `server.properties` answers 503 `storage_unavailable`: both precede the removal of the assignment, so it still stands and unassigning again is safe. The file may already have had its pack keys cleared. A `server.properties` over 4 MiB with its pack keys cleared, as written or once the server's next start writes its port and RCON settings over it, is a `413` (`file_too_large`), before anything changes, shown as its own toast (#5125). A file the server reads the same once cleared, as one with no pack key, is left as it is, whatever its size, and the assignment is removed. Whatever the file holds, the server's next start launches it with no pack key when the server has an assigned port (#6349). Written or not, a `server.properties` in which Java 7, 8 or 11 would still read a pack key, as written or once the next start writes its port and RCON settings and drops the pack keys, or would read another platform-managed key otherwise than before, is a `422` (`platform_managed_key`, with the `key` member), before anything changes, shown as its own toast (#5120, #5128). |
| GET | `…/{sid}/resource-pack` | Get the current assignment (`server:read`). |

### 2.6 Real-time (WebSocket)

| Path | Notes |
|---|---|
| `WS /communities/{cid}/servers/{sid}/events?streams=status,log,metrics,notification` | Typed frames `{stream, ts, payload}`. `status`: `{state, detail, reason}` for an observed transition (`reason`: the crash reason the Worker classified — `forge_install_failed` / `forge_install_out_of_memory` / `forge_install_java_incompatible` / `java_incompatible` / `out_of_memory` — or `""`; CONTROL_PLANE.md Section 6), `{desired_state}` for a change of the server's intent, `{assigned_worker_id}` for a placement or release (a release also carries `final_snapshot_refusal: null`), `{final_snapshot_refusal}` for a refusal of a stop's final snapshot recorded or cleared, `{final_snapshot_failure, final_snapshot_failed_worker_id}` for a stop released without its final snapshot, or still held while its final snapshot keeps meeting a session end (both `null` once cleared), `{working_set_condition}` for a snapshot publish refused for the server's working set, or the publish that ends it (`null` once cleared), `{backup_retention}` for a write of the backup retention policy (`null` once cleared), `{creation_incomplete: false}` for the end of the server's creation, `{working_set_torn_worker_id}` for a hold of a server whose world a Worker found damaged set or cleared (`null` once cleared), or `{has_enabled_backup_schedule}` for a write of one of its backup schedules, each carried by the frame of the write that changed it (see below) · `log`: `{line, stream}` · `metrics`: `{cpu_millis, memory_bytes, player_count, player_names}` (`player_names`: the names of the players online as the server's `list` prints them, at most 100 of them, so the list can be shorter than `player_count`; `[]` when nobody is online; `null` when the Worker could not read them, CONTROL_PLANE.md Section 6) · `notification`: an operator notice about a scheduled action, as fields the UI words in its own language: `{kind: "schedule_failed", action, outcome, detail}` for one that failed (`outcome`: `failure`, or `unknown` when it may have run) and `{kind: "schedule_recovered", action, detail}` for the success that ends them, and `{kind: "schedule_skipped", action, detail}` for a backup skipped because the store is low, with the detail `storage low`, sent once until the schedule records another outcome (#4151) (`action`: the schedule's `command` / `start` / `stop` / `restart` / `backup`; `detail`: the API's sanitized cause, English text, `""` when none; 6.13) · `gap`: client fell behind (always delivered) · `snapshot`: `{state, desired_state, assigned_worker_id, crash_reason, crash_detail, crash_not_restarted, final_snapshot_refusal, final_snapshot_failure, final_snapshot_failed_worker_id, working_set_condition, backup_retention, creation_incomplete, working_set_torn_worker_id, has_enabled_backup_schedule}` (see below). |
| `WS /communities/{cid}/events` | Community-wide **status + notification + servers** firehose; frames carry `server_id`. `servers`: `{change}`, `created` or `deleted`: the server the frame names joined or left the community's server set (see below). `snapshot`: `{servers: [{server_id, state, desired_state, assigned_worker_id, crash_reason, crash_detail, crash_not_restarted, final_snapshot_refusal, final_snapshot_failure, final_snapshot_failed_worker_id, working_set_condition, backup_retention, creation_incomplete, working_set_torn_worker_id, has_enabled_backup_schedule}]}` with `server_id: null` (see below). |

Missed frames are never replayed (delivery is best-effort), so a connection
that carries status opens with a **`snapshot`** frame and gets a fresh one
right after a `gap` frame when status frames, or on the community stream
`servers` frames, were dropped since the previous
such check (a gap that dropped only other streams cost no status and is not
followed by one; neither is a gap whose status losses happened while the
previous gap was being delivered, since that gap's snapshot already covers
them): the persisted observed and desired states, the assigned Worker
(`assigned_worker_id`, `null` when none), the last crash (`crash_reason` and
`crash_detail`, both `null` unless the server is crashed, and
`crash_not_restarted`), the final-snapshot refusal
(`final_snapshot_refusal`, `null` when none), the failed final snapshot
(`final_snapshot_failure` and `final_snapshot_failed_worker_id`, both `null` when
none), the working-set condition (`working_set_condition`, `null` when none),
the backup retention policy
(`backup_retention`, `null` when none) and whether the creation has yet to
finish (`creation_incomplete`) and the Worker that holds the world torn
(`working_set_torn_worker_id`, `null` when none) of the stream's scope, read together from each server's row — the server for the per-server stream (only when `status` is among the
subscribed streams), every server of the community for the community stream —
and whether each has an enabled backup schedule
(`has_enabled_backup_schedule`), read from their schedules right after.
Its `ts` is the time the snapshot was read. Its `crash_reason` and `crash_detail`
are the stored `reason` and `detail` of the crashed `status` frame. The live
`detail` of any other state is not stored, so the snapshot has no counterpart
for it. No status frame carries `crash_not_restarted`. A client derives it as
the API does, except that it checks the running intent where it uses the flag:
a crashed frame sets it from the reason, since the crash is then the newest
write to the row, and a `{desired_state}` frame clears it, since an intent
commit is a newer write. Other writes that bump the row's `updated_at`
publish no frame (CONFIGURATION.md Section 5.6), so after one of them a client
keeps the old value until its next read or snapshot. A client applies it like status frames, and
on the community stream it is the complete server set, so a server missing from
the client's list (or absent from the snapshot) means the set changed. A
server deleted before its per-server snapshot can be read closes the socket
with 4404.

Every change of a server's observed state publishes a `status` frame, after
the write that made it commits: a Worker-reported transition, and equally the
states the API records on its own — `unknown` wherever DATABASE.md Section 7
says the API writes it, such as for each server of a Worker whose session drops
(except a crashed one, which keeps its state) and for each in-flight server at
API startup, and the state a lifecycle operation converges from a command's
outcome (CONTROL_PLANE.md
Section 6). Those API-originated frames have an empty `detail` and `reason`. A
write that leaves the state as it was publishes nothing, except the retry of a
Worker report held through a database outage: the attempt it retries may have
committed unanswered, so the retry publishes the frame anyway, at the risk of
a repeat (CONTROL_PLANE.md Section 4.2).

Every change of a server's desired state publishes a `status` frame
`{desired_state}` too, after the write that made it commits: a start, stop or
drain from any session, a start the API reverts after its dispatch failed,
and the reconciler's own starts and stops, which go through the same
operations. The frame carries no `state`: an intent change is not an
observation, and a client keeps the observed state it holds.

Every change of a server's assignment publishes a `status` frame carrying
`assigned_worker_id` too — the Worker's id, or `null` once released — after
the write that made it commits: a start's placement and a failed start's
revert (in the frame of their `desired_state`), the reconciler's placement of a
desired-running server and its undo when the launch never reached the Worker,
and every release of a stopped server: after its final snapshot, on a late
final-snapshot result, and the reconciler's recovery of a stop left holding
its Worker. A release also clears the final-snapshot refusal and changes
nothing else, so its frame is `{assigned_worker_id: null,
final_snapshot_refusal: null}`, except where the same write converges the
observed state (a stop left `stopping`, released as `unknown`). Deleting a
server changes no assignment: the API refuses it while a Worker is assigned.
A write that changes neither the intent nor the assignment (a restart)
publishes nothing. The held retry of a late final-snapshot result is the
exception: it publishes the release even when it finds the server already
released, for the same reason.

Every change of a server's final-snapshot refusal while a stop still holds its
Worker publishes a `status` frame `{final_snapshot_refusal}` too, after the
write that made it commits: `busy` or `unavailable` when that Worker refused
the stop's final snapshot (#4054). A retry left unanswered changes nothing and
publishes nothing (#4111); the refusal is cleared only by the release, whose
frame carries the `null`. The same refusal recorded again publishes nothing,
except from the held retry of a late final-snapshot result, which publishes it
even when it finds it recorded, as it does the release (#4104). So does the
next refused retry after a write of the refusal whose commit failed, since that
commit may have landed unpublished. An API restart in between loses that, and a
reload shows the refusal (#4152).

A stop released without its final snapshot publishes a `status` frame
`{final_snapshot_failure, final_snapshot_failed_worker_id}` too, right after its
release's frame (#3977). A stop still held publishes it once with
`session_ended`, when the API records that its final snapshot keeps meeting a
session end, and its release publishes it again with what the release records,
or with both `null` (#4007). A write of `session_ended` whose commit failed
may have landed unpublished, so the next session end that records it
publishes it even when it finds it recorded. An API restart in between loses
that, and a reload shows the record (#4507). A snapshot of the server that
publishes later clears the record and publishes the frame with both `null`. The next `running`
clears it as well, in the frame of that observed transition. The held retries
publish it even when nothing changes, since the attempt they repeat may have
committed unpublished (#4314): a retried `running` carries both `null`, and the
retry of a late final-snapshot result that finds the server already released
follows the release's frame with the record the server holds.

A snapshot publish the data plane refuses `422 working_set_incomplete` or
`422 working_set_corrupt`, and a periodic snapshot, or a final snapshot
answered in time, that the Worker refuses over corrupt region files,
publish a `status` frame `{working_set_condition}` too, after the write that records the refusal commits (#900). The next publish that commits clears it
and publishes the frame with `null`. The same refusal again, naming the same
files, writes nothing and publishes nothing.

Every write of a server's backup retention policy publishes a `status` frame
`{backup_retention}` too, after the write that made it commits (#4169): the
policy as stored by `PUT …/{sid}/backups/retention`, or `null` from its
`DELETE`. A write that stores the policy the server already holds publishes
it again, which is harmless: status frames are idempotent sets. A write whose
transaction rolls back publishes nothing.

The end of a server's creation publishes a `status` frame
`{creation_incomplete: false}` too, after the write that ends it commits
(#4068). A create or import adds its row with `creation_incomplete` set and
ends, clearing it, once the last write of its working set, and the plugin rows
of an import or a modpack creation, are done. The
row's `servers` frame (below) comes first, so a client that reads the server
list on that frame can find the flag set, and this frame clears it. A creation
that fails or is interrupted publishes nothing and leaves the flag set until
the server is deleted.

A hold of a server whose world a Worker found damaged publishes a `status`
frame `{working_set_torn_worker_id}` too, after the write that sets it
commits, and the platform administrator's clear publishes it with `null`
(#3204). A write that finds the hold already set, or already clear, writes
nothing and publishes nothing.

Every create, update or delete of a server's `backup` schedule publishes a
`status` frame `{has_enabled_backup_schedule}` too, after the write commits
(#4167): whether the server has an enabled backup schedule once it has. The
write holds the server's row until it commits, so two such writes of one
server publish in the order they commit. A write that leaves the value as it
was publishes it again, which is harmless. A write whose transaction rolls
back publishes nothing. A schedule of another action publishes no such frame.
A server is created with no schedule. An import creates the schedules its
archive carries, each one disabled, so an imported server has no enabled one
either. A server's deletion deletes its schedules. The schedule runner's quarantine of a backup schedule it cannot load
disables it without a frame, so a client keeps the old value until its next
read or snapshot.

Every change of a community's server set publishes a `servers` frame on the
community stream, after the write that made it commits (#3308): `{change:
"created"}` for a server created or imported, `{change: "deleted"}` for one
deleted. The frame's `server_id` names the server, and its payload carries
nothing else, so a client applies it by reading the server list again. A
creation or deletion whose transaction rolls back publishes nothing. The
per-server stream carries no `servers` frame. A rename or any other edit of a
server's settings changes no server set and publishes no frame (and the
snapshot carries no name or settings), so another client keeps showing the
old ones until its next read of the list.

A client applies each `status` frame by setting the fields it carries, so
another tab's dashboard offers the actions of the current intent without a
reload (#3428), gates Start and Stop on the current assignment (#3818) and
shows a held server's notice and release by the current refusal (#4057), and
the server's page shows its failed final snapshot (#3977), its
refused snapshots (#900) and the hold of a damaged world (#3204), and
an open Backups or Schedules tab shows the current retention policy and its
keep-all warning (#4169), also as backup schedules are enabled or disabled
elsewhere (#4167), and the dashboard and the server's page show an
unfinished creation, with Start held, until its end (#4068). A frame that
carries only `final_snapshot_refusal`, only the failed final snapshot, only
`working_set_condition`, only `backup_retention`, only `creation_incomplete`, only
`working_set_torn_worker_id` or only `has_enabled_backup_schedule` is one of these, not a malformed frame.

Ordering: the subscription is registered before the snapshot is read, so every
status transition published from then on reaches the subscriber's buffer.
Right before each snapshot read, the status frames (and on the community
stream the `servers` frames) still buffered are
discarded: each was published, hence committed, before the read, so the
snapshot already shows it or a newer state, and delivering one after the
snapshot could only roll the client back. The `metrics` frames still buffered
are discarded with them (#4808): every sample published before the read,
which may include one published after the status write the snapshot shows. A
client clears its samples when a snapshot puts the server at rest, so a
sample from before the stop, delivered after the snapshot, would show the
server's last running numbers. A status frame published after the
discard is delivered after the snapshot, in order; one that raced the read may
repeat what the snapshot showed, which is harmless because status frames are
idempotent sets. It may also be older than the snapshot — published while the
read was in flight, then overtaken by a write the read saw. Two writes of one
server publish in commit order, even when they were made on different database
connections and the later commit returns first (#3307), so the newer write's
frame follows the older one and the client still ends on the newer state.

Auth: browsers pass the access token via `Sec-WebSocket-Protocol` as two
subprotocols `["access_token", "<jwt>"]`; the server echoes `access_token` as
the accepted subprotocol (RFC 6455). The `Authorization: Bearer` header is also
honored for non-browser clients. Close codes mirror REST: 4400 bad `streams`,
4401 unauthenticated, 4403 forbidden, 4404 not found / not a member.
A database read the socket cannot get answered — a transient database error
(refused or lost connection, exhausted pool, server full, starting up or
shutting down), or no answer in time (a frozen database) — is none of those: the
socket is closed with the standard **1013** (Try Again Later) and the API logs
one WARNING line, no traceback. At the handshake the socket is refused with it
before accept, like the denials above, so a browser sees a failed handshake.
The whole handshake, authentication and the gate together, has one 8 s
deadline, re-checked right before accept: a handshake that runs out of time
is refused and never accepted. The deadline is the API's own bound on the
handshake. It is kept below the 10 s open timeout of uvicorn's legacy
`websockets` backend, so the refusal arrives before that backend drops the
connection. The backend the API selects today (websockets-sansio) has no such
server-side open timeout. Mid-stream, with a 10 s bound on each read, the
same applies to the
status snapshot, the community stream's per-server membership lookup and the
re-check below. Any other error is not masked.
Delivery is best-effort; REST keeps working if the socket dies (FR-MON-4).

Re-check: every 60 s mid-stream the server repeats, for the token the socket
was opened with, what REST does on every request, and closes the socket with
the code the handshake would have used:

- It re-authenticates: the token is verified again and its user loaded again,
  so an account deactivated or deleted since the handshake is closed with
  **4401**, as its next REST call would be answered 401. These are all the
  per-request conditions REST has: an access token is not bound to a session,
  so a logout, a revoked session or a password change ends the refresh token
  only, and the access token (and with it the socket) stays valid until it
  expires, on REST and here alike.
- It re-authorizes the user as just loaded: a member removed (4404), a
  permission or grant revoked (4403), a deleted server (4404).
- It is bounded: a re-check that fails on a transient database error, or has
  no answer within 10 s (a frozen database), closes the socket with **1013**
  rather than leaving the stream silent while it waits. The bound limits the
  wait only: the abandoned query's cleanup, and the pooled connection it
  holds, last until the database answers or the connection's transport fails
  — indefinitely, for a database that stays unreachable.

Lifetime: a socket's only credential is the access token it was opened with,
so it lives no longer than that token. At the instant that token
expires the server closes it with **4419** (token expired); nothing is
delivered after that, however busy the stream. 4419 and the mid-stream 4401
name different causes — the token lapsed, or the re-check no longer accepts it
— and share one remedy: the client refreshes its session before reconnecting
(Section 7.1) instead of retrying with the token it has. A session that is
still good gets a fresh token and reconnects; one that is over is signed out.
The two can swap at the boundary: the re-check verifies the token's expiry
too, so one that runs just as the token lapses can win the race against the
expiry timer and close 4401 instead of 4419, which the shared remedy makes
harmless. The remedy differs only for a rejection at the handshake, which a
browser never observes as a close code at all (a close before accept reaches
it as a failed handshake) and retries on the reconnect backoff, asking REST
after repeated failures whether it is being refused (Section 7.1). A
mid-stream 4403 / 4404 has no remedy to retry: the client stops (Section 7.1).
Consequence: a dashboard left open sees its sockets cut and
re-established once per access-token lifetime; the `snapshot` frame on
reconnect is what keeps that seamless.

Note: the data-plane endpoints (`/api/data-plane/...`) are Worker-credential-only
transfer endpoints — not part of the UI surface.

### 2.7 Plugins & mods

Per-server plugin/mod content management (the `#plugins` tab, Section 6.14). All
paths hang off `/communities/{cid}/servers/{sid}`; the whole family is
per-resource gated on the server — `plugin:read` for the reads, `plugin:manage`
for the mutations — and every mutation requires the server **at rest** (409
`server_unsettled` / `server_busy` while it is transitional, Section 6.9). The
family is unsupported on `vanilla` servers (422 `unsupported_server_type`).

| Method | Path | Notes |
|---|---|---|
| GET | `…/{sid}/plugins` | List installed plugins/mods (`plugin:read`). |
| POST | `…/{sid}/plugins` | Install a plugin jar via multipart upload (`plugin:manage`): `display_name` form field + `file`, jar ≤ 512 MiB (413 `file_too_large`). Returns `201`; a duplicate is 409 `plugin_already_exists`. On a Paper server, a jar is 422 `plugin_java_incompatible` when the descriptor Paper reads for the server's Minecraft version names a class compiled for a newer Java than every Java the platform may run that version on ([`../app/ARCHITECTURE.md`](../app/ARCHITECTURE.md) Section 7.3), a class that Java cannot load; nothing is installed, and the body carries the Java the class needs in `required_java` and the newest the server may run on in `server_java`. Up to 1.19.2 Paper reads the `plugin.yml` `main`. From 1.19.4 it reads a `paper-plugin.yml`'s `main`, `bootstrapper` and `loader` in its place when the jar has one, judged by the newest Java of the three. On 1.19.3, whose Paper reads `paper-plugin.yml` only from build 405, the jar is refused only when both readings are too new. A jar that lacks the descriptor read, names no class in it, or whose named classes do not read as class files is not refused by it. A jar filename that cannot name a file is a 422 `invalid_filename`, refused before the upload is read, under the file upload's rule (Section 2.3, #3922) with a tighter bound: at most 246 bytes in UTF-8, so that the name a disabled plugin's file carries, `<name>.disabled`, stays within 255 bytes (#3988). The `display_name` is stored stripped, under the resource-pack upload's rule (#3957): stripped, one that is empty or shows as empty (#4002), over 200 characters, or carries a control character, a line or paragraph separator or a lone surrogate is a 422 `invalid_display_name`, also refused before the upload is read. The filename is checked first. The Web UI sends the file's name less `.jar` as the display name, so its toast for `invalid_display_name` asks for a file renamed to 1–200 characters before `.jar`. The install counts toward a limit it shares with `POST /resource-packs`, apart from the archive uploads' limit: at most four uploads at a time across the two routes. One past that is a `503` (`upload_busy`), refused after the two names are checked and before the upload is read, with nothing installed; sending it again shortly is the remedy, and the Plugins tab's message says so rather than naming the server agent (#3917). |
| GET | `…/{sid}/plugins/updates` | Batch-check every installed catalog plugin for a newer catalog version (`plugin:read`). The Modrinth plugins are looked up by their files' SHA-512, 100 to a Modrinth request; a failure of such a request is 502 `catalog_upstream_failed` (#4773, #4860). A plugin that lookup does not answer (a GeyserMC plugin, one with no recorded SHA-512, a file Modrinth no longer lists, or a file Modrinth knows whose project has no version for the server's loader and game version) is checked on its own. An upstream failure there, or a project the catalog does not find (#4859), shows that plugin with no update. |
| GET | `…/{sid}/plugins/validate` | Phase-B dependency/compatibility checklist — missing deps, unsatisfied version ranges, conflicts, MC-version mismatch (`plugin:read`). Read-only; never mutates the set. An enabled plugin's dependency that only disabled plugins provide is a missing dep with `disabled: true`, since a disabled plugin's jar is not loaded (#4744). For the same reason the range of an enabled plugin's dependency is not met by a disabled copy (#5620). A disabled plugin's own dependencies are judged against every plugin, enabled or not. A dependency has to be met wherever its plugin loads. A plugin with side `client` has no jar on the server (#5456), and one with side `server` is not in the client modpack (#5635), so neither counts there, and the dep is missing with `disabled: false`. Where a jar's own `environment` excludes it, whatever its side is set to, it does not load: only its own mod id counts, and what it nests, declares, requires or breaks does not (#5636). A `both` plugin loads in both places. A loader loads one copy of a mod, so when each requirer is met by some copy, but no one copy meets all the enabled ones that load in one place, the server or a player's machine, each requirer that some copy does not meet is in `version_unsatisfied` with `exclusive_ranges` set (#5576). Two plugins conflict only where both load: on the server, or on a player's machine, where a `client` and a `both` plugin load. A disabled plugin loads nowhere, so it neither causes a conflict nor hides one (#5577). A `breaks` is a conflict when every copy of the mod that meets the requirements on it is in the range, or in that of another `breaks` (#5621). A mod that is only nested in jars and that no plugin requires, by its id or an alias, causes none, since the loader leaves it out (#5737). The checklist makes no catalog request, so a catalog dependency that a plugin matches only by a slug no plugin on the server stored is a missing dep with `disabled: false`, the plugin enabled or not (Section 6.14, #4915). |
| POST | `…/{sid}/plugins/resolve` | Plan dependency auto-resolution: the transitive closure of required deps, each classified satisfied / needs-enable / needs-server-side / needs-client-side / needs-other-version / needs-import / unresolvable / depth-exceeded / blocked (`plugin:read`). Read-only — nothing is downloaded or installed. A missing dep at depth 10 or deeper is `depth_exceeded`: it is reported rather than looked up. A dep that an enabled plugin or an import requires and that only disabled plugins provide, or provide in the range (#5620), is `needs_enable`, with those plugins' display names in `disabled_providers`: the user enables one, or, when the server and players' machines each need another copy, one for each (#5746), and the apply imports nothing for it (#4744). A plugin that would leave a `breaks` met once enabled is named only when there is no other. As in the checklist, a dep has to be met wherever its requirer loads. It is `needs_server_side` when it is unmet on the server and a `client` plugin is a copy of the mod the plan would import, or provides the dep and the catalog has nothing to import (#5456). Those plugins' display names are in `client_providers`: the user sets the side of one to `both`, and the apply imports nothing for it. `needs_client_side`, with `server_providers`, is the same for a dep unmet on players' machines and a `server` plugin (#5635). A `client` plugin that only nests the dep in its jar does not stop the import. The plan knows a copy by its Modrinth project, or by a mod id equal to the dep's id or the project's slug: beside a `client` jar uploaded by hand under another mod id it still plans the import, and the apply lists it in `failed` (#4742). A dep the catalog has in range, but of which every installed copy is at a version outside it, is `needs_other_version`, with the copies' display names in `out_of_range_providers`: the user updates or replaces one, and the apply imports nothing for it (#5492). A plugin that holds the dep (`aliases`, [`../app/DATABASE.md`](../app/DATABASE.md) Section 7) at a version outside the range counts as such a copy: the loader loads no separate copy beside it (#5619). When the project is installed and its jar does not provide the dep, importing it again would not help, and the dep is `unresolvable`. When several plugins require the dep, the enabled ones decide: a proposed fix meets every range of those that load in one place, the server or a player's machine, also a range that an installed plugin meets already (#5576), a Modrinth project is planned at one version for all the deps on it, and a dep whose ranges each have a version or a `client` plugin in them, but no one copy in all of them, is one `unresolvable` entry with all of them and `exclusive_ranges` set, since a loader loads one copy of a mod (#5564). A catalog dep on the same project then gets no import and no move either, and an entry of its own with the same ranges (#5576). A range that nothing can meet, no version in the catalog and no installed plugin, does not hold back the others, whether their fix is an import or a change to an installed plugin: it is an `unresolvable` entry of its own, with that range, beside the entry for the rest. When the installed plugins already meet the rest, it is the only entry. Several ranges are joined with `&` in `required_range` (#5543). Of the requirers, a disabled one's range counts only when no enabled plugin requires the dep in a range that can be met. A catalog dep that a plugin matches only by a slug no plugin on the server stored is found only when Resolve's catalog lookup returns its project with a version for the server; when the lookup fails or returns none, the dep is `unresolvable`, the plugin enabled or not (Section 6.14, #4915). Each entry's `kind` is `manifest` (its `dep_identifier` is a mod id a jar declares) or `catalog` (a Modrinth project id): a manifest and a catalog dependency with one id are two entries, each planned by its own rule (#5019). A `blocked` entry is `conflicting` when the mod it would add, or each plugin it names once changed, conflicts with a plugin present or being added (#5621); one that is blocked only because the blocked imports that require it will not be installed is not (#1304, #5028). |
| POST | `…/{sid}/plugins/resolve/apply` | Apply that plan: install each non-blocked needs-import dep from the catalog, then re-plan (`plugin:manage`). Per-dep install failures are isolated in `failed`, among them a dep whose jar's name holds something the catalog install refuses as in the way, which is left as it was (#4684), and a dep whose jar declares as its own id a mod id a plugin on the server already has, which the apply does not install as a second copy (#4742), and a dep whose jar needs a newer Java than the server may run on (the upload's `plugin_java_incompatible`). A dep of a plugin on the server is installed with side `both` even when Modrinth marks its project as unsupported on servers, and so is a dep of a plugin that players load when Modrinth marks it as unsupported on clients (#5635), and even when the jar itself is for clients only: Fabric Loader does not load such a jar on a server, but it does not start without a jar that a mod needs. A dep that only a failed one requires is not installed either, and is not in `failed`. A content directory that is a regular file is in the way of every jar written there, so it ends the apply with 409 `destination_exists` instead, and a storage outage ends it with 503 `storage_unavailable` (see **Storage outages** below). |
| GET | `…/{sid}/plugins/{pid}` | Read one installed plugin by id (`plugin:read`). |
| DELETE | `…/{sid}/plugins/{pid}` | Remove an installed plugin (`plugin:manage`). Returns `204`; a storage outage is 503 `storage_unavailable` (see **Storage outages** below). |
| GET | `…/{sid}/plugins/{pid}/updates` | Check a single plugin for a newer catalog version (`plugin:read`). A project the catalog does not find answers `200` with `latest_version: null`, the plugin with no update, as in the batch check (#5058). |
| POST | `…/{sid}/plugins/{pid}/update` | Update a plugin to a specific catalog `version_id` (`plugin:manage`); missing project 404 `catalog_project_not_found`, checksum drift 502 `checksum_mismatch`, and a jar that needs a newer Java than the server may run on the upload's 422 `plugin_java_incompatible`, the plugin left as it was. The new version's file name is taken as the catalog install takes it, and an over-long one is the same 422 `invalid_filename` (#3957, #3988). |
| GET | `…/{sid}/plugins/{pid}/dependencies` | List a Modrinth-sourced plugin's declared dependencies, each flagged installed/missing (`plugin:read`). |
| POST | `…/{sid}/plugins/{pid}/enable` · `/disable` | Toggle a plugin on/off (`plugin:manage`). A jar missing from the cache when the working set needs it is 409 `plugin_jar_missing` over the committed toggle (see **Missing jars** below). |
| POST | `…/{sid}/plugins/{pid}/side` | Override a mod's side — `both` / `server` / `client` (`plugin:manage`); re-materializes the working set. Invalid side is 422 `invalid_side`; a jar missing from the cache when the working set needs it is 409 `plugin_jar_missing` over the committed side (see **Missing jars** below). |
| GET | `…/{sid}/client-mods` | List the server's enabled client-relevant plugins (side `client` / `both`; `plugin:read`). |
| GET / HEAD | `…/{sid}/client-mods/download` | Download those client mods bundled as `mods.zip` (`plugin:read`). The response declares `Cache-Control: no-store` — a per-server body gated by `plugin:read` must never be served from a shared cache. `HEAD` is the metadata probe: the same gate and headers with no body, and it neither builds the zip nor pulls a jar; the zip is streamed with no `Content-Length` (assembled on the fly from a variable jar set), so the probe learns existence rather than size. The `GET` looks for every jar before the response headers: a jar missing from the content-addressed cache, or a mod whose row names none, answers 409 `plugin_jar_missing` (see **Missing jars** below) and a cache outage 503 `storage_unavailable` (see **Storage outages** below). While the server owes the steps of a backup restore or a plugin change (DATABASE.md Section 7, `restore_incomplete` and `previous`), its rows can still name the mods from before it: the `GET` and the `HEAD` answer 503 `seed_failed` and do not run the steps, which a start or a repeat of the restore runs (#6375). A jar that goes missing or unreachable later closes the connection before the zip's final chunk, so the client sees an incomplete transfer; the Plugins tab then shows its generic error toast and saves no file (#3321). |
| GET / HEAD | `…/{sid}/client-mods/mrpack` | Download the same client mods as a Modrinth modpack, `<server name>.mrpack` (`plugin:read`, #4990): `Content-Type: application/x-modrinth-modpack+zip`, a `Content-Disposition` built from the server's name as the server export builds it, `Cache-Control: no-store`, and no `Content-Length`. Fabric and Forge only; a Paper, NeoForge or vanilla server is 422 `unsupported_server_type`. The pack's `modrinth.index.json` names the server, its Minecraft version, and the loader build (`fabric-loader` or `forge`) that its next start would run, which each download resolves from the version catalog. The mods' recorded SHA-512s are looked up on Modrinth, 100 to a Modrinth request. A mod Modrinth hosts at an HTTPS `cdn.modrinth.com` URL, the one host a modpack creation downloads from (#4987), is listed in `files` with both hashes, that URL, its size and an `env`: required on client and server for side `both`, unsupported on a server for side `client`. Every other mod is embedded in the pack, under `overrides/mods/` for side `both` and `client-overrides/mods/` for side `client`. That includes a mod with no recorded SHA-512, and one whose file in the lookup answer has a size of 0 or no `size` field, or no SHA-1. Each jar, listed or embedded, has the name `mods.zip` gives it, and the index is the pack's last member. The `GET` begins the pack before the response headers, so these answer a status and no pack: a failed Modrinth lookup, or one whose answer is malformed, such as a file size that is not a non-negative integer (#5098), 502 `catalog_upstream_failed`, a loader the version catalog cannot resolve 503 `catalog_unavailable`, an embedded jar missing from the cache 409 `plugin_jar_missing`, and a cache outage 503 `storage_unavailable`. While the server owes the steps of a backup restore or a plugin change, the `GET` and the `HEAD` answer 503 `seed_failed`, as for `mods.zip` (#6375). An embedded jar that goes missing or unreachable later ends the transfer incomplete, as for `mods.zip`. `HEAD` answers with the same gate and headers and no body; it resolves no loader, looks nothing up and opens no jar. Neither is audited, as for `mods.zip`. |
| GET | `…/{sid}/catalog/search` | Search the Modrinth catalog with auto-applied server facets (`plugin:read`): `q` query (at most 256 characters) + `limit` (1–100, default 20) / `offset` paging; a value outside these is a `422` (`validation_error`) before Modrinth is asked (#5089). Catalog upstream failure is 502 `catalog_upstream_failed`. |
| GET | `…/{sid}/catalog/projects/{id_or_slug}` | Fetch a catalog project's detail + its server-compatible versions (`plugin:read`). `id_or_slug` is 1 to 64 characters, or a `422` (`validation_error`) before Modrinth is asked (#5089). An unknown project is 404 `catalog_project_not_found`, catalog upstream failure 502 `catalog_upstream_failed`. |
| POST | `…/{sid}/catalog/install` | Install a plugin/mod from the catalog by `project_id` + `version_id` (`plugin:manage`). Returns `201`; a jar that needs a newer Java than the server may run on is the upload's 422 `plugin_java_incompatible`; a missing project is 404 `catalog_project_not_found`, checksum drift 502 `checksum_mismatch`, and a duplicate 409 `plugin_already_exists`: the same file name, or any version of a project the server already has from the catalog, except against a row kept from before #4738 (below). `project_id` may be the project's id or its slug, 1 to 64 characters, or a `422` (`validation_error`) before Modrinth is asked (#5089); the row records the canonical id, so the two name one project (#4738). A row from an install by slug made before #4738 holds the slug: an install that names that slug is refused against it, but one that names the project's canonical id still passes and adds a second row, as before the fix. The catalog's file name is installed as its basename, with each character the upload rule refuses (a control character, a line or paragraph separator, a lone surrogate or a Unicode noncharacter) replaced by `_`. A name the plugin upload's rule still refuses after that, one over 246 bytes in UTF-8, is a 422 `invalid_filename`, with nothing downloaded or written (#3957, #3988); the Plugins tab's toast for it names the catalog's file, which the user cannot rename, rather than asking for a renamed upload. The project's title becomes the display name, which the user did not type, so one the display-name rule refuses is made to fit it rather than refused (#3988): it is stripped, each character the rule refuses is replaced by `_`, it is cut to 200 characters, and a blank one, or one that shows as empty (#4002), gives way to the file's name less `.jar`. Each dependency project's title, which labels the dependency, is fitted the same way; one with nothing left to show is stored as no title, and the label falls back to the project's slug, then its id (#4002). |

**An interrupted restore or plugin change** (#5850). Install, catalog install,
update, enable, disable, side, remove and `…/plugins/resolve/apply` first finish
the steps that an interrupted backup restore or plugin change left on the
server, as a start does ([`DATABASE.md`](../app/DATABASE.md) Section 7). When
they cannot, they answer `503 seed_failed`, or
`503 bedrock_port_range_exhausted` when a restored Geyser finds no free Bedrock
port, and `409 server_busy` while another operation holds the server. Nothing
else was changed then. With the Bedrock gate on, an enable or a side change that
makes the server load a Geyser allocates its Bedrock port, as an install does
(#5867). It answers the same 503 when none is free, or `409 bedrock_port_taken`
when a concurrent allocation took it, and the plugin stays as it was. The Plugins tab's message for `seed_failed` says that an
earlier restore or change was interrupted and could not be finished. A finished
restore can replace the plugins that the page lists, so a request for one that
is gone is `404 not_found`, and the tab reads its list again.

**Storage outages.** A plugin's jar is first resolved through the
content-addressed jar cache, then recorded, then written into the working set.
An outage of the cache answers **503 `storage_unavailable`** on the routes that
reach it before anything is recorded — `POST …/plugins`,
`POST …/catalog/install` and `POST …/plugins/{pid}/update` — and on
`GET …/client-mods/download` and `GET …/client-mods/mrpack`, which begin their
streams before the response headers (an outage on a later jar ends the
transfer incomplete). Nothing was
installed or changed, so the request is safe to send again. An outage that
strikes the working-set step **after** the plugin was recorded is the same 503
on install, catalog install, update, enable, disable and side (#3317). They
read the working set back (#4231): when the jar's write, rename or delete
landed despite the outage, the change stands and the route answers as on
success. Otherwise, or when the read-back fails too, they take the record back
(#4001), so the plugin list shows the state from before the request, and the
request is safe to send again. An update removes its old jar after that, and
an outage there takes the record back to the old version too, with the new jar
left beside the old one until a repeat writes it again and removes the old one
(#4472). Remove deletes the jar before the record and reads that delete back
the same way: when the read-back finds the jar gone the removal finishes with
`204`, and otherwise it answers the 503 with the plugin still listed and its
jar in place, unless the delete landed and the read-back failed too, which
leaves the jar already gone; a repeat finishes the removal.
`POST …/plugins/resolve/apply` stops at an outage with the 503: each dep it
installed before then stays installed, and a repeat plans again and installs
the rest. The Plugins tab's message for this 503 asks the user to try again
shortly without claiming that nothing changed, and the tab refetches its list
when the resolve dialog reports an error, so the deps an interrupted apply
installed show. A path the store refuses on that step is a
`422` naming the store's reason (`invalid_path`, `name_too_long`) on these six
routes, with nothing changed (#4001). On either backend, a content directory that
is a regular file is a `409 destination_exists`, as on the file routes, on these
six and on `POST …/plugins/resolve/apply`, with the refused jar's row and file as
they were (#4233, #4318). On either backend, anything at the name enable or
disable moves the jar to, a directory (#4351), another file or a symlink on the
fs backend that stays inside the server's files, dangling or not (#4680), is the
same `409 destination_exists`, with the row and the working set as they were,
unless it is a file that holds the jar the row records or the same bytes as the
file being moved. That is the copy a move stopped between the object backend's
copy and its delete leaves, and the move goes on over it. A copy left before the
plugin was updated under the same name matches neither, nor does one beside a
row that records no hash when the file to move is missing from the working set,
and either refuses the move. The same entries at the name a side change, an
install or a catalog install writes the jar to, or an update to a new file name
writes the new version to, are the same `409 destination_exists`, with the rows
and the working set as they were (#4684), unless it is a file that holds the jar
being written: the one the row records for a side change, the new one for an
install or an update. An install whose write landed but was taken back, as its
read-back failed too, leaves that copy, and the repeat goes on over it. An
update that keeps the plugin's file name writes the new version over the
plugin's own jar, so it replaces any file at that name, whatever it holds, but a
directory there, or a symlink on the fs backend that stays inside the server's
files, is the same `409 destination_exists`, with the row and the working set
as they were (#4679). Enable,
disable and side change check that name after recording the change, and an
outage on the check moves nothing, so they read it back by checking the name
again: an entry the check refuses as in the way is the same `409
destination_exists`, with the record taken back, rather than the 503 (#4699). Enable, disable and side change ask the
member-name rule of the name they move or write the jar to as well, so a name it
refuses is the same `422` with the rule's reason (`path_too_deep`,
`name_too_long` or `path_too_long`) on either storage backend (#4008).

**Missing jars.** A plugin row can outlive its jar in the content-addressed
cache (a garbage-collection race or an external deletion). Wherever a route
needs that jar it answers **409 `plugin_jar_missing`**: the client-mods
downloads, `mods.zip` and the `.mrpack` (for any jar each reads from the
cache, before the headers — nothing changes; a `plugins` member lists every
plugin whose jar is missing, as `{id, display_name}`, #5836), and enable /
disable / side when the working set has no file for the plugin and has to be
rebuilt from the cache. A side change to `client` keeps a copy of the jar: it
stores the jar in the cache before the row changes, unless the cache already
holds the blob the row names whole (read to its end, its bytes hash to the
row's SHA-256), and after the commit, before it removes the file, it checks the
same way that the cache still holds the jar and stores it again if not. A store that cannot take it is a `503` with nothing changed. So is a cached
jar whose read fails part-way, as an outage is, until the jar is written to the
cache again, as an upload of it does. Only
a garbage-collection pass that judged the cached jar before the change stored
it, and deletes it after the change's check, can still take the last copy. An
upload, a catalog install, an update and the import of an export write each jar
to the cache even when the cache already holds it, which restarts its age for
garbage collection, so a pass that runs between that write and the commit of the
plugin's row keeps the jar. They do not check the cache again after the commit,
so a pass that judged the cached jar before the write, and deletes it after, can
still take it. The import of an export stores the
archive's jars in this deployment's cache. Enable, disable and side commit the
new state first, so it stands:
the plugin list shows it, the working set holds no file for the plugin, and
repeating the request is a no-op. The committed change is audited as the
operation's success, and the tab refetches its list after the 409 so the row
shows that state. Removing the plugin and installing it again
(upload or catalog install) restores its jar.

The `…/{sid}/catalog/*` rows are a separate route family (`catalog.py`) —
the Modrinth browse/install that backs the same `#plugins` tab — folded in here
because they share the `plugin:*` gate and the at-rest / vanilla constraints
above.

## 3. Personas and capability scoping

| Persona | Sees | Typical UI surface |
|---|---|---|
| Community member | Only their communities; actions filtered by role permissions ∪ grants | Servers list, server detail (capabilities vary per permission) |
| Community owner | Everything in their community | + Members, Roles, Grants, Groups, Audit, Community settings |
| Platform administrator | All communities + platform area | + Admin area: Users, Communities provisioning, Workers, Version catalog/JAR pool, Global audit & backup stats |
| Unauthenticated | Login / Register only | — |

The UI derives capabilities from `GET /users/me` (admin flag) +
`GET /communities/{cid}/me/permissions` (the caller's effective set),
**and still treats any 403/404 as the authority** (FR-AUTHZ-6: server-side
enforcement is the truth; client scoping is convenience). The effective set is
fetched on community switch, and again as 7.3 says.

## 4. UI feature list

Grouped; each maps 1:1 to the endpoints in Section 2.

**Auth & account** — login, register, logout, token refresh (transparent),
profile edit, password change, account deletion.

**Community workspace** — community switcher; dashboard with live server
tiles (community WS); community rename/delete.

**Server operations** — create (wizard: type/version → config/EULA),
import ZIP, create from a Modrinth modpack, export ZIP,
start/stop/force-stop/restart, delete,
live status via WS, RCON console with command history, live log
viewer (follow/pause/filter), metrics strip (CPU/mem/players), online
players' names.

**File management** — directory browser, text-file editor (base64 transport),
upload, ZIP extract (a `.zip` file's "Extract here"), download, rename,
delete, mkdir, search, per-file version history + rollback.

**Backups** — on-demand create, list w/ statistics, download, upload,
restore (stopped-only, guarded confirm), delete.

**Schedules** — per-server scheduled actions (command/start/stop/restart/
backup) on a cron or interval cadence with timezone; enable/disable, run
history, pre-action player warnings for stop/restart, failure toasts via the
NOTIFICATION stream.

**Player groups** — op/whitelist groups, player add/remove, attach/detach
to servers, per-server attached-group view.

**Resource packs** — global pack library page (list, upload, download,
delete), per-server assign/change/remove on the Settings tab.

**Plugins & mods** — per-server Plugins/Mods tab, hidden for vanilla:
installed list, local jar upload, Modrinth catalog search/install, update
checks + update, enable/disable, remove, a mod's server/client side,
dependency checklist + auto-resolve, client mods download (ZIP / `.mrpack`).

**Membership & access** — members list/add/remove, member role changes,
role editor over the 35-code catalog, per-server grants editor.

**Audit** — community audit log w/ filters; global audit (admin).

**Platform admin** — user management (list/deactivate/reactivate/delete/
admin-flag), community provisioning, worker fleet view + drain/undrain,
version catalog refresh, JAR pool stats/GC, global backup statistics.

**Utilities** — port availability picker in server create/edit.

## 5. Screen map

```
/login                    Login (→ /register)
/register                 Self-service registration

(authenticated shell: top bar = community switcher · user menu;
 left nav = community scope; admin area is a separate nav group)

/communities/:cid                      Dashboard (server tiles, live status)
/communities/:cid/servers/new         Server create wizard
/communities/:cid/servers/:sid        Server detail
   #overview   status / controls / metrics / live log tail
   #console    RCON console + full log stream
   #files      file browser / editor / history
   #backups    backups + statistics
   #schedules  scheduled actions + run history
   #plugins    installed plugins/mods + Modrinth catalog (hidden for vanilla)
   #players    attached op/whitelist groups
   #settings   name / config / port / export / danger zone
/communities/:cid/settings            Community settings
   #members    members + role assignment
   #roles      role editor
   #grants     per-server grants
   #groups     player groups (community-wide)
   #audit      community audit log
   #general    rename / delete
/account                              Profile / password / delete
/resource-packs                       Resource pack library (list / upload / download / delete)

/admin                                Platform overview (workers summary, global stats)
/admin/users                          User management
/admin/communities                    Provision / list communities
/admin/workers                        Fleet (capabilities, load, heartbeat, drain)
/admin/versions                       Catalog + JAR pool
/admin/audit                          Global audit log
```

Navigation model: **community is the primary scope** (switcher in the top
bar, like an org switcher). Admin pages appear only for platform admins. The
community nav lists Create server only for a member with `server:create`
(7.3, #5999). A Shared resources group, between the community nav and the
admin group, links the Resource packs page (6.15) for every signed-in user.

Page titles: each page names itself in the browser tab as
`<page>[ · <tab>][ · <community>] — MC Dashboard`, the most specific part
first, because a narrow tab cuts off the end (`survival · Console · Example —
MC Dashboard`).
- `<page>` is the text of the page's `<h1>`, so on a server's page the server's
  name. Community settings, whose `<h1>` is the community's name, uses its nav
  label, and the sign-in and register pages, whose `<h1>` is the hidden app
  name, use the label of their submit button.
- `<tab>` names the open tab only when it is not the page's default one.
- `<community>` names the community of a `/communities/:cid` page.
- A part still loading is left out, so the shortest title is `MC Dashboard`. No
  title shows an id. A server or community that is not found, and the admin
  area for a user who is not a platform administrator, take their notice as
  `<page>` with no other part, as in `Server not found — MC Dashboard`.
- The parts come from the dictionary or from loaded data, so a language switch
  changes the title (Section 7.5). The static title in `index.html` is
  `MC Dashboard`, for the moment before the script runs.

## 6. Screen specs

### 6.1 Login / Register
- Login: username + password → keep the access token in memory, the refresh
  token in its httpOnly cookie (7.1); on 401 show inline error
  (brute-force lockout surfaces as a generic failure — do not leak detail).
- Register: username / email / password. The client refuses a password that
  holds the username or email (FR-AUTH-4); the server remains authoritative.
  The minimum length depends on the configured policy, which no route reports,
  so the page does not check it: the API's `too_short` does (#5706). The hint,
  like the Account page's and the Create user dialog's, says that 16
  characters is long enough, which holds for every preset
  ([SECURITY.md](../app/SECURITY.md) Section 1). An empty field, or a username
  or email the API trims to nothing, is an inline error before anything is
  sent (#4517).
  A closed registration (403) and the per-address cap (429) each have a message
  of their own, since trying again at once cannot help (#5707).

### 6.2 Dashboard (community home)
- Grid of server cards: name, type/version badge, observed state pill
  (color-coded: running=green, starting/stopping/restarting=amber,
  crashed=red, stopped=gray, unknown=striped), game port, assigned worker.
  Under the name, a server with a `motd` override shows it formatted, its
  first two lines as the Minecraft server list shows them (6.9). The card
  reads it from the server's `config` in the list response, so a `motd`
  changed only in `server.properties` (the Files tab) is not shown.
- Live updates over `WS /communities/{cid}/events` (status stream, and the
  `servers` frames of a server created or deleted elsewhere); on WS
  loss fall back to 10s polling of `GET …/servers` with a "live degraded"
  indicator.
- Quick actions on each server, in the cards and in the table: one labelled
  button, plus a "More actions" (`⋯`) menu button when more applies. The
  actions are the lifecycle actions the server page's header shows for the
  server (6.4), among those the user may use (7.3): an action that does not
  apply is not drawn. The first, in the order Start, Stop, Restart, is the
  button, and the rest are the menu's; with nothing left for the menu there is
  no menu button, and with no action at all the server shows none. So a
  stopped server shows Start (labelled Restart when it crashed), a running one
  Stop with Restart in the menu, and a starting or restarting one, or one
  crashed under a running intent, Stop alone. A server whose start is held
  (stopping, stopped but not yet released, or whose creation has not finished)
  shows Start disabled with its reason, and what else applies in the menu: Stop
  while a Worker is still assigned and the server reads no transitional state
  (6.4). Two controls never share a label.
  - Each control's accessible name holds its action and the server's name
    ("Stop survival", "More actions for survival"). The disabled Start stays
    focusable, and its reason is its accessible description and its tooltip.
  - The menu is the server page's Stop menu pattern (6.4): Tab reaches the
    button, then the menu button; Enter, Space or ArrowDown opens the menu on
    its first item, and Escape closes it onto the menu button. After an action
    the focus stays on a control of the same row: the button keeps it when it
    turns from Start into Stop, stays while its request is in flight, and
    takes it when the menu button goes. When the button goes too, as for a
    user who may only stop a server that is now stopping, the server's name
    takes it.
  - The button drops an activation within 500 ms of the row's last action,
    from the button or from its menu. So a double click or a second Enter on
    Start sends one start, and no stop once the button has turned into Stop,
    and a quick Enter after Restart from the menu, which hands the focus to
    Stop, sends no stop. The rest of a double or triple click on a menu item
    is dropped, since the closed menu no longer covers what lay under it, as
    the button of the row below; the next click that starts a new count gets
    through.
  - Several rows can fail at once, so each action's toast names its server
    (7.4).
- Empty state → CTA to the create wizard, for a member with `server:create`.
  A member without it sees no CTA, and a hint that servers appear once someone
  with permission to create them adds one (#5999).
- A member without `server:read`, whom the API refuses the list (403), sees
  "You do not have permission to view this community's servers." in its place
  (#5469).

### 6.3 Server create wizard
1. **Type & version** — type cards from `GET /versions`; version dropdown
   from `GET /versions/{type}` (latest preselected).
2. **Config & EULA** — name, game port (direct-mode only: auto-suggest from
   `GET /ports/available`, validate via `GET /ports/check/{port}` on blur),
   optional `server.properties` overrides (key editor, with the MOTD editor
   for the `motd` row and an "Add MOTD" button, 6.9), EULA checkbox
   (required to start later; create allows deferred acceptance — surfaced as
   a warning). A name over 100 characters shows an inline error and holds
   Create, here and on the import form: the client counts code points once
   trimmed, as the API does, so an emoji counts once (#3915). Both forms also
   hold Create for a name the API refuses as blank: one that, trimmed as the
   API trims it, has no character outside Unicode `Cf`, `Zs`, `Zl` and `Zp`
   (#4002, #4511).
3. Create → navigate to server detail. Alternative path: "Import ZIP" tab on
   step 1 → upload form (`POST …/servers/import`). The form asks what the
   archive is: "An export from this system", the default, or "A server folder
   or world from elsewhere" (#4988). An import of an export carries the
   archive's files and plugin rows, and the source server's `config` settings,
   backup retention policy and schedules, not its resource-pack assignment
   ([`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 11 lists what it leaves
   behind). The tab explains the source chosen in one lead under the source
   choice and a list of at most three facts under the lead; every other fact
   sits in a hint under the field it concerns (#5966).
   For an export the lead says to upload a ZIP exported from another instance
   and that its files, settings, backup retention and EULA acceptance carry
   over. The list says that its schedules come over turned off, to be turned
   on in the Schedules tab, and that a setting this deployment does not
   allow, such as a memory limit over its maximum, takes the deployment's
   default (#4988); an export made without `schedule:read` carries no
   schedules. The name field's hint says the name typed replaces the
   export's, and the file picker's names the limits: 8 GiB, and fewer than
   10,000 files. For an archive from elsewhere the
   form shows the create wizard's type cards and version select, each led by
   "Detect from the archive", which is where both start: the type cards by a
   card of that name, and a chosen type's version select by an option of it.
   The request sends a type or version picked as `server_type` or
   `mc_version`, and one left to detect not at all, so the API detects it
   (#4988); an export's sends neither. Its lead names the two layouts, a
   server folder holding `server.properties` and a world holding `level.dat`,
   at the ZIP's top or in its one top-level folder. Its list says a world goes
   under `world/`, the folder's files carry over, `eula.txt` included, and the
   jars of `mods/` or `plugins/` are listed in the content tab the server page
   shows for the type picked (6.14): Mods for Fabric, Forge and NeoForge,
   Plugins for Paper. While the type is left to detect, that item names both
   tabs; for vanilla, whose page has neither, the list leaves it out (#6090).
   A hint under
   the type and version pickers says the type is detected from the folder's
   files (Forge, Fabric, Paper or vanilla) and the version from the world's
   `level.dat`, and to choose there when either is not detected or should be
   another. The file picker's hint names the limits: 8 GiB of files, 10,000
   entries, folders included, and 512 MiB a jar in `mods/` or `plugins/`. The
   tab's own texts stay within 200 characters in English and 120 in Japanese
   before an import is sent, and its own messages within 240 and 140 after
   (#5966). A 422 `descriptor_present` says to choose "An export from this
   system", a 422 `missing_server_type` that the type could not be detected and
   to choose "A server folder or world from elsewhere" and pick it, a 422
   `missing_mc_version` that the version could not be detected from the
   world's `level.dat` and to pick the type, then the version, a 422
   `unknown_version` that the version the archive names or its world holds is
   not offered for its type, a snapshot's say, and, for an archive from
   elsewhere, to pick its type and a version, and a 422
   `unrecognized_archive_layout` that the archive holds neither layout; each
   says nothing was created. An import answering 413
   `file_too_large` created nothing; its message says so and names the limits
   of the source chosen, those its file picker's hint names (#4988, #5966),
   and the 4 MiB one on `server.properties` with the server's port and RCON
   settings written to it (#5115). An import
   answering 503 `upload_busy` (too many archive uploads being checked at
   once, #3912) created nothing; its message asks the user to try again
   shortly. An import that no answer came back for (a lost connection, or a
   proxy's error page such as the tunnel's 524 after 125 seconds) says that it
   may still be running and to check the server list before trying again: the
   API runs an import to its end. One whose upload stopped before the whole
   archive was sent says to try again (#5751). A 413 with no problem body, a
   proxy's cap on the upload, says the upload was refused before it reached
   the dashboard, not that the archive is over the import's limits (#5752).
   A create or import answering 503 `seed_failed` did create the server, but
   its creation did not finish (Section 2.3, "A lost lifecycle lock"). The
   create's message says the server was created but cannot be started, and
   that the remedy is to delete it and create it again. The import's says the
   server is incomplete and to delete it and import it again: an import also
   answers it when only its plugin rows failed. The wizard then opens the server the 503's `server_id` names,
   where the banner (6.4) shows whether its creation finished and the Settings
   tab offers Delete (#4068). A 503 `seed_failed` without a `server_id` means
   a delete removed the server before its creation finished, so nothing is
   left (#4416). The wizard stays on its form, and the message says the
   server was deleted before its creation, or the import, finished, and to
   create it, or import it, again. An import or a modpack creation that brings
   Geyser and finds no free Bedrock port answers
   503 `bedrock_port_range_exhausted` instead (#5843). It leaves the server the
   same way and names it, and the wizard opens it too. The message says to free
   a port first, by removing Geyser from another server or having a platform
   administrator widen the range, and then to delete the server and import or
   create it again.
4. The "Modpack" tab (`#modpack`, #4987) creates a server from a Modrinth
   modpack, picked from a search of Modrinth or uploaded as a `.mrpack`
   (Section 2.3). Under its heading one lead says what the server gets from
   the pack: its Minecraft version, its loader (Fabric or Forge), its mods and
   its other files. A list under the lead says that client-only mods are
   recorded but not installed, and that the loader build may differ from the
   one the pack names (#5967). Search: a query box of at most 256
   characters, the route's
   limit, runs `GET …/modpacks/search`; each result shows its icon, title,
   author, downloads and description as plain text, the title and author
   each in a `<bdi>`. Picking one lists its versions
   (`GET …/modpacks/projects/{id}`) with their loaders and Minecraft versions;
   a version none of whose loaders is `fabric` or `forge`, the loaders a pack
   can make a server of, is listed and cannot be picked. The tab names a
   loader as the user knows it, here and in its toasts: Fabric, Forge,
   NeoForge or Quilt, for Modrinth's id or the pack index's (`fabric` or
   `fabric-loader`, `quilt` or `quilt-loader`). An id it does not know shows
   as it came (#5979). Upload: the file
   picker, taking `.mrpack`, and the upload progress bar. Either way the form
   asks for a name, a memory limit as on step 2, and the EULA; the type and
   version are the pack's. Create posts `…/servers/modpack/catalog` with the
   project and version, or `…/servers/modpack` with the file, and a note says
   a large pack takes minutes while it runs. On success the wizard opens the
   server, with a toast of the number of mods, how many of them are
   client-only and not installed, and the loader and loader version the pack
   asked for.
   The toast leaves the loader build to the list: filled with 120 mods, 15 of
   them client-only, and Fabric's loader 0.16.14, it stays within 100
   characters, the most a toast that closes by itself has time for (Section
   7.4). The tab's own texts stay within 200 characters in English and 120 in
   Japanese before a creation is sent, and its own messages within 240 and
   140 after (#5967).
   Each refusal has its own message: `unsupported_modpack_loader` names the
   pack's loaders and `modpack_host_not_allowed` the host, and a 413 with no
   problem body, a proxy's cap on the upload, points to the search instead. A
   request with no answer (a lost connection, or a proxy's error page such as
   the tunnel's 524 after 125 seconds) says the server may still be being
   created and appears in the server list once it is done: the API runs a
   creation to its end. An upload whose progress stops before the whole pack
   is sent (or before any progress) says the upload stopped and to check the
   server list before trying again, since the browser's own retry of a
   dropped request may still have sent the API the whole pack, and points to
   the search for a large pack. A 503 `seed_failed` or
   `bedrock_port_range_exhausted` opens the server, as for an import.
5. A create, an import or a modpack creation may end after the user has left
   its form, for another tab of the wizard or another community's wizard too,
   which starts empty (#5632). It then opens nothing: a toast
   says how it ended, a refusal of a field included, and the server list is
   read again (#5587).

### 6.4 Server detail — Overview
- When the server's read answers 404, the page says "Server not found" in place
  of any cached copy, until a read succeeds. The cached copy is dropped, so a
  later visit does not show it either (#5567). A delete from the page itself
  leaves for the dashboard without saying so (#5534), unless the user has left
  the page by then: its toast is all it shows (#5587).
- When the read answers 403, the page says "You do not have permission to view
  this server." in its place, as the dashboard does for its list (#5733).
- Header: name, state pill (+ `detail` from last status event, e.g. crash
  category), desired-vs-observed mismatch hint ("applying…" while the
  reconciler converges; not shown for a crash it does not restart, see the
  crash banner), worker id, port. A stopped intent is reached at rest
  (observed stopped, crashed or unknown) once no Worker is assigned: while one
  still is, the stop is still finishing (its final snapshot and the release,
  or for `unknown` the stop itself) and the hint shows. Every release
  publishes a status frame (Section 2.6), so the hint clears with it. The
  dashboard rows mark drift by the same rule.
- Crash banner: while crashed, the crash's detail, a guidance line with a link
  to the Console tab, and — keyed on the crash's reason — the install
  diagnostics of a Forge or NeoForge server. Both come from the server's stored last crash (`crash_detail`,
  `crash_reason`: the server read, the snapshot, and the `detail` and `reason`
  of a crashed status frame), so a page loaded after the crash, or remounted
  by a language switch, shows the same banner. The guidance line follows the
  desired state. Under a running intent the API refuses start and restart (the
  Worker holds no live instance) and the reconciler restarts the server on its
  own, so the line says the system will restart it automatically and that the
  operator can stop it instead; it names no delay. While the server reports
  `crash_not_restarted` (a `forge_install_out_of_memory` or
  `forge_install_java_incompatible` crash newer than the row's last intent
  commit or edit, not its last narrow write, which the reconciler does not
  restart because the next attempt fails the same way, CONFIGURATION.md
  Section 5.6), the line says instead that the server will
  not be restarted automatically, and to stop it, fix the cause and start it
  again. After that start the line returns to the automatic restart until the
  Worker reports the new launch. Under a stopped intent the line points to the
  Start button, which reads **Restart** for a crashed server.
  `forge_install_out_of_memory` and `forge_install_java_incompatible` each add
  a specific, localised explanation of what to change, as do `java_incompatible`
  (the server's Java is too old; the Java it needs, when the server reported it,
  is in the crash's detail) and `out_of_memory` (the kernel OOM-killed the
  server; raise its memory limit). Those two are crashes of the server process,
  restarted automatically like an unclassified crash. Any `forge_install_*` reason adds a **View install log**
  toggle (hidden without `file:read`) that reads `logs/forge-install.log`
  through the files API on demand and shows its last 200 lines, opened at the end.
  A NeoForge install crashes under the same `forge_install_*` reasons and writes
  the same log, so the two installer explanations and the log's label name the
  server's loader: NeoForge for a `neoforge` server, Forge for any other. The
  log's path says `forge` for both. The files API
  serves a server only at rest or running (REQUIREMENTS.md Section 6.9), and a server that crashed
  under a running intent is neither, so until it is stopped the viewer says to
  stop it first (409 `server_unsettled`). While the stop holds the server
  (6.6), it says that the log can be read once the server is released, and it
  reads the log then (#5507). A log that was never written (404)
  and one past the read cap (413) get their own line too. A refetch that fails
  once the log is shown keeps that log on screen, where the operator scrolled
  it, under a line giving the failure and saying the log is the copy loaded
  earlier.
- Controls: Start / Stop (dropdown: graceful · force) / Restart / Export —
  each disabled by state machine (e.g. Start hidden under a running
  intent) and permission. Delete is not among them: it is in the Settings
  tab's danger zone (6.9). A server crashed under a running intent offers Stop
  only: Start and Restart are hidden, since the API refuses both there. Under a
  stopped intent Stop is offered exactly while a Worker is still assigned and
  the server reads no transitional state (starting, stopping or restarting) — a
  drained server still running, or a stop left half-done — since the API then
  converges it at once, and refuses it with no Worker assigned. Under a running
  intent with a Worker assigned, Stop is offered whatever the server reads,
  since the API's stop does not read the observed state. So a server still
  starting offers Stop, and only Stop: a Forge or NeoForge first start reads
  starting for its whole install. Under a running
  intent with no Worker assigned — a start the reconciler has yet to place —
  Stop is offered while the server reads stopped, crashed or unknown, since the
  API then withdraws the intent with no Worker to tell. It is not offered while
  the server reads running or a transitional state: the stopped intent would
  keep that reading with no Worker to report otherwise, which nothing
  converges. A server that reads stopped under a running intent with a Worker
  assigned is a start that Worker kept without launching it (refused `BUSY`,
  `UNAVAILABLE` or `EXPIRED`, or left unanswered): Start is refused
  there, and Stop is how the operator gives the start up. The API stops it on
  the Worker and releases the server (#3923). Start follows the
  API's start guard exactly, which reads the intent and the assignment and
  never the observed state, once the server's creation has finished (before
  that, see the incomplete-creation banner below). It is hidden under a
  running intent
  (`409 invalid_transition`), and offered under a stopped intent with no Worker
  assigned whatever the server reads. A server that reads starting, running,
  stopping or restarting there is one no Worker reports on any more and nothing
  converges, so Start is its way out. That reading does not say whether the
  server still runs: if it is in fact live on a Worker the row no longer names,
  the start can place a second instance on another Worker (issue #3740). A stop
  holds its Worker until the final snapshot settles, and the API refuses a
  start until the release (`409 transition_conflict`). So under a stopped
  intent with a Worker still assigned, whatever the server reads (stopping,
  still running in a drain's grace window, or at rest), Start shows disabled
  with "Waiting for the stop to finish and release the server…" (on the
  dashboard, as the button's description and tooltip, 6.2) until the release
  frame frees it. The reason
  holds whether the release is pending on a final snapshot, a re-sent stop, or
  a Worker that has gone offline. `webui/src/pages/startGuard.json` lists the
  API's answer for every (desired, observed, assigned) row, and the Web UI and
  the API's start route are both tested against it. A lifecycle request that
  succeeds holds the controls until the settle refetch answers, since until
  then the cache pairs the requested transition with the intent from before it.
  A refetch that fails, or is paused while the browser is offline or the tab is
  in the background, ends the hold too, and until the next read Start can show
  as offered; the API refuses that start (`409 invalid_transition`). Restart
  needs a running intent and an assigned Worker: it is hidden under a stopped
  intent even while the process still runs (a drain's grace window), and
  whenever no Worker is assigned, since the API refuses it in both cases
  (`409 invalid_transition`). The dashboard's quick actions follow the same
  rules, and hide an action that does not apply as this header does (6.2).
- Delete (the Settings tab's danger zone, 6.9) needs no Worker assigned, for
  the same reason as Start: the API refuses a delete until the release
  (`409 server_assigned`). While a Worker is assigned, Delete shows disabled
  with "Stop the server and wait for it to be released before deleting it."
  beside it, and the release frame frees it. A `409 server_assigned` that a
  stale cache let through toasts the message the at-rest writes below show
  for that reason (7.4). Delete needs the server at rest as well
  (`409 server_not_stopped`), so with no Worker assigned it shows disabled
  while the server is not at rest, as under a running intent no Worker has
  taken yet, with "Deleting needs the server stopped." beside it (#3876).
- The at-rest writes (the Files writes, the plugin and resource-pack changes,
  a backup restore and the Settings save) need the server at rest and
  released, for the same reason: the API refuses them until the release
  (`409 server_assigned`, Section 2.3 "A stopped server a Worker still
  holds"). So while a server at rest still has a Worker assigned, each shows
  disabled with "The server is still assigned to a Worker. Wait for it to be
  released, then try again." beside it, until the release frame frees it
  (#4003). Both Exports (the header's and the danger zone's) and a manual
  Create backup are held the same way, since the API refuses them until the
  release too; the header Export gives the reason as its tooltip (#4146). A
  server not at rest keeps each surface's own stop-the-server rule; a running
  server is always assigned, and waiting for a release is not its remedy. A
  running server's Create backup stays offered: it takes the snapshot path.
  One rule in `serverState.ts`, `atRestWriteRefusal`, decides it for every
  surface.
- Each header notice below but the held one opens with its lead: what
  happened, what it blocks and what to do. What the next start loses stays in
  view too, and so does a fact that changes the outcome of an action the
  notice shows in view: another stop, which the final-save notice offers as a
  retry, releases the server without the save while its host is offline. The
  rest, such as why, a rare path, a timing or when the notice clears, is in a
  "Details" disclosure inside the notice, closed at first: a native
  disclosure, which the keyboard opens too.
- A server whose creation has not finished (`creation_incomplete`, Section
  2.3) shows a banner in the header to every reader, titled "Creation did not
  finish" (#4068). The flag is set while a create or import is still writing
  the working set too, and another client can read it then, so the banner says
  the creation or import failed, was interrupted, or is still running. It says
  the server cannot be started or exported until it finishes, that each
  scheduled start of it is recorded as a failure, and, if the banner does not
  clear shortly, to delete the server and create or import it again. Start
  shows disabled with the banner's lead and what to do as its reason (on
  the dashboard, as its description and tooltip), since the API refuses it first
  (`409 creation_incomplete`), whatever the intent and the assignment. Both
  Exports (the header's and the danger zone's) show disabled with the same
  reason too, since the API refuses the export the same way (#4069).
  The `{creation_incomplete: false}` status frame that ends the creation, the
  snapshot and every server read keep it current (Section 2.6), so the banner
  and the hold clear as the creation ends.
- A server whose Worker refused the stop's final snapshot
  (`final_snapshot_refusal` `busy` or `unavailable`, Section 2.3 "A stopped
  server a Worker still holds"), or refused the stop itself over a container
  of the server it could not end (`unavailable` too, #4596), is held with no
  bound, until a retry succeeds or someone releases it without the snapshot
  (#4056). The header then
  shows a held notice to every reader, in place of Start's release wait:
  "The server's host is still busy with this server, so it has not taken the
  final save. The save is retried automatically." for `busy`, and "The
  server's host could not complete the stop and its final save. This is
  retried automatically." for `unavailable`, which covers both refusals. Each
  ends "Until it succeeds, the server cannot be started, edited, backed up or
  deleted."
  Start names the notice as its reason (on the dashboard, as the button's
  description and tooltip). The at-rest writes and Delete name the refusal in place of the
  neutral release reason, for example "The server's host could not complete
  the stop and its final save, so the server stays held. This is retried
  automatically; wait for it to succeed, then try again." Stop stays offered,
  and retries at once. A holder
  of `server:stop` also gets **Release without saving…**, a button of its own
  beside Stop and never an entry of its menu,
  offered while the API accepts the release: at rest under a stopped intent,
  still assigned, with a refusal or `session_ended` recorded (#4007). One
  window is missed: when a database outage failed the write of a refused
  stop's refusal for a server awaiting its hydrate, the API accepts the
  release on its memory of that write, which the read does not carry, so the
  button is missing until the next stop sent to the server, the operator's or
  the reconciler's, writes the refusal (#4643). It opens its own
  confirmation (Section 2.3), never the force-stop one, with Cancel focused,
  and its confirm posts `…/release-without-snapshot`. A release that succeeds
  holds the controls until the settle refetch answers, as a lifecycle request
  does. The notice, the reasons and the release follow the server read, the
  snapshot and the `{final_snapshot_refusal}` status frame, and the release
  frame clears them all (Section 2.6) (#4057).
- A server whose last stop was released without its final snapshot
  (`final_snapshot_failure` set to any reason but `session_ended`, Section 2.3)
  shows a notice in the header to every reader, titled "The final save could
  not be confirmed" (#3977). It names the reason
  (`transfer_failed`, `not_connected` and `not_sent` in words with the code, any
  other status as the code). Neither the title nor the `transfer_failed` words
  say the save failed: the Worker's failed answer does not prove it, since the
  data plane may still have published the upload (#4493,
  [`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5.1). It says that the
  Worker, by its short id, still holds
  the latest files, and what loses the changes since the last snapshot: a start
  on another Worker, or a start on that same Worker after an edit or restore of
  the files, or while a player-group change made since the server last started
  is still owed (#4311), or a delete of the server (#6248,
  [`STORAGE.md`](../app/STORAGE.md) Section 2.1). The notice does not say why
  a start while a player-group change is owed loses them: the change is written
  to the store's player file, when it is made if the server is at rest and
  released and by the start otherwise, and that write makes the start hydrate
  the Worker over the files it holds. A change that leaves the store's file as
  it was writes nothing, so it does not make the start hydrate
  ([`DATABASE.md`](../app/DATABASE.md) Section 7, "Player groups"). The notice
  also says that a Worker
  that finds those files damaged keeps them instead and does not start the
  server until a platform administrator has recovered the world (#3204). It
  does not hold Start. There
  is nothing to dismiss: the notice follows the server read, the
  snapshot and the status frames (Section 2.6), and the API clears it once a
  snapshot of the server publishes or the server next runs. So it stays while
  the next start is under way, and after one that fails.
- A server still held whose final snapshot keeps meeting the end of its
  Worker's session (`final_snapshot_failure` is `session_ended`, #4007) shows
  that notice titled "The final save keeps failing" instead. It says that the
  Worker, by its short id, lost its connection during each of the last few
  attempts at the final save, so the latest world is not saved yet, and that
  the server stays with that Worker and cannot be started, edited, backed up or
  deleted until a save succeeds. It says the save is retried while the Worker
  is connected, and at once by another stop, and asks the reader to check that
  Worker. It also says what gives up the save: with the Worker taken offline,
  the server is released without it once the Worker has been away for the
  reconcile wait (about 11 minutes by default), or by another stop once the
  API has finished storing what the Worker already sent (#4483).
  The API takes the notice down once a save succeeds or the server is
  released. A holder of `server:stop` also gets **Release without saving…**
  beside Stop, with the same confirmation as for a refusal. While a refusal
  is recorded too, from before or after the session ends, the refusal's held
  notice shows alone and this one does not: another stop of a refused server
  whose Worker is away releases nothing (#4111), so its way out would not
  work, while the refusal's release does (#4007).
- A server whose last snapshot publish the data plane refused because the
  Worker's world lost region files the stored copy has (`working_set_condition`
  with `reason` `working_set_incomplete`, Section 2.3) shows a notice in the
  header to every reader, titled "Snapshots are refused: region files are
  missing" (#900). It says the latest snapshot was not saved and why, that the
  stored copy is unchanged and each snapshot is refused until this is
  resolved, and the recovery of [`STORAGE.md`](../app/STORAGE.md) Section 4.5:
  stop the server, then restore a backup if the files were lost by accident,
  or delete the same files in the Files tab if they were removed on purpose;
  the next start loads the stored copy, so changes since the last successful
  snapshot are lost. Below it the notice lists the missing files by folder,
  `<directory>: <name>, <name>`, as the refusal named them, and says when that
  list was shortened (`truncated`). It does not hold Start. There is nothing to
  dismiss: the notice follows the server read, the snapshot and the
  `{working_set_condition}` status frame (Section 2.6), and the API clears it
  once a snapshot publish commits. A reason this client does not word shows no
  notice. When the refused snapshot was a stop's final one, the "could not be
  confirmed" notice shows too: both are true.
- A server whose last snapshot was refused because a region check found
  corrupt region files in the Worker's world (`working_set_condition` with
  `reason` `working_set_corrupt`: the Worker's check before it packs, or the
  data plane's) shows the same kind of notice, titled "The latest snapshot was
  refused: region files were damaged" (#900). It says the latest snapshot was
  not saved because a region check found damaged region files in the server's
  world, that a snapshot of a world with damaged region files is refused, and
  the recovery of [`STORAGE.md`](../app/STORAGE.md) Section 8: if the world has
  not been recovered yet, stop the server; a platform administrator then
  recovers the world, after which the server can start again (runbook
  `STORAGE.md` Section 4.7, #3204). It ends by saying that the notice clears
  once a snapshot succeeds, so it can still show after the world is recovered.
  A platform administrator's clear of the hold (below) leaves the condition,
  so the notice shows both before the recovery and after it, until a snapshot
  publish commits, and it says nothing that the recovery makes false (#4810).
  The refusal names no files, so the notice lists none. It is cleared, and shown beside the "could
  not be confirmed" notice, as the one above.
- A server a Worker holds with its world torn (`working_set_torn_worker_id`,
  #3204) shows a notice titled "Cannot start: the world was found damaged" in
  place of the one above. It names the Worker by its short id, and says a
  region check found damaged region files in the server's world on that host,
  that the server cannot be started on any host until a platform administrator
  has recovered the world, and that the notice clears once they clear the
  hold. The hold stands while they recover the world, after it has left the
  host ([`STORAGE.md`](../app/STORAGE.md) Section 4.7, steps 2 to 4), so the
  notice says neither where the world is now nor that it is damaged now
  (#5139). It does not hold Start, whose `409 working_set_torn` says the
  same (7.4). It follows the server read, the snapshot and the
  `{working_set_torn_worker_id}` status frame (Section 2.6). Once the hold is
  cleared, the corrupt notice of a condition the server still carries shows
  again, until a snapshot publish commits.
- Metrics strip: CPU / memory / players from the `metrics` stream (sparkline,
  last N samples, client-side only). The samples are dropped once the server
  is at rest, whichever says so first: a status frame, the snapshot, or a
  read of the server, the only one while the socket is down (7.2).
- Online players: a card under the metrics strip, drawn from the latest
  sample's `player_names` (Section 2.6). It lists the names in the server's
  order, and `+N more` when `player_count` is larger than the list. Each name
  is plain text with its `§` formatting codes removed, isolated so that its
  text direction cannot reorder the others, and cut to the card's width with
  the full name as its tooltip. `[]` shows "No players online". `null` shows
  the count and a line saying the server did not report the names, or no card
  when the count is 0. With no sample, at rest or still collecting, there is
  no card.
- Log tail: last ~200 lines, link to Console tab.
- Single `WS …/{sid}/events` connection shared by all tabs of this page;
  `gap` frames render as an inline "missed events" divider.

### 6.5 Server detail — Console
- Full log stream (stdout/stderr color-keyed), follow-mode toggle, text
  filter, clear.
- RCON input (`POST …/command`) with local history (↑/↓); command + `output`
  echoed into the stream view, distinct styling. One command runs at a time:
  until its answer, the input keeps the focus and takes the next line, and
  Enter and Send do nothing (#5654). A command past 1,446 UTF-8
  bytes disables Send and shows the limit beside the input (Section 2.3,
  "Console lines"). A command that fails has its reason in the stream view under
  the echoed command, and in an error toast, which a screen reader announces
  (#5890). A command refused with 403 gets only the permission toast (7.4): the
  stream view shows neither the command nor a reason.
- Disabled with hint when server not running.

### 6.6 Server detail — Files
- Two-pane: directory tree / listing (with `truncated` notice) + viewer.
- Text files open in an editor (save = versioned write); binary → no editor.
  The viewer's head downloads and deletes the open file. Its Delete reaches a
  file the listing leaves out, such as a `.dir` file on the fs backend that a
  search finds (`STORAGE.md` Section 3.4). Path breadcrumbs; upload, mkdir,
  rename, delete; search box (`files/search`). Every delete, rename or move
  of the tab, one that may have landed included, drops what it took, and the
  hits under a folder it took, from the search results until the next
  search. A search that its file or time limit ended (`stopped_by`, Section 2.3)
  says that it did not cover every file; only one that its result cap ended says
  to narrow it (#5824). A hit can still outlive its file, which another user or the server
  removed: a read that fails, its 404 included, keeps the viewer's head with
  the path and close above the message (#5309). An upload is never extracted:
  the context menu of a file whose name ends in `.zip` has an "Extract here"
  item, which extracts it into the current folder
  (`…/files/upload?extract=true`). One that no answer came back for, as in 6.3's
  import, says that the files may still be being extracted, and to reload the page
  and check the folder before trying again: the API runs an extract to its end, and
  until then refuses other changes to the server. One cut off before the whole
  archive was sent says to try again (#5823).
- A file over 4 MiB does not open, running or stopped: both reads are capped
  there (Section 2.3, #5044). The viewer keeps its head, with the path,
  Download, History, Delete and close, and in place of the editor says to
  download the file, and, while the server is not at rest, to stop the server
  first, since a download needs it stopped. The read's `413 file_too_large`
  decides, whatever size the listing shows. One that answers a refetch drops
  the cached text as a `404` does, unless the editor holds a draft, which
  stays to be saved. While a save or a rollback of the file is in flight,
  the rollback's confirm is disabled, in any History drawer of the file.
  While a rollback is in flight, no viewer of the file takes typing or a
  Save, one reopened meanwhile included. When the rollback succeeds, the
  open viewer's draft goes. If the history drawer has read the version's
  text, for its preview or for "Show changes", that text replaces the
  cached one at once (#4097). Otherwise, as always for a version over
  4 MiB, which has no preview, the tab drops the text it held for the file
  until the file is read again. Meanwhile the viewer left open keeps its
  head and says "Loading…" in place of the editor, with the newest row's
  "Show changes" disabled, or, if the file was itself over 4 MiB, keeps its
  hint, with that row enabled. A viewer closed and reopened says only
  "Loading…". Then the viewer shows the new text or the read's error. So no
  text from before the rollback is offered to a Save over it (#5117). The
  history drawer's preview of a version over 4 MiB says it is too large to
  preview, from the same `413`.
- A folder whose listing answers 404 is gone: on the object backend a folder
  exists only while it holds a file, so deleting or moving its last one removes
  it (`STORAGE.md` Section 3.4). The tab then moves up to the nearest folder
  that still lists, without adding a history entry, so it never keeps showing
  the removed file. A link to a folder that does not exist lands there too
  (#4271).
- Bulk download ("Download selected"): the row checkboxes and the bulk
  toolbar render only with `file:edit`, though the download route needs only
  `file:read`. A member without `file:edit` downloads one file or folder at a
  time, from its context menu or the open file's Download. One selected file
  is a single capped download, and one selected folder takes a download grant
  (Section 7.1).
  Two or more items are fetched one by one and zipped in the tab as
  `files.zip`, so their total is capped at 512 MiB to bound memory. The
  listing's file sizes are summed before the first fetch, and a selection
  already over the limit is refused with its total. A folder has no size in
  the listing and no API estimates one (#3309), so a selection that holds one
  cannot be priced in advance: while two or more items are selected and one
  is a folder, a line under the toolbar says "A folder's size is not known in
  advance: the download stops if the total passes the 512 MiB limit." Each
  fetch may read only what remains of the limit, so the item that passes it
  is cancelled mid-read rather than transferred to its end, and the download
  stops with a toast that names no total. Nothing is saved, not even a
  partial ZIP (#2063, #3757).
- History drawer per file: version list → rollback with confirm. Each row is
  a change: its time, who made it (the username, or the shortened id of a user
  who no longer exists) and the operation by its audit label, or "Not
  recorded" when no origin was recorded. The hint is a list of three: each row
  is one change, with its time, who made it and the content from just before
  it, and while the server runs the history keeps only the content as of the
  last snapshot; rolling back to a row undoes that change and every later one;
  only the most recent versions are kept, 10 by default, and who created the
  file, or wrote the oldest kept content, is not shown (#4989). Each row's "Show
  changes" opens a line diff from that version to the next newer one, or, on
  the newest row, to the current file the viewer holds. Its title states the
  range, "Changes from <this row's time> to <the next row's time>" or "… to
  the current file", and one fixed sentence under it says the diff holds
  everything that changed between the two points, including anything the
  running server or a backup restore wrote: the row names who saved at that
  time, not who made every line. Both sizes are checked before any read, the
  current file's from the content held: when either side is over the 4 MiB
  edit cap nothing is read and the view says "Too large to compare" with both
  sizes. So does a version read refused with `413`, and so, with no sizes,
  does the newest row of a file the viewer could not read for its size
  (#5044). A side the editor's NUL sniff takes for binary shows "Binary file"
  with both sizes and no diff. The text sides are decoded by the editor's
  charset rule and diffed by line in the browser, after the view has painted
  "Comparing…". The diff has two bounds, 1,000 added and removed lines and
  half a second of search once the lines are split: the edit bound alone
  does not bound the work, since on short lines that repeat each edit can
  cost a pass over the file. Together they keep a 4 MiB pair near one second.
  Past either, the view says "The two versions are too different to show line
  by line." The diff renders as text: changed lines
  with three lines of context under `@@` hunk headers, each line prefixed `+`,
  `-` or a space so colour is not the only signal, at most 1,000 lines with a
  count of the rest. Two sides whose text is the same but whose bytes are not,
  which the charset rule makes of a byte order mark, which it leaves out of the
  text and a save writes back, or of a change between UTF-8 and latin-1, show
  "The text is the same, but the bytes differ: only the byte order mark or the
  character encoding changed." with both sizes. Identical sides show "No differences". A rollback
  republishes the at-rest copy, so while the server is not at rest (running,
  transitional or under a running intent) the confirm shows disabled with
  "Stop the server before rolling back a file." A `409 server_not_stopped`
  that races past it toasts the same words, not the tab's neutral ones
  (#4147).
- Edits against a running server show "live working set — may need restart"
  notice (Section 6.9 semantics). Creating a new file works while running too
  (create-through to the live working set). The notice shows whenever the
  server is not at rest (running, transitional or under a running intent),
  so its live-edit clause is conditional: "While the server is running, file
  edits apply to it immediately." It also says that uploading, downloading,
  searching, creating folders, renaming, moving, deleting, extracting, pasting
  and rolling back need the server stopped. The context menu then offers none
  of them (rolling back is the history drawer's, above), and the drop zone and
  the Delete / F2 / paste keys do nothing. The viewer's Download and Delete,
  the search button (a search reads the stored copy, so the API serves it only
  at rest) and the bulk delete, download and move show disabled with one
  action-neutral reason as their tooltip, "The server must be stopped for this
  operation." A Files operation the API refuses with `409 server_unsettled`
  toasts the same words, a Save in a transitional state included, and a search
  refused so shows no other error (#6429); opening a file shows its own message
  in the viewer instead (#4183).
- The API reads the stored copy of a server at rest and the Worker's live copy
  of a running one, and refuses a read in any other state (`409
  server_unsettled`). The tab reads the listing and the open file again when
  the server starts to run, and when it is at rest with no Worker assigned.
  Until a stop's release the stored copy is the one from before the run, so
  this read waits for the release. An unsaved draft stays in the editor (#5461).
- While a stop holds the server, the tab reads no file or folder. It keeps what
  it read during the run, and in place of anything else it says "This can be
  read once the server is released." Leaving the tab and opening it again during
  the hold drops what it kept. A draft over a dropped text is hidden until the
  release. At the release, if the content of a file with a draft changed, the
  tab asks whether to discard the draft, as after an upload that replaced the
  file (#5482). Save waits for that read (#5485).
- While a server at rest still has a Worker assigned (6.4), the tab shows the
  release reason in place of that notice, and every write is held: the
  editor's Save and the rollback confirm show disabled with the reason, the
  viewer's Delete and the bulk delete and move are disabled with it as their
  tooltip, and the context menu, the drop zone and the Delete / F2 / paste
  keys offer no edit. The downloads, the search, Copy and the history stay. A
  draft typed while held is kept for the save once the release frame frees it.
- Every delete, rename or move closes the open file only when it is among the
  targets or inside a target directory, and asks first when the file has
  unsaved changes, as other navigation does: the context menu's delete,
  rename and "Move to…", the viewer's Delete, the Delete and F2 keys, a drag
  move, and the bulk delete and move. A change to another file leaves the
  open file and its draft alone (#4490, #4492). What each of them took also
  leaves the selection, so the toolbar stops counting it (#5308).
- Leaving the Files tab with an unsaved draft asks in the same way, for
  another tab of the server, any link or the community switcher, and the
  browser's Back and Forward. Cancel stays on the tab with the draft. A session
  that ends goes to the login page unasked (#5463).
- When an upload, a drop, a paste or "Extract here" replaces the open file, the
  viewer drops the text it held and reads the file again. An extract counts as
  replacing every file in its folder and below it, one that failed too, since it
  may have written some of its files (#5573), and a drop or a paste reads
  the file again as soon as that file is stored (#5527). A draft stays while the
  file is read. Whatever caused a read of the open file, a write of the tab, a
  change of the server's state or the window's focus, Save waits for it, and if
  the content is not the one the draft was written on, the tab asks whether to
  discard the draft (#5572): Discard shows the new content, Cancel keeps the
  draft in the editor, also when the new content is not text, and a Save then
  writes it over the new content (#5460, #5485). The question says that the file
  changed on the server, in other words than the one for closing or leaving a
  file. If the read failed, it says that instead, and claims no change (#5556).
  After a Cancel there it asks no more until a read succeeds, which the draft is
  then judged by. While the server serves no copy, a refused read asks nothing,
  then or once a copy is served again. It waits while another dialog of the tab
  is open, and Save waits for its answer (#5528).
- Files dropped anywhere on the listing go to the folder on screen, on a
  folder's row too (#5593). A paste or a drop asks before it replaces a file of
  that folder, one that a drop or a paste still running has stored included: it
  is listed once it is stored, and so is a folder that a drop has created, also
  when a read of the listing sent before that answers later (#5626).
  While that folder's listing is loading or has failed, what it would replace is
  not known, so it uploads nothing and says so (#5571). A paste, a drop and an
  upload may run at once: each question is asked in turn, and its answer counts
  only for the one that asked (#5574). An overwrite question waits while any
  other dialog of the tab is open, the question about a draft included, and
  opens once the user has closed it (#5627, #5644). A double-click on that
  dialog's button does not answer the question that opens under it, nor the
  question about a draft that opens in the same way (#5649). Each
  shows a progress bar of its
  own with the file's name, and its Cancel stops that upload alone (#5625). The
  files of a drop share one bar, and a paste shows one for each file in turn;
  Cancel there also stops the files not yet sent. Every page that uploads shows
  the bars of all uploads still being sent, whichever page started them.
- "Move to…" and the bulk move take the destination as a path from the
  server's top-level folder, with or without a leading `/`. A `/` alone is that
  folder, and both dialogs say so under the field (#5462). An item already in
  the destination stays there and is not reported as moved, and the open file
  stays open (#5484).
- A bulk delete, move or download that fails for some items says how many
  failed, then shows the first item's refusal as the single-item action
  shows it: the Delete key's message for a delete, a drag move's for a move,
  which names the item when the destination already holds its name, and a
  row's Download's for a download. Only the first refusal shows, however
  many items are refused. A download of one selected item shows its refusal
  alone, as the row's Download does (#6028).
- Every dialog acts on what it was opened for. A delete, rename or move holds
  its paths from the click or key that opened it, the selection's included,
  and New folder and an upload's overwrite prompt hold their folder, so a
  browser Back or Forward while the dialog is open, which shows another
  folder and clears the selection, changes nothing it sends. The same Back or
  Forward closes the context menu (#5307).
- File-API failure reasons (see `CONTROL_PLANE.md` Section 7.2 for the
  authoritative catalog). The client switches on the `reason` field; the set is
  additive — handle unknown reasons gracefully.

  | HTTP | `reason` | Meaning |
  |---|---|---|
  | 422 | `invalid_path` | Path is malformed (absolute, `..`, traversal-unsafe) or an older Worker sent an unrefined denial. |
  | 422 | `is_a_directory` | Read or edit targeted a directory. |
  | 422 | `not_a_directory` | List targeted a regular file. |
  | 422 | `symlink_refused` | Path contains or resolves to a symlink (escape-vector defence). |
  | 409 | `destination_exists` | For a rename or a new folder, a file or folder already has the name: the dialog says so at the field and stays open, so the user can change it, or a toast does if the dialog was closed meanwhile (#5727). For a save, an upload or a rollback, a file stands where the path needs a folder. |
  | 422 | `invalid_filename` | An upload's file name cannot name a file (blank, a control character, `/` or `\`, or too long); nothing was written, and renaming the file is the remedy (#3922). |
  | 422 | `reserved_name` | A mutation's destination is, or lies under, a root name starting `.mcsd_generation`, the Worker's generation marker (Section 2.3), or has a component named exactly `.dir`, the object store's folder marker (#4538). |
  | 422 | `name_too_long` | A mutation's destination has a component over 255 bytes in UTF-8, on either storage backend (#3973). |
  | 422 | `path_too_deep` | A mutation's destination, or a name a directory rename would create below it, is more than 128 directory levels deep (#3973). Shown with the limit, since a shallower path is the remedy. |
  | 422 | `path_too_long` | A mutation's destination, or a name a directory rename would create below it, is over 847 bytes, or a new folder over 842 (#3973, #3979). Shown with the limits. |
  | 422 | `invalid_name_character` | A mutation's destination carries a character no name may carry: a `\`, a C1 control character, a line or paragraph separator, a lone surrogate or a Unicode noncharacter (#3969, #3973). Another name is the remedy. |
  | 422 | `invalid_archive` | The archive reader failed on an extract upload (not an archive, cut short, damage it detects, an encrypted member); nothing was written. A tar.gz is read to its gzip end, so a header that does not read, data past its end-of-archive marker and a bad gzip trailer are caught too (#3778). A problem `detail`, which names a header limit the archive broke (#3810), shows under the message as the API's own English text, untranslated (#3892). |
  | 413 | `file_too_large` | Read result or edit payload exceeds the file size cap, or an edit, upload, rename or rollback of the root `server.properties` would exceed it once the server's next start writes its port and RCON settings (#5125, #5127). |
  | 413 | `archive_too_large` | An extract upload's archive holds more than 10,000 entries, folders included, or unpacks to more than 512 MiB; nothing was written. The message names both limits, since the upload itself can be small (#5760). |
  | 503 | `worker_unavailable` | The Worker hosting a running server is not connected or did not answer in time. |
  | 503 | `storage_unavailable` | The store holding the server's files did not answer (Section 2.3). Shown as its own message, distinct from the Worker one: retrying is the remedy, and nothing about the server's Worker is wrong. A delete, rename or rollback shows another message instead: the change may have been applied in part or in full, so the user checks the files, which the tab fetches again, before trying again (#3317). |
  | 503 | `upload_busy` | Too many archive uploads (extracts here, backup uploads on the Backups tab, server imports) were being checked at once, so the extract was refused with nothing written (#3843). Shown as its own message: sending it again shortly is the remedy, and nothing about the server's Worker is wrong. |

  A save of an open file the rule refuses by its own name (`name_too_long`, `path_too_deep`, `path_too_long` or `invalid_name_character`) is shown as "This name is no longer allowed; rename the file to edit it" instead: the file exists, so it was named before the rule or by a running server, and renaming it is the remedy (#3973).

### 6.7 Server detail — Backups
- Stats header (count, total size, newest/oldest).
- Table: created_at, source (`manual` / `scheduled` / `event` / `uploaded`), size, health (`healthy` / `quarantined` / `unreadable` / `unknown`), creator;
  actions: download, restore, delete.
- Restore: blocked with explanation while running (offer "stop now then
  restore" two-step); typed-confirm dialog. While the stopped server still
  has a Worker assigned (6.4), the dialog's confirm shows disabled with the
  release reason until the release frame frees it. A `quarantined` backup requires a
  second force-acknowledge confirmation before the `?force=true` restore is
  issued. An `unreadable` backup (its archive could not be read back from
  storage, or it holds a member no restore takes, such as a `server.properties`
  past 4 MiB, #5065) cannot be restored at all: its restore action is disabled.
  The action's and the condition badge's hover explanations both give the two
  causes, without saying which one applies.
  A restore answering 503 `seed_failed`, `plugin_reconcile_incomplete`,
  `publish_incomplete` (the store failed after it published, #3564),
  `restore_incomplete` (the lifecycle lock was lost after the publish, #3927, or
  a step after it failed on a store or database outage, #6377),
  or 503 `bedrock_port_range_exhausted` / 409 `bedrock_port_taken` (a restored
  Geyser found no Bedrock port, #4823)
  published the backup and then failed or skipped a follow-up step, so its
  message says the backup was restored and asks the user to retry the restore.
  A restore answering 503 `publish_unknown` (the store could not confirm whether
  it published, #3564, whatever failed after that, #6437) says the backup may
  have been restored and asks the user to retry. A restore answering 500 `working_set_corrupt` (the backup's world
  is damaged; the API marked it `quarantined`) says the backup was not
  restored because it is damaged, reads the list again, and turns the open
  dialog to the force-acknowledge `?force=true` restore (#4547). A restore
  answering 409 `backup_unreadable` (the archive could not be read back or is
  missing, and the API marked the backup `unreadable`, #3230, #4824) says the
  backup cannot be restored, closes the dialog, and reads the list again, so
  the row shows `unreadable` and its restore action disabled (#4899). One
  with a `detail` (the backup's `server.properties` is past 4 MiB, #5065, or
  would be once this server's platform keys are written to it, #5115) says
  this server could not start with the backup's `server.properties`, rather
  than blame the storage, and shows the API's detail under it, untranslated
  (#3892). In the
  second case the API does not mark the backup, so the list read again still
  offers its restore.
- A create, a restore or a whole upload that no answer came back for, as in
  6.3's import, says that the backup may still be being saved or restored, and
  to check the list or the server's files before trying again. An upload cut
  off before its whole body was sent says to try again (#5751). An upload
  answering 413 with no problem body says, as the import does, that it was
  refused before it reached the dashboard (#5752).
- A download, delete or restore answering 404 `not_found` (the backup is
  gone, such as one a keep-last prune deleted after the list was read) says
  the backup no longer exists, closes the restore dialog, and reads the list
  again (#4530).
- Create backup button (works on running servers — on-demand snapshot path;
  held with the release reason while a server at rest still has a Worker
  assigned, 6.4); upload backup (file picker). A create answering 409
  `server_unsettled` says that a backup needs the server fully stopped or
  running normally, and to stop it first or wait for a start or stop to
  finish; for a server that reads crashed, it says so and to stop it first
  (#5768). A create answering 409 `working_set_too_large`
  (the server's files would make an archive past the 8 GiB backup cap, #3859,
  or of more than 1,000,000 files and folders, #3932) wrote nothing; its
  message names both limits and asks the user to make the server's files
  fewer or smaller, since retrying as they are fails the same way. A create
  answering 409 `command_expired` (the busy host did not get to the running
  server's snapshot in time) says the backup was not taken and asks the user
  to try again (#4547). A create answering 409 `member_name_refused` (the
  running server's files hold a folder nested deeper than 128 levels or a path
  longer than 847 bytes, which the Worker's snapshot refused, #3342) wrote
  nothing; its message names both bounds, says that nothing was saved,
  that the server made that folder while it ran, and that while it is there
  the host's automatic saves of those files and the save when the server
  stops fail too, so it asks for no retry. It names no remedy, since the
  dashboard has none: it says the Files tab cannot remove the folder, which
  it deletes only while the server is stopped, and a stopped server's files
  in the tab do not include it, since the stop's final snapshot fails too. An
  upload answering 503 `upload_busy` (too many archive uploads being checked
  at once, #3843) was not stored; its message asks the user to try again
  shortly rather than naming a server host. An upload answering 422
  `invalid_archive` shows the invalid-archive message, and under it the
  problem's `detail`, which names the refused member and the reason, or the
  header limit the archive broke (#3586, #3810). The `detail` is the API's own
  English text and shows untranslated (#3892). An upload whose member the
  member-name rule refuses (#3973) answers the same way.
- Schedule: backup cadence is a first-class `backup` schedule on the general
  scheduler (the `…/{sid}/schedules` surface, Section 6.13), not an inline
  cadence field on this tab; the Backups tab shows a short note pointing
  `backup:schedule` holders there. There is no `backup_interval_hours` config
  key — a PATCH carrying one is 422 `retired_config_key`.
- Retention (`backup:schedule` only — hidden otherwise): a policy
  editor beside the schedule note, prefilled from `backup_retention` on the
  server read. Mode select = keep-all (no policy) / keep-last-N / tiered
  (daily / weekly / monthly counts); Save `PUT`s `…/{sid}/backups/retention`
  (`{keep_last}` XOR `{daily, weekly, monthly}`), or `DELETE`s it when the
  mode is keep-all and a policy exists. Client-side validation mirrors the API
  rule (`keep_last` ≥ 1; tiers each ≥ 0, at least one > 0; each count at most
  10,000, #4519) inline; a server
  422 `invalid_retention_policy` maps to the same inline error. In keep-all
  and keep-last-N modes a hint states the policy prunes **only** scheduled
  backups (the table's source badge distinguishes the rows); manual /
  uploaded / event backups are never auto-deleted. The tiered hint says
  instead that each count keeps the newest scheduled backup of the most recent
  days, weeks or months (UTC) that hold one, and that one without a backup
  does not count. A backup marked Damaged (`quarantined`) ranks behind the rest:
  keep-last-N keeps it only when the backups ranked ahead of it are too few to
  reach the number to keep, and tiered only when its day, week or month has no
  backup ranked ahead of it. One whose size is unknown, Damaged or not, ranks
  behind that: a legacy row, usually missing its archive (#4139). It never
  displaces another backup under keep-last-N, nor under tiered in its own day,
  week or month. It is not deleted automatically while its size stays unknown,
  since the store's report that its archive is missing can be false (#4162).
  In keep-last-N and tiered modes a second, dimmer line under the hint says
  so, naming both as the table labels them: a Damaged backup is kept only when
  no other backup can take its place, and one of unknown size never takes
  another's place, is not deleted automatically, and can still be deleted by
  hand (#5968). The schedule dialog shows the same line (6.13). Keep-all shows
  no such line, since nothing is pruned.
- Keep-all warning (#4084): while the server has no retention policy
  (`backup_retention` null) and at least one enabled `backup` schedule
  (`has_enabled_backup_schedule` on the server read, #4167), a warning above
  the retention editor says scheduled backups accumulate without bound; for
  `backup:schedule` holders it points at the editor below. A disabled backup
  schedule takes no backups and any policy bounds them, so neither warns. The
  tab reads no schedule list for it, so every member who sees the tab
  (`backup:read`) gets the warning, with or without `schedule:read`.

### 6.8 Server detail — Players
- Attached groups (`GET …/{sid}/groups`) with kind badges; attach/detach
  pickers from community groups; inline link to the community Groups tab.
  Without `group:read` the tab says so in their place.
- Sessions (`GET …/{sid}/sessions`), for holders of `session:read`, whether or
  not the groups can be read ([RELAY.md](../app/RELAY.md) Section 15).

### 6.9 Server detail — Settings
- Rename, game-port edit (with availability check), `config` key/value
  editor. An override is sent as the text typed, as in the create wizard
  (6.3), and the API trims every one but `motd` and `level-name`. The
  dashboard's own settings, such as `snapshot_interval_seconds`, are sent as
  numbers (#5845).
  A changed name over 100 characters shows an inline error and holds Save,
  counted as the create wizard counts it (6.3). An unchanged name is not
  sent, so a server stored with a longer name still saves (#3915).
  A field whose value changes on the server is loaded again when the page next
  reads it, over what is typed in it (#1212). The other fields keep what is
  typed. A settings edit publishes no frame (2.6), so a tab left in view can
  still show the old values. A save therefore sends the `config` it started
  from beside the new one, and never writes over a change made elsewhere: the
  API refuses it with `409 config_changed`. The toast says that someone else
  has changed the settings and that nothing was saved, and the page reads the
  server again, so the next Save starts from what it holds (#5818). A change of
  only the `config` keys that a start writes and the form does not show loads
  nothing, and what is typed while a Save runs stays when it answers (#5655).
  While a server at rest still has a Worker assigned (6.4), Save and the
  resource pack's Assign / Change / Remove show disabled with the release
  reason. Save is not held while the server runs: a safe-keys-only edit
  passes then, and the API answers any other edit `409 server_not_stopped`.
  While held, Save is held for a safe-keys-only edit too, which the API
  would accept. It stays coarse under a refusal hold (6.4), though that hold
  can last long: a held server cannot start, so a safe edit gains nothing
  before the release, and a copy of the API's safe-key list in the client
  would drift from it (#4057).
  Save sends `config` only when it changed (#2825). A save with an override
  the platform manages (`server-port`, the RCON keys, the resource-pack keys)
  is refused, and the toast names the key and says to remove it, here and in
  the create wizard (#5856). A save that changes the overrides writes every
  one of them into `server.properties` over a different value the file holds for its key, so an edit of an overridden
  key made in the Files tab or by the console (`/whitelist` writes
  `white-list`) is reverted, as the overrides hint says. A save that does not
  change them leaves the file's values alone, unless the `config` it sends
  equals the stored one, as that of a failed save sent again can.
  A backup restore makes the stored overrides follow the restored
  `server.properties` (#5855): each takes the file's value, and one the file
  does not set is dropped. The restore dialog says so, and the page reads the
  server again after a restore. A key that only the backup had stays in the
  file and is not listed.
  A save, or a resource pack's Assign / Change / Remove, answered
  `413 file_too_large` changed nothing: `server.properties` would pass
  4 MiB, as written or once the next start writes its port, RCON and
  resource-pack settings. Its toast says so and to shorten the file in the Files tab
  (#5125). One answered `422 platform_managed_key` for a key no override has
  changed nothing either: after it, a Java the server may run on would read a key the platform
  manages otherwise than the platform wrote it. Its toast says so and to fix
  the file in the Files tab (#5120, #5128).
- **MOTD editor** (#1655). The `motd` row's value is edited in a MOTD editor
  instead of a one-line input, here and in the create wizard (6.3). "Add MOTD"
  adds the row when there is none. The value is stored as written, with
  Minecraft's legacy `§` codes, and saved as any other override: an edit is a
  change to `config`, and only viewing it changes nothing. The editor has:
  - a text box that shows the text without its codes. Text kept by an edit
    keeps its style, and new text takes the style of the text it joins. The
    edit is placed at the cursor, so where equal letters of different styles
    meet, the one at the cursor changes. An input method's text is written
    when its composition ends. A typed `§` is dropped.
  - a toolbar of the 16 colours, the five formats (bold, italic, underline,
    strikethrough, obfuscated) and Reset. It styles the selection, or, with
    nothing selected, the text typed next. Each button is labelled, and a
    format shows as pressed when the selection has it. An edit here writes
    the whole value again from the styles, with a `§r` before each line
    break, so that every line starts unstyled. Codes it does not show are
    not kept, such as a `§x` hex colour (no hex in this editor). When the
    value has such codes, the editor says so under the text box and points
    to raw mode.
  - a raw mode that shows and edits the value with its codes, all of them
    kept. There, each button inserts its code at the cursor.
  - a preview: the server name and the MOTD's first two lines, on black,
    with text that has no colour in the list's grey. Obfuscated text cycles
    random glyphs (it stays still under reduced motion), and a screen
    reader gets the text itself. Where it wraps a long line is close to the
    client's, not the same: the font differs.

  The codes are read by the relay's rules ([`../app/RELAY.md`](../app/RELAY.md)
  Section 7), and one case table pins both readers. The API writes the
  value into `server.properties` as `\uXXXX` escapes, which pre-1.20 and
  1.20+ servers read alike.
- **Worker** (#4096). A card shown only to a platform admin who holds
  `server:update`; a member without the admin flag does not see it, and the
  page sends neither of its reads for them. It reads the pin from
  `GET …/{sid}/worker` and the fleet from `GET /workers`, and renders once
  both have answered. Its select offers Automatic and each listed Worker, by
  short id, status and `assigned / max` load. A pin that `/workers` does not
  list still shows as the selected option, as `<short id> (not connected)`,
  and so does a choice not applied yet whose Worker leaves the list.
  Apply sends `PUT …/{sid}/worker` with `{worker_id}`, `null` for Automatic.
  It is held, with the reason, unless the server is at rest and released
  (6.4): "stop the server" while it is not at rest, the release reason while a
  Worker is still assigned.
- Danger zone: delete server (typed confirm; held until the server is at rest
  with no Worker assigned, 6.4; while `final_snapshot_failure` is set, the
  dialog says the delete loses the changes since the last snapshot, #6248),
  export ZIP (needs the server at rest, and held with the release
  reason while a Worker is still assigned, 6.4). The export's description says
  the ZIP holds the server's schedules only for a user who can view them
  (`schedule:read`, #4988).

### 6.10 Community settings
- A community that is not in the caller's list, a deleted one say, shows as not
  found, as on the dashboard (#5514). So does one whose read answers 404
  (#5547), by the rule of the server page (6.4): until a read succeeds, and with
  the cached copy dropped (#5590). A delete that ends after the user has left
  the page moves nobody, as on the server page (6.4, #5587).
- The page needs no permission of its own: each tab renders from its own (7.3).
  A member without `community:read` sees the community under its name in
  `GET /communities`, and a tab they may not read says that they lack the
  permission (#5668).
- **Members**: table (username, roles as chips); add-member dialog by exact
  username (`POST …/members {username}` — no-match is a 422
  `user_not_found` rejection, same as an unknown `user_id`, already-member is
  409 `already_member`); role chips editable inline; remove with confirm
  (explains grant/role revocation). A user who removes themselves then sees the
  community as not found, and the switcher drops it (#5628). A chip's × removes that role. The `+` opens
  a menu that checks the roles the member holds; toggling them changes nothing
  until **Apply**, and `+` again closes it without one. Either way a change is
  one `PUT …/members/{uid}/roles`, a swap of two roles included (#4097). The row
  shows the new roles at once and no list read follows a success. A refused
  change puts the old roles back, shows the error toast and reads the list
  again; the row's role controls are held only until the PUT is answered.
- **Roles**: list (preset Owner locked); editor = name + permission-matrix
  grouped by family (server/file/backup/schedule/member/role/grant/group/
  community/plugin/audit/session) with select-all per family. A name it sends over 100
  characters is an inline error before anything is sent (#4521); an unchanged
  name is not sent. Nor are unchanged permissions, so a rename never touches
  them; an edit refused with `409 permissions_changed` says that someone else
  changed the role, and the list is read again (#5667). The list is in creation
  order, so an edit moves no role
  (#4755).
- **Grants**: per-user list (user filter); create = pick member → pick server
  → pick permissions (restricted to the per-server resource families:
  server/file/backup/plugin/schedule).
- **Groups**: op/whitelist groups; player list (uuid + name) with add/remove;
  attached-servers list with attach/detach. A create or rename with a name over
  100 characters is an inline error before anything is sent (#4521). The
  player list is by name, case-insensitively, then by uuid, so an add or a
  remove moves no other player (#4755). The add-player form has a Username
  field with a **Look up** button, then a UUID field (#4984). Look up sends
  the trimmed name to `GET …/player-profiles/{username}` (Section 2.3), fills
  the UUID and rewrites the name in the account's own spelling; Add then posts
  the pair as before. Look up is disabled while the name is blank or a lookup
  runs. Editing the name after a lookup clears the UUID the lookup filled, so
  Add gets a looked-up pair or a typed one. The lookup finds Java Edition
  accounts only: offline-mode and Bedrock (Floodgate) UUIDs are typed by hand.
  A name outside `[A-Za-z0-9_]{1,16}` is not sent. It, and a
  `404 player_not_found`, show "no Java Edition account has this name", which
  adds that offline-mode and Bedrock players need their UUID typed. A
  `502 player_lookup_failed` shows "Mojang could not be reached". Either way
  the fields stay as typed. A lookup whose name was changed before the answer
  fills nothing and shows no 404 or 502 message.
- An action on a role, member, grant or group that another member has already
  removed (404 `not_found`) says that it no longer exists, closes the dialog of
  that item, and reads the list again (#5670), as in the Schedules tab (6.13).
  So does a new grant whose member or server is gone (#5731).
  The API answers the same 404 to a caller who is out of the community, so the
  page reads `GET /communities` before it says so. When the community is no
  longer in that list, the page says "not found" instead (#5703).
- **Audit**: filterable table (operation, actor, since/until, paging). The
  table names the actor and the operation, while their filters take the user id
  and the operation code. A row's time is a button that opens the row's details:
  both values as text, each with a button that applies it as the filter, beside
  the other filters applied. Focus then goes to that filter's input. An entry of
  the system has no actor to filter by (#5889). An entry with no actor names
  the system, except an `auth:` one: a failed sign-in, a refresh or a sign-out,
  whose user the API does not record
  ([`AUTH_API.md`](../app/AUTH_API.md) Section 6), names an unknown user
  (#6044).
- **General**: rename (a name over 100 characters shows an inline error and
  holds Save, #4521); delete (typed confirm; only with `community:delete`,
  which the Owner role carries and a custom role can carry too). A delete
  refused with 409 `community_has_servers` shows "delete this community's
  servers first" rather than the generic error (the admin Communities page
  does the same).

### 6.11 Account
- Profile (username/email) edit, password change (current + new + confirm),
  logout, delete account (typed confirm + password). Enter in the delete
  dialog's password field confirms, as its button does, once both are filled.
  An empty username, email, current password or new password, or a username
  or email the API trims to nothing, is an inline error before anything is
  sent (#4776).

### 6.12 Admin area
- **Overview**: worker count by status, the number of servers observed
  `running` from `GET /admin/servers/statistics` (#4805), global backup
  stats, jar-pool stats, and a Storage tile from `GET /storage/capacity`
  (#4151). The tile shows the free space, the total and the percent free, cut
  (not rounded) to one decimal, with a pill per level (`ok`, `low` at `warn`,
  `critical` at `low`, `unknown`) and the API's warn threshold; at `low` it
  names the refuse threshold instead: "Below <threshold>% free: scheduled
  backups are skipped". At `unknown` it shows no figures, only "No reading
  since <time>", or "No reading yet". On a backend with no
  probe it reads "Not measured on this storage backend". The capacity request
  is not part of the page's loading and error states: while it loads the tile
  reads "Loading…", and if the first load fails the tile reads "Could not load
  the free space" and the rest of the Overview still renders. Once a reading
  has loaded, a failed refresh keeps that reading and its pill (#1805).
- **Storage banner** (#4151): for platform admins only, every page of the
  shell, which is every page but sign-in, registration and the not-found page,
  shows a banner under the top bar while `GET /storage/capacity` answers
  `warn`: "Storage is running low: below <threshold>% free", with the API's
  warn threshold and a link to the Overview. At `low` it reads "Storage is
  critically low: below <threshold>% free. Scheduled backups are skipped.",
  with the refuse threshold. The shell requests the endpoint
  once the current user is known to be a platform admin, then every 60 s; a
  non-admin never requests it. The banner shows nothing at `ok` and at
  `unknown`. It also shows nothing while the last request failed, even after an
  earlier `warn` or `low`, and the rest of the shell still renders.
- **Users**: paginated table (username, email, active, admin flag,
  created_at); actions: deactivate/reactivate, grant/revoke admin, delete.
  In the create dialog, an empty username, email or password, or a username
  or email the API trims to nothing, is an inline error before anything is
  sent (#4719).
- **Communities**: paginated table of all communities (name, id, member/server
  counts) from `GET /admin/communities`; provision dialog (name + initial owner
  user; a name over 100 characters is an inline error before anything is sent,
  #4521); delete a community (typed-confirm) via `DELETE /communities/{cid}`.
  Delete is disabled, with "delete its servers first", while the row's
  `server_count` is above zero; a 409 `community_has_servers` from a stale count
  still says the same. A row with servers offers **View servers** (#3275): a
  dialog listing them from `GET /admin/communities/{cid}/servers` (name, state
  pill), in name order, so that a stop moves no row (#5872), with Stop and
  Delete per server, offered where the member controls offer
  them: Stop as on a dashboard row (`actionApplies`), Delete held with the
  reason until the server is at rest with no Worker assigned, as in the
  server's danger zone (6.9), and a typed confirm on the server name. A stop reads `stopping` until it answers. A refused stop shows
  the member message (7.4), except `final_snapshot_refused`: a non-member admin
  cannot open the server's page, so the toast says the save is retried
  automatically, stopping again later retries it at once, and a community member
  who may stop the server can release it without saving (#4282). A server a
  Worker holds with its world torn names that Worker under its state and offers
  **Clear hold**, which sends `POST …/clear-torn-working-set` and says so in a
  toast, or that the clear failed (#3204). The dialog
  subscribes to no live stream (the community stream is membership-scoped): it
  refetches its list after each stop, delete or clear, and after a delete the
  counts on the page too. The
  cleanup procedure and what a deletion leaves in storage are in SECURITY.md
  Section 7.
- **Workers**: table (id, version, status incl. draining, drivers,
  assigned/max, cpu/mem, heartbeat age); drain/undrain toggle with confirm.
  The toggle follows `drained`, not the status: an offline Worker that is
  drained shows a `drained` tag beside its status and offers Undrain (#4804).
  A Worker with no cap (`max_servers` 0) shows its load as `assigned / ∞`, on
  this page and in the Overview's fleet table (#4540).
  Above the table, "API version: <version>" from `GET /version` (Section 2.4),
  polled with the table. A Worker is marked "not the API's release" beside its
  version when its version and the API's are both release tags (`vX.Y.Z` or
  `vX.Y.Z-rc.N`) and differ. Only a release deploy stamps a bare tag, and it
  rebuilds every component. A build of `main` reads `<tag>-N-g<sha>`, so the
  components a selective rebuild leaves on different commits are not marked
  ([`RELEASING.md`](../dev/RELEASING.md) Section 4.1). While the API's version
  loads, or when its first load fails, the line is absent and nothing is
  marked; a failed refresh keeps the last version.
- **Versions**: each type's version count and latest version, refresh button
  (all or one type); JAR pool stats + GC trigger showing reclaimed bytes. A pass that could not
  delete some JARs names their count in an error toast; a `409
  store_not_owned` says nothing was deleted and gives the steps of
  [`STORAGE.md`](../app/STORAGE.md) Section 4.3, with the API's `detail` under
  it (#3887). It first says to bring back a storage that is missing and
  restart the API. Before the first step it says what they lead to, the API's
  clean-ups deleting every file in the storage that the database does not
  list, and that they are only for a storage this database should own and
  no other dashboard uses (#5979).
- **Audit**: global log with community filter added. The rows open and filter
  as on the community's Audit tab (6.10).

### 6.13 Server detail — Schedules

The `#schedules` tab (numbered out of tab order so that 6.8–6.12 keep their
numbers): the UI for the general scheduler.

- Table: name, action, human-readable cadence ("Every N min/h" for an
  interval; for a cron of the form `M H * * D`, "Daily at HH:MM" or the days
  and the time, such as "Mon and Fri at HH:MM"; otherwise "Cron: " and the
  expression), timezone, enabled toggle, last-run and next-run timestamps
  (`next_run_at` is null — shown as "—" — while disabled).
- Times: every time on the tab is in the schedule's own zone, the one its
  cadence is in, and not the viewer's: the last and next run, the run
  history's started and finished, and the dialog's next-runs preview, which
  uses the zone chosen in the dialog. Each time shows the zone's short name
  in the viewer's locale, kept on one line: an abbreviation such as `EST` or
  `EDT` where the locale has one, and the UTC offset such as `GMT-5` where it
  has none. So the two passes of the hour that a DST change repeats read
  apart. The table's timezone column names the zone of its row's times; the
  run history and the preview each say "Times are in <zone>." above theirs.
- Create/edit dialog: name; action select (create only — the action is
  immutable; the edit dialog disables it and points at delete + recreate);
  cadence = interval (minutes/hours), Daily or Weekly (an hour and a minute,
  and for Weekly the days checked), or a cron expression; Daily and Weekly
  save the cron `M H * * D` they build, and a stored cron of that form opens
  in them; IANA timezone select
  over a fixed list (UTC, Asia/Tokyo, America/New_York, America/Chicago,
  America/Los_Angeles, Europe/London, Europe/Berlin), UTC on create and the
  stored zone on edit, a stored zone not in the list put first; command-line field only
  for the `command` action; warning-steps editor (≤5 `{offset_minutes 1–120,
  message}` rows) only for `stop`/`restart`; a "back up only while the server
  is running" checkbox only for `backup` (checked by default; prefilled from
  `only_when_running` on edit). API validation failures map to
  inline field errors via their typed 422 reasons (`invalid_cron`,
  `invalid_cadence`, `invalid_timezone`, `invalid_schedule_name`,
  `invalid_payload`) and the 409 duplicate name (`schedule_name_exists`). A
  name over 100 characters, or an interval past the API's maximum (shown in
  hours), is an inline error before anything is sent (#4521), and so is an
  empty name, or one the API trims to nothing (#4517), and a warning step
  with an empty message or an offset that is not a whole number from 1 to
  120 (#4781, #4853), and a Daily or Weekly hour or minute left blank (#6427).
  An edit sends only the fields the user changed, so it does not write an old
  value back over a change made since the dialog opened, such as another
  member's disabling of the schedule (#5710). A schedule stored with a longer
  name can likewise still have its other fields edited.
- Retention step (create only, #4084): a `backup` action on a server with no
  retention policy adds a retention select, keep-last-N prefilled with 7
  (editable; a whole number from 1 to 10,000, checked before anything is sent)
  or keep all,
  with a hint for the choice made. Under the keep-last-N hint, which says that
  the existing scheduled backups beyond N are deleted too, the Damaged and
  unknown-size line of the Backups tab shows (6.7). Keep-last-N prunes the
  server's existing scheduled backups beyond N as soon as it is set, so the
  step counts them from the backups list (`backup:read`), read since the
  dialog opened. A scheduled backup of unknown size is not counted, since the
  prune does not delete it (#4162). A list cached by the Backups tab
  counts only once read again, and a read that fails makes the count unknown
  again. When some would be deleted it says how many, and Create waits for an
  acknowledgement checkbox, asked again
  when the count or N changes, even if the count comes back to one
  confirmed before. While the list loads, a counting line replaces the
  count; without `backup:read` (also from the moment it is revoked during
  a read), or when the list fails, a generic line says it could not be
  counted. Either way the checkbox is still required; with nothing to prune
  there is none. The line describes the checkbox and is a polite live
  region (`role="status"`), mounted for as long as the step shows and empty
  while nothing is asked, so a line that changes once the step is up is
  announced: a count that arrives and unticks the box, or a refetch that
  finds backups to delete.
- Once the schedule is created, keep-last-N `PUT`s
  `{keep_last, only_if_unset: true}` to `…/{sid}/backups/retention`, so a
  policy set since the dialog read the server (from another session) is left
  in place: the `409 retention_already_set` that answers it is no error, and
  the success toast says the policy was kept (#4168). Keep all sends nothing.
  After any retention attempt the server, the backups list and its statistics
  are refetched, so the keep-all warning follows what the server holds, even
  after a write reported as failed that had landed. The `PUT` answers before
  its prune ends (#4168), so the refetched list can still hold backups the
  prune has yet to delete; a later read shows them gone. A failed retention
  write does not undo the schedule: the dialog closes on it and an error toast
  says the policy was not set (a 403 also refreshes the capabilities, 7.3).
  Creating a backup schedule already needs `backup:schedule`, the endpoint's
  permission. Editing, and a server that has a policy, show no step.
- Keep-all warning: the Backups tab's warning (6.7) also shows above this
  table, under the same condition; for a member with `backup:read` and
  `backup:schedule` it links to the Backups tab, where the retention editor
  is. A member with `backup:read` but without `schedule:read` gets it above
  the message that schedules cannot be viewed (#4167). Every schedule write
  from this tab reads the server again, so the warning follows it without
  waiting on the status frame.
- Delete: confirm dialog (run history cascades away with the schedule).
- A delete, toggle or edit answering 404 `not_found` (another member deleted
  the schedule) says the schedule no longer exists, closes the edit dialog,
  and reads the list again (#4530).
- Run history: per-schedule dialog, newest first — outcome badge
  (`success`/`failure`/`skipped`/`unknown`), sanitized detail, started/finished
  timestamps. Capped at 50 rows per schedule server-side. An `unknown` run is an
  action whose result the host did not confirm (issues #3660, #3781): it gets
  its own amber badge, and in place of the detail the row says the action may
  have run or may still take effect, so it is not read as a failure. A backup
  skipped because the store of its stopped server has not changed since the
  server's newest scheduled backup shows the detail `unchanged` (CONFIGURATION.md Section 5.14, #4083),
  shown as sent like the other skip reasons. So does a backup skipped because
  the store is below 10% free, with the detail `storage low` (#4151).
- Permission gating (7.3): the tab body needs `schedule:read`; writes are
  two-layer — `schedule:manage` **and** the action's own permission gates the
  create button's action options and each row's edit/toggle/delete
  (anti-escalation, write-time only). A `schedule:read`-only member gets a
  read-only view (run history stays available).
- Failure surfacing: `schedule_failed` NOTIFICATION frames from the community
  events socket (7.2, 2.6) render as error toasts while the dashboard is
  open, and the `schedule_recovered` frame that ends them as a success
  toast, which closes on its own (7.4). A `schedule_skipped` frame, a backup
  skipped for a low store and sent once for a run of them (#4151), renders as
  an error toast too. The
  UI words each from the frame's action and outcome, in the viewer's
  language: "Scheduled <action> failed", for an `unknown` outcome "Scheduled
  <action>: outcome unknown" (not "failed": the action may have run),
  "Scheduled <action> recovered", and "Scheduled <action> skipped". The
  frame's sanitized detail, the API's English text, is the toast's line under
  the message (7.4): `storage low` for a skip. Each names its
  server, and a failure collapses only with the same notice about that server,
  as lifecycle toasts do (7.4); a notice about a server the dashboard's list
  does not hold yet shows unnamed, still apart per server.

### 6.14 Server detail — Plugins

The `#plugins` tab (numbered out of tab order so that 6.8–6.13 keep their
numbers): plugin/mod content management for a server. The tab label
and every content noun are loader-aware — **Plugins** for Paper, **Mods** for
Fabric/Forge/NeoForge — and the whole tab is **hidden for `vanilla`** (no
backend support; the tab body also self-guards with an "unsupported" notice).

- Installed list (`GET …/plugins`): a table of name (with an "update available"
  badge when a newer catalog version exists, from `GET …/plugins/updates`),
  version, source badge (`modrinth` / `local`), status pill
  (enabled / disabled), size, and — for mod loaders only — a **Runs on** column
  (`both` / `server` / `client`), editable with `plugin:manage`
  (`POST …/plugins/{id}/side`). A side picked there is sent by an **Apply**
  button, which the row shows while the pick differs from the saved side: an
  arrow key on the closed select changes the pick at every press (#5888). The
  focus then goes back to the select. An empty list shows a "none installed" row.
- Per-row actions (`plugin:manage`): enable / disable
  (`POST …/plugins/{id}/enable` · `/disable`), update to the offered catalog
  version (`POST …/plugins/{id}/update`), remove (`DELETE …/plugins/{id}`, plain
  confirm dialog), and — for Modrinth-sourced rows — a **Dependencies** expander
  (`GET …/plugins/{id}/dependencies`) listing each dependency as
  required/optional and installed/missing. A project that the version marks
  incompatible is listed as such, and is a problem when it is installed and not
  when it is absent. An embedded one, which is inside the jar, is listed as
  included, with no installed/missing state (#5580). A dependency is installed when a
  plugin on the server is that catalog project, or provides a mod id equal to
  the project's id or slug, as a jar uploaded by hand may (#4742, #4915).
  The expander takes the slug from its own catalog lookup of the dependency's
  project, not from the slug a plugin stored at install. When that lookup
  fails, a plugin that matches the project only by its stored slug reads as
  missing here, while the checklist and Resolve find it (#4915).
- Install (`plugin:manage`): local `.jar` upload with a progress bar
  (`POST …/plugins`, multipart); **Browse** opens the Modrinth catalog modal — a
  debounced search (`GET …/catalog/search`) whose hits open a project detail
  view with a per-version install picker (`POST …/catalog/install`) that marks
  the already-installed version. For a project already installed, every other
  version offers **Update** instead, which is the row's update
  (`POST …/plugins/{id}/update`) to that version, older ones included: the
  catalog install refuses a second version of an installed project with 409
  `plugin_already_exists`.
- Dependency health: a validation checklist under the table
  (`GET …/plugins/validate`) flags missing dependencies, unsatisfied
  version ranges, conflicts, and MC-version mismatches, or shows an all-clear
  line. An enabled plugin's dependency that only disabled plugins provide reads
  as installed but disabled (#4744). One that only plugins with side `client`
  provide reads as missing, unless the plugin that needs it is `client` too
  (#5456); its **Runs on** control puts the jar on the server. **Resolve** (`POST …/plugins/resolve` →
  `…/resolve/apply`) plans and then auto-imports the missing Modrinth
  dependencies; its dialog names, apart, each disabled plugin to enable, each `client`
  plugin to set to **Both**, and each plugin to update or replace
  because its version is outside a required range.
  The checklist makes no catalog request, so it knows a catalog dependency's
  slug only when a plugin on the server stored it at install, and a catalog
  lookup that failed there stored none. When no plugin stored the project's
  slug, a plugin that matches the project only by its slug, such as a jar
  uploaded by hand whose mod id is the slug, does not count: the checklist
  lists the dependency as missing, not as installed but disabled, whether
  that plugin is enabled or disabled. Resolve looks the project up in the
  catalog, so it can see that plugin: when the lookup returns the project
  with a version for the server, Resolve finds the plugin by the slug and
  plans the dependency `already_satisfied` or `needs_enable`. The
  Dependencies expander, which looks the project up too, shows it installed
  when its own lookup returns the project (#4915).
- Client modpack (mod loaders only): when at least one enabled mod is
  client-relevant (side `client` / `both`), a **Download client modpack** button
  bundles them (`GET …/client-mods/download`; response headers and the
  `HEAD` metadata probe are in the Section 2.7 inventory row). On a Fabric or
  Forge server, the types the route names a loader for, a **Download .mrpack**
  button beside it saves the same mods as `<server name>.mrpack`
  (`GET …/client-mods/mrpack`, #4990), with the same size cap and error toasts.
  A `503 catalog_unavailable`, the loader version the route could not resolve,
  has its own toast. Either download answers
  `404 not_found` both when the server is gone and when the caller is no longer
  a member of its community, without telling them apart (REQUIREMENTS.md
  Section 6.4). Its toast says the server no longer exists or the user no
  longer has access to it, rather than that a mod was not found (#5102).
  Either download answers `503 seed_failed` while a backup restore or a plugin
  change owes its steps (Section 2.7 inventory rows). Its toast says that nothing
  was downloaded because such a change has not finished, and that starting the
  server or retrying the restore finishes it (#6375).
  The toast of a `409 plugin_jar_missing` names every mod in its `plugins`, and
  each one's row is marked **File missing** (#5836). The marks show what the
  last download found, not a check of the jars: they go at the next download
  and when the user leaves the tab, and a mod's own goes when it is updated or
  removed. A side change keeps the mark, even one that stores the jar.
- Bedrock hint: on a Paper server, when the deployment's Bedrock gate is on
  (`/meta`'s `bedrock_enabled`, Section 2.4) and a Geyser plugin is installed, an
  inline note links to Floodgate setup.
- Server-state gating: reads render anytime, but **every mutation requires the
  server at rest** (`desired_state` stopped and `observed_state` one of
  stopped / crashed / unknown) **and released** (no Worker assigned, 6.4).
  While not at rest, or at rest with a Worker still assigned, a notice names
  which, and all install / enable / disable / update / remove / side /
  resolve controls are disabled; a server-busy API reason (e.g.
  `server_unsettled`) surfaces as an error toast.
- Permission gating (7.3): the tab body needs `plugin:read` (a member without it
  sees a short notice); every mutation control — install, enable / disable,
  update, remove, side, and Resolve — needs `plugin:manage`, and the per-row
  action buttons render only with it. The **Download client modpack** and
  **Download .mrpack** buttons are read-only actions and render independently of
  `plugin:manage` (any reader on a mod-loader server with an enabled
  client-relevant mod sees the first, and on a Fabric or Forge one the second).

### 6.15 Resource packs

The `/resource-packs` page: the global resource pack library (2.5), outside
any community. A server's pack is assigned on its Settings tab (6.9).

- Table (`GET /resource-packs`): name (the display name), filename, size,
  SHA-1 (its first 8 characters, the whole hash as the tooltip), uploaded
  time, and uploader (the user's shortened id, the whole id as the tooltip).
  An empty library says "No resource packs yet." A failed first load says so
  in the table's place; a failed refetch keeps the list already loaded.
- Download, on every row: the authenticated download
  (`GET /resource-packs/{id}/download`, Section 7.1), saved under the pack's
  filename.
- Upload pack, in the page head, renders only when the list's `can_upload` is
  `true` (7.3), so not while the list loads or when its first load failed.
  Its dialog takes a display name and a `.zip` file; Upload stays disabled
  until the name, trimmed, is not empty and a file is picked, and the name is
  sent trimmed. A file over 256 MiB is refused with a toast before anything is
  sent. The upload shows a progress bar with Cancel, as the Files tab's do
  (6.6). On success the dialog closes, a toast says so and the list is read
  again.
- Delete renders on the packs the caller uploaded, and on every pack for a
  platform administrator: a typed confirm on the pack's display name. The
  dialog says that a pack assigned to a server cannot be deleted, and a
  `409 resource_pack_in_use` says so in a toast.
- Refusals: a 403 gets the permission toast (7.4). `storage_unavailable`,
  `invalid_filename`, `filename_not_zip`, `invalid_resource_pack`,
  `invalid_display_name`, `upload_busy`, `insufficient_storage` and
  `resource_pack_store_unavailable` each get a message that names the cause,
  and a 413 with no reason says a proxy refused the upload as too large
  (Section 2.3). An upload refused for a session the client's one refresh
  could not renew says the session expired. A download or delete of a pack
  deleted meanwhile (`404 not_found`) says the pack no longer exists and reads
  the list again. Any other refusal says which action failed.

## 7. Cross-cutting concerns

### 7.1 Auth/session lifecycle
- The API-side contract these notes consume — endpoint status codes, the
  body-vs-cookie transport rules, and the refresh reuse grace window the
  single-flight mutex below guards against — is documented in
  [`AUTH_API.md`](../app/AUTH_API.md).
- Access token (short-lived; ~900 s in the live deployment) kept in memory
  only. Refresh token in an **httpOnly cookie** set by the API on login
  (`Secure; SameSite=Strict; Path=/api/auth`) — never readable by JS; carried by
  the API's cookie transport (AUTH_API.md Section 3). Transparent refresh on 401 +
  single-flight refresh mutex; hard logout on refresh failure. A
  `413 credential_required_for_body` (Section 2.3, "A body sent without a
  credential") is the 401 of a large body and is treated the same way: one
  refresh, then the same request — the JSON string or `FormData` it sent — once
  more. Before it sends a body past 64 KiB, the client refreshes first if the
  access token has expired or expires within 30 seconds (read from the token's
  `exp` claim, unverified), so a large upload is not refused while it is still
  being sent; the retry stays as the backstop. Page reload
  (bootstrap) re-establishes the session via the **non-rotating**
  `POST /api/auth/session` probe — it exchanges the cookie for an access token
  without rotating the refresh token, so a reload / F5 storm can never race an
  in-flight rotation and leave a revoked predecessor cookie in the jar (the
  torn-rotation logout). Rotation stays on the transparent
  `POST /api/auth/refresh` (the in-session 401-retry path), where reuse-detection
  still applies; a mid-session refresh failure hard-logs-out only when the
  server's response is auth-definitive (401 or 403 — a genuinely expired /
  revoked session). Transient failures — network errors, proxy 5xx, or garbled
  bodies — do not end the session; the original request surfaces its own error
  to the caller so the user can retry. Logout and sign-in each start a new
  session epoch: a refresh or bootstrap result that crosses that boundary is
  discarded wherever it would take effect — it stores no token, sets no session
  status, and neither a rejection nor the late answer of a logout (#5631) logs
  out the newer session — a 401 retry
  (REST, upload, download) happens only while the session the request was sent
  under is still current, and the single-flight mutex is scoped to one epoch.
  This is what the webui's JS guarantees: a stale response's access token is
  never adopted, a stale rejection never logs the newer session out, and a
  stale 401 is never retried as the newer user. The refresh cookie is shared by
  every tab, so a refresh may answer for another user, who has signed in in
  another tab since. The token's `sub` claim says so: the tab does not adopt
  the token or send the request again, and ends its own session as a logout
  does, without ending the other user's (#5588). Nor does Log out in such a tab: it
  sends the tab's user, and the API leaves another user's session and cookie alone
  (#5633). The httpOnly refresh cookie a
  late response sets is applied by the browser and is outside the webui's
  control; the API makes it harmless instead: logout revokes the session's whole
  rotation chain, so a successor delivered after logout is already dead and the
  newer session is at worst signed out, never authenticated as the previous user
  (AUTH_API.md Section 4). A session that expires while the user's own logout
  is on its way ends as that logout (#5631). When a session ends, by a logout or
  an expiry,
  nothing of it shows or acts any more (#5586): the query cache and the toasts
  are emptied, every upload still being sent is cancelled, and the answer of a
  request still in flight is dropped, a failure included, so it shows no toast,
  opens no page and writes nothing to the cache. So is other work a page still
  waits for: a bulk download whose ZIP is being built is not saved, and a
  dropped folder that is being read is not uploaded.
- WS connections carry the access token in the `Sec-WebSocket-Protocol`
  subprotocol header (`["access_token", "<jwt>"]`); on token
  rotation, sockets are reconnected (reconnect-on-rotate chosen). A socket
  closed with 4419 (its token expired, Section 2.6) or 4401 (its token is no
  longer accepted mid-stream, Section 2.6) is not retried with that token: the
  client refreshes through the same single-flight refresh the 401 retry uses,
  and the rotation reconnects it. A transient refresh failure retries the
  refresh on the reconnect backoff; an auth-definitive one hard-logs-out,
  exactly as for REST — which is how a deactivated or deleted user with an
  open dashboard ends up signed out rather than reconnecting forever.
  The rest of the WS close policy:
  - **4403 / 4404 mid-stream** (a grant or permission revoked, the member
    removed, the server or community deleted): not an auth problem, so no
    refresh, and every reconnect would be refused at the handshake. The
    client stops reconnecting and resets the page's resource query —
    the server detail, or the dashboard's servers list (refetching the
    communities list too, which drops a community the user left) — so the
    page shows its own no-access / not-found state instead of a cached copy.
    It connects again once a read of that resource succeeds, which says that
    the user has access again (#5510, #5629).
    The dashboard treats a 403 or a 404 on its servers list as the same loss,
    since the API runs the same two checks for both.
  - **1013** (Try Again Later: the API's database could not answer, Section
    2.6) and any other close: an ordinary backoff reconnect with the same token.
  - **Repeated failed handshakes.** A handshake the API refuses reaches the
    browser as a bare 1006, the same as a network failure. After 3 consecutive
    handshakes that fail before opening, the client makes one authenticated
    REST read gated like the socket, through the shared API client: the
    server read (`GET /communities/{cid}/servers/{sid}`) for the per-server
    stream, the caller's permissions (`GET /communities/{cid}/me/permissions`,
    membership-gated) for the community stream. The permissions read answers
    200 to any member, so the client applies the community stream's gate to
    it: community-level `server:read`, i.e. the code in `permissions` (the
    member's roles); a per-server grant does not count, exactly as in the
    API's check (Section 7.3 resolution with no resource). A member without it
    is treated like a 403. A 401 goes through the
    transparent refresh like any REST 401 — a rotated token reconnects the
    socket, an auth-definitive failure hard-logs-out; a 403 / 404 stops the
    client as above; success, a network error or a 5xx keeps the backoff. The
    count restarts after each probe and on every successful open, so the probe
    adds one REST read per three reconnect attempts. The pages read on their
    own too while the socket is down: the server page refetches the server at
    the drop and after every failed attempt, each read retried as any failed
    read is (Section 7.4), and the dashboard polls its servers list every 10s
    (Section 6.2).
- **Authenticated downloads.** An in-memory access token cannot ride a plain
  `<a href>`, so single-file / resource-pack / plugin downloads fetch the URL
  with the Authorization header and buffer the response as a Blob, capped at
  512 MiB to bound memory. **Backup archives, server exports and directory ZIPs
  are the exception**: they run to multiple GB, so the tab mints a short-lived
  self-authenticating URL (`POST …/backups/{bid}/download-grant`,
  `POST …/{sid}/export/download-grant` and
  `POST …/{sid}/files/download-grant?path=…` — all with the
  `auth.token.download_grant_ttl_seconds` TTL, 30 s by default) and clicks
  an `<a download>` at it — same-origin (7.7), so the browser saves the
  response natively with no size ceiling and no bytes read by the application.
  A directory takes the grant only when it is downloaded on its own: one in a
  multi-item bulk download is buffered with the rest of the selection, under
  the bulk ZIP's 512 MiB total (Section 6.6).
  The grant is minted on click, never on render or on selection, and the
  `download` attribute names the file — redundant but harmless, since every
  download response (backups, server exports, directory ZIPs, resource packs
  and plugins) sends a `Content-Disposition`. A
  **single file deliberately stays on the capped fetch** even though it shares
  the download route with a directory: the API declares its `Content-Length`
  whenever the size resolves from the parent listing, so an oversize one is
  rejected up front with the too-large toast (and when it does not resolve, the
  response falls back to chunked and the byte counter still caps it), whereas
  the anchor path would save the error document under the intended filename.
  Mint-time failures (403 / 404, 409 `server_unsettled` off the at-rest
  precondition, 409 `export_metadata_too_large`, `export_too_many_schedules`,
  `export_too_many_files` and `export_too_large` for an export the import
  would refuse, 409 `server_busy`, 503 `seed_failed` and
  `bedrock_port_range_exhausted` for an interrupted restore or plugin change
  that the mint could not finish, and 503
  `storage_unavailable` in a store outage) surface as
  toasts; once the click is handed off, the browser's
  download manager owns progress and errors — for an incrementally built zip
  that means bytes-so-far with no total, since there is no `Content-Length`.
  The tab does nothing further to keep such a download alive: redeeming the grant
  sets an `HttpOnly` download cookie the tab cannot see, and the browser's own
  retry of an interrupted transfer authenticates with that (AUTH_API.md
  Section 3). It is scoped to the one download's URL path, so it is never
  attached to an API call the SPA makes, and JS never reads it — the SPA's session
  model (in-memory access token, refresh cookie on `/api/auth`) is untouched.

### 7.2 Real-time strategy
- One WS per open server-detail page + one community WS for the dashboard.
- Reconnect with exponential backoff + jitter; resubscribe on open; banner
  shows degraded mode; REST polling fallback for status only.
- Converge from the `snapshot` frame (Section 2.6) on every (re)connect and
  after every `gap` that dropped status; the one-shot REST refetch on
  reopen / `gap` stays as a belt-and-suspenders reconcile.
- A live state (status or snapshot frame) outlives the REST reads of the query
  it patches: received before the query has loaded, or while a read is in
  flight, it is re-applied when the response lands, unless the request of the
  attempt that produced the response (retries included) started after the
  frame arrived — then the response is the newer truth (it can carry a change
  no frame announced). A settings save's response is shown at once, ordered as
  a read that started with the save's request, and refetched behind (#4097).
  The observed and the desired state are ordered against
  a read separately, as different frames carry them. The dashboard reconciles
  the server set the same way:
  a live server missing from the landed list, or a listed server missing from
  a newer snapshot, triggers one list refetch, and so does a `servers` frame
  newer than the landed list for a created server it lacks or a deleted one
  it still holds.

### 7.3 Permission-driven rendering
- Capabilities come from `GET /communities/{cid}/me/permissions`:
  fetched on community switch, and fetched again when a component that reads
  them mounts, when the browser tab becomes visible again or the network
  returns, on a 403 (the set may have changed since the last fetch), and after a
  change of a role, or of the caller's own roles, in the community settings
  (#5671).
  Controls render from
  `permissions ∪ (matching resource grant)`. That set never holds a
  platform-axis code: roles cannot carry one, and an admin's set is computed
  as any member's. So a control that needs `worker:manage`, the Settings
  tab's Worker card (6.9), renders from the `is_platform_admin` flag of
  `GET /users/me` instead. The resource-pack upload needs `server:update`
  through a role in any community, which no one community's set shows, so the
  Resource packs page's Upload renders from the `can_upload` flag of
  `GET /resource-packs` (2.5).
- Only a loaded set denies (#5997). What the set decides waits for it: while
  it loads, its place shows a loading line, and after a failed read "Could not
  load your permissions." with a Retry that reads it again. That place is the
  whole create wizard; the Files, Backups, Schedules, Plugins and Players tabs
  of the server page; the Members, Roles, Grants, Groups and Audit log tabs of
  the community settings; and the create hint of an empty dashboard. Each is
  nothing but what the set lets the caller do or see. Everything else renders
  as it would with any set: the dashboard's server list, the server page's
  header, Overview, Console and Settings, and the community settings' General
  tab. Their controls, the sidebar's Create server link included, stay hidden,
  or held, until a loaded set allows them. A failed refetch keeps the set already
  loaded. The admin area treats the `is_platform_admin` flag the same way:
  after a failed `GET /users/me` it says "Could not load your account." with a
  Retry, and only a loaded user who is not an admin is told the area is for
  platform administrators.
- Every denied action is still handled at response time (403 toast "you lack
  server:start", named from the `permission` extension member — see 7.4; 404
  treated as nonexistence per the no-existence-signal posture). UI never invents
  authority; failures degrade politely.

### 7.4 Errors & confirmations
- Every API error is RFC 9457 `application/problem+json`: one body shape with
  `type`, `title`, `status`, and a `reason` extension member. The machine code
  is both the terminal segment of the `type` URI (`urn:mcsd:error:<reason>`) and
  the `reason` field — the client switches on `reason`. Request-validation
  failures (422) use `reason: "validation_error"` and carry the per-field list
  in an `errors` extension member. A 403 permission denial keeps
  `reason: "forbidden"` and carries the required permission code in a
  `permission` extension member, which the client names in the denial toast
  (7.3). A 403 `permission_ceiling`, the answer to a role, a grant or a role
  assignment that would confer more than the caller holds, lists the codes the
  caller lacks in `permissions`. The toast names them, and the role editor and
  the New grant dialog stay open as filled in, so the caller can clear those
  (#5669). A lifecycle 503 `worker_unavailable` may carry a `worker_state`
  member, and a start's 503 `no_eligible_worker` and 409
  `pinned_worker_unavailable` carry one (below).
  The client branches on exactly this shape — one body, one
  machine code, on every endpoint. The auth endpoints' reason codes and the
  `permission` and `worker_state` members are enumerated in
  [`AUTH_API.md`](../app/AUTH_API.md) Section 2.
- API error surfaced via toast + inline field errors (422 `errors` list).
- **Inline form errors.** An inline error is a `role="alert"`, so a screen
  reader announces it when it appears. Each field it is about has `aria-invalid`
  and names the error in `aria-describedby`; an error no field can mend, such as
  an outage, is tied to none. One that shows while the user is still filling the
  form in, with no mistake made yet, is no alert and marks no field as invalid:
  it only describes its field. The schedule preview's refusal is one until the
  submit, and so is "Select at least one day" until a day has been picked. A
  field the API requires has `required` or
  `aria-required`. A field whose `<label>` also wraps its error has an
  `aria-label`, or the error would become part of the field's name. The shared
  piece is `FieldError.tsx`. In the role, grant and schedule dialogs, an error
  about a field shows with it: the role's name error under the name, the
  grant's errors under the member and server pickers. A refused submit there
  scrolls the dialog's body, only as far as it takes, to show the error with
  the first field it describes, top edge included, wherever the user had
  scrolled to; the error alone when the two do not fit. Only the body scrolls,
  by its own scroll position, as the toast stack does (`Modal.tsx`,
  `revealAlert`).
- **Outcome of a read.** The Browse Modrinth dialog, the wizard's
  modpack search, the Dependencies panel, the dependency plan and the audit log
  each have a `role="status"` line that stays mounted from the loading text to
  the outcome: empty, or a count, visually hidden where the page itself shows
  what was found. The list is no live region.
  Their load error is a `role="alert"`; the plan's is not, because its toast
  announces it. The shared piece is `QueryStatus.tsx`.
- **Database outages.** A 503 `database_unavailable`, which any request can
  answer while the API's database is down ([`AUTH_API.md`](../app/AUTH_API.md)
  Section 2), has one shared message that names the database and asks to try
  again shortly. The Files, Players and Backups tabs, whose bare 503 names the
  server agent, and the lifecycle toasts map it by reason first, so the agent is
  not blamed, and the Plugins tab maps it too; elsewhere it takes the page's generic message. The
  client adds no retry of its own: a query retries a 5xx as any query does.
- **Toast timing.** An error toast stays until it is dismissed or the session
  ends (Section 7.1), since many errors name a remedy to act on. Any other
  toast closes on its own after 2 s plus 100 ms per character of its message,
  clamped to 3.2–12 s. It counts characters, not words, because Japanese has no
  word breaks; about 10 characters a second suits Japanese and leaves English
  time to spare. The pointer or keyboard focus anywhere in the toast stack
  pauses every countdown, so no toast closes or slides out from under the one
  being read; each resumes with the time it had left. Keyboard focus is focus
  the browser shows (`:focus-visible`): the focus a click or a tap leaves on a
  dismiss button shows none and does not pause the stack, and a pointer dismiss
  sends focus back out of the stack (Toast focus, below), so the other toasts
  keep counting down. On a touch screen only a finger held on the stack pauses
  it, since a touch pointer leaves when the finger lifts.
- **Toast accessibility.** An error toast is a `role="alert"`, any other a
  `role="status"`, with no explicit `aria-live`: the role already sets it, and
  repeating it double-announces in VoiceOver. The dismiss button is in the tab
  order and at least 24×24 px, and Escape dismisses the toast whose button has
  focus. The button is described by its toast's message, so it reads as more
  than "Close", the name the modal's backdrop shares.
- **Control focus.** A page control that becomes disabled while it holds the
  focus, as while the request it sent runs, keeps the focus: it is
  `aria-disabled` and ignores its use, and becomes natively disabled only once
  the focus leaves it. So the next Tab goes on from it, and it can be pressed
  again as soon as it is ready. `ActionControl.tsx` has the button, the checkbox
  and the select that do this, in a dialog's list too, as the Stop of a server
  in the admin Servers dialog. A dialog's own submit button is not one: it hands
  the focus to the dialog, or closes it (Modal focus, below). A dialog that
  closes hands the focus back to the control that opened it, also when its
  request has just disabled that control. A plugin row that goes while it holds
  the focus hands it to the next row's Remove, else the one before, else the
  toolbar. The resolve dialog's Retry hands it to the region that shows the
  plan. A picked modpack in the create wizard and its "Back to search" hand it
  to the region that shows the versions or the search. Each region is a
  group with a name that stays as its content changes.
- **Modal focus.** While a modal is open, Tab keeps focus in the topmost
  dialog and the toast stack. A Tab that lands focus anywhere else, such as
  the page behind or a dialog below, is pulled back by the topmost dialog to
  the dialog's first control, or its last after Shift+Tab, or to the dialog
  itself when it has none; the pulled-to control may scroll into view inside
  the dialog, and the page's scroll that Tab made is undone (a scroller of its
  own on the page is not). So Tab never walks the page behind. A Tab counts
  only until it has moved focus: its first focus move uses it up, and its
  keyup or a 0 ms timer ends it when it moves none. Focus that a script or the
  pointer moves outside after that is left there, even while the Tab's key is
  still down, so a confirm can close its dialog and focus the control behind
  it in any order; the next Tab from there enters the dialog at its first
  control, or its last after Shift+Tab. Tab from the page body is the
  browser's: after a focused control is removed it goes on from where that
  control was, and after a click on a toast's text it goes to that toast's
  dismiss button. A control disabled while it holds focus, as a confirm button
  is while its action runs, hands focus to the dialog itself without
  scrolling, and focus does not go back when the control is enabled again.
  Only that loss moves focus, so focus moves at most once per confirm, not on
  every busy toggle, and a screen reader is not given the dialog to announce
  anew each time. A scroller the browser stops Tab on counts as a control at
  its place: Chromium does so while its content overflows and nothing in it
  takes Tab, as with a `.modal-body` whose controls are all disabled, or a
  list nested in it that scrolls on its own. The trap looks for one only in a
  `.modal-body` with no control in it. A browser that does not stop Tab on
  such a scroller runs past it, as Chromium does past a disabled scrolling
  textarea; a Tab that runs out of the dialog that way goes on from the
  scroller in its direction, to the scroller itself if it takes focus, else
  to the next stop that does, a toast included, rather than back to the
  dialog's start or end.
- **Keys behind a modal.** While a modal is open, the page behind it acts on
  no key: the Files tab's shortcuts do nothing, and a menu or popover outside
  the topmost dialog leaves Escape to the dialog. So a key never acts on a
  selection or a menu the dialog hides. The dialog hears a key after every
  listener on the page, so the dialog is still open when the Files tab sees
  it, and it marks the Escape that closes it as handled. The Files tab's
  Escape clears the selection only when nothing has handled it, so an Escape
  the stop menu handled, with focus in the menu or outside it, keeps the
  selection even when the menu has closed before the tab sees the key. Inside
  the topmost dialog, Escape closes only the innermost layer: a popover open
  in it closes and marks the Escape handled, and the dialog leaves a handled
  Escape alone, so the next Escape closes the dialog.
- **Keys behind a menu.** While a page menu is open (the Files tab's context
  menu, the stop menu), the Files tab's shortcuts do nothing, so a key never
  acts on the listing behind the menu. The menu's own keys still work.
- **Keys an IME takes.** Every key handler leaves a key pressed while an
  input method composes text (`isComposing`, or the `keyCode` 229 some
  browsers send instead) to the IME, and does not prevent it. An IME composes
  only in a field, so this concerns the handlers on a field and those on the
  document or the window, which hear its keys; one on a button, a tab or a
  column header hears none. So an Escape that cancels a conversion in a
  dialog field does not close the modal, and none closes a popover, a menu
  or a toast, or clears the Files selection. An Enter that confirms a
  conversion does not send the console's command or commit the dashboard's
  search, and ↑/↓ that pick a candidate do not recall console history. A Tab
  at the edge of a modal's focus trap is not taken over; one the browser runs
  out of the dialog all the same is pulled back like any other. The stop
  menu's keys and the Files tab's shortcuts ignore such a key too.
- **Type-ahead and shortcuts.** The stop menu's type-ahead skips a letter
  pressed with Ctrl, Meta or Alt, so the browser's own shortcut, such as
  Ctrl+F's find, still works. A letter typed with Shift still types ahead.
- **Toast focus.** While a modal is open, its focus trap runs on through the
  toast stack, so an error raised over it is reachable by keyboard: Tab past
  the dialog's last control reaches the first toast, Tab past the last toast
  wraps to the dialog's first control, and Shift+Tab runs the same cycle
  backwards. The stack stays outside the dialog, so a toast is never moved and
  announced again. Escape on a toast dismisses only that toast; Escape anywhere
  else in the modal closes a popover open in it first, then the modal. When a
  toast holding keyboard focus goes, dismissed, timed out or dropped by the
  stack cap, focus moves to the next toast's dismiss button, or the one before
  when it was the last. With no toast left, focus returns to the element it
  came into the stack from, unless that is behind an open modal; failing that,
  to the open modal, or else to the page's `main` region. A toast that goes
  holding the focus a click or a tap left skips the other toasts and sends
  focus straight back the same way, without scrolling the page, so a key
  pressed next cannot dismiss another toast unread. Focus never drops to the
  page body while any of these exists.
- **Toast stack.** At most three errors and two timed toasts show at once. A
  new toast past that drops the oldest of its own kind, so a timed toast never
  pushes out an error, nor an error a timed toast. An error raised again while
  its toast still shows, about the same server when it is about one, does not
  stack a copy: that toast shows a count badge and counts as the newest for
  the drop order. An error the cap drops does not go unseen (#3915): a
  "+N more" marker at the top of the stack counts the errors dropped, and
  stays until the last error showing is dismissed. It is a `role="status"`
  that reads as "Older errors not shown: N", and takes no focus; focus
  leaving a toast passes it by.
  An error may show a line under its message: an API
  `detail`, the API's own English text, shown as it is, marked as English and
  never translated. Only the Files and Backups `invalid_archive` toasts, the
  Backups `backup_unreadable` toast, the JAR GC's `store_not_owned` toast and
  the dashboard's schedule notices carry one (6.6, 6.7, 6.12, 6.13). An error
  counts as raised again only with the same line. A
  toast is at most 32rem wide, never wider than the screen less 2rem, and its
  message wraps anywhere; the stack is at most the
  screen's height less 2rem and scrolls beyond that, so every toast stays
  reachable on a phone. A toast raised, or raised again, scrolls into view,
  unless keyboard focus is in the stack. Only the stack scrolls, by its own
  scroll position: `scrollIntoView` would make Chromium go on from the toast at
  the next Tab, not from where the user was.
- **Text length** (#5978). A text of one paragraph is at most 240 characters
  in English and 140 in Japanese, with each placeholder that has a fixed set
  of values counted at the longest of them. A message that does not fit is
  written in lines of at most 200 and 120 characters each, the limit of a
  notice's parts: the first line says what happened and what still stands,
  and each later line gives one case or one remedy. A toast starts each line
  on a line of its own and shows them all at once; nothing of an error goes
  behind a disclosure. The texts with a tighter limit keep it: the hints
  under a form, the parts of a notice or a confirmation, and the Import ZIP
  and Modpack tabs' texts before a submit (200 and 120).
- **Lifecycle toasts.** A toast from a start, stop or restart names the
  server it is about, as "alpha: <message>", with the 403 denial among them:
  the dashboard rows can act on several servers at once, and the detail
  page's controls and the restore dialog's stop read the same. Such a toast
  collapses only into one about the same server, told apart by the server's
  id, since two servers may share a name. The dashboard's schedule-failure
  notices follow the same rule (6.13).
- A failed read retries only what can clear on its own — a network failure, a
  5xx, 408 or 429 — up to three times; any other 4xx is the API's answer and is
  surfaced at once instead of after the backoff.
- Conflict-flavored errors get a "state changed — refresh" treatment, not a raw
  error dump: the lifecycle races `invalid_transition` (except on **start**,
  where it means the server is already desired-running — a pending start, not a
  race — and gets a verb-specific message below), `transition_conflict`
  and `server_not_running` (the last only away from **restart**, which offers
  the action for a server observed unknown under a running intent on purpose
  and so gets a verb-specific message below). A 409 that reports something
  other than a race is named instead, since refreshing is not the remedy: `server_unsettled` says the
  server must be stopped, on every surface that can receive it;
  `worker_busy` / `server_busy` say another operation on the server is still
  running and the request was refused without being applied, so the operator
  retries in a moment; `server_assigned` on the Files, Backups, Plugins and
  Settings tabs (the resource pack and a delete included, 6.4) and on the
  header Export says the server is still assigned to a Worker and to wait for
  it to be released before trying again, since the hold can outlast a retry
  (on the Settings tab and for a manual backup it names the refusal a
  refusal-held server is held for, 6.4); the sanitized
  start/restart-failure categories
  `port_conflict` / `image_missing` name the cause the Worker classified, and
  `server_properties_unreadable` says the server's `server.properties` is not a
  regular file or is too large and must be restored (Section 2, "A refused
  `server.properties`");
  `member_name_refused` on a start says the server's files hold a folder
  nested deeper than 128 levels or a path longer than 847 bytes, which the
  host cannot save, and to delete or move that folder in the Files tab while
  the server is stopped (#3976); on a backup of the running server it names
  the same bounds, says no backup was taken and nothing was saved, that
  the server made that folder while it ran, that while it is there the host's
  automatic saves of those files and the save when the server stops fail too,
  and that the Files tab cannot remove it (6.7, #3342);
  `working_set_torn` on a start or a restart says a region check found damaged
  region files in the server's world, and that the server cannot start until a
  platform administrator has recovered the world, but not where the world is
  now: a start during that recovery is refused this way too, after the world
  has left the host ([`STORAGE.md`](../app/STORAGE.md) Section 4.7, #3204,
  #5139);
  `launch_file_is_a_directory` on a start or a restart says the server's
  `ops.json` or `whitelist.json` is a folder, so its player-group change
  could not be written, and to stop the server if Stop is offered, then
  delete that folder in the Files tab and start it again (#3299), or just
  start it again if the Files tab does not show the folder: on object storage
  an empty folder is gone once the stop's final snapshot is stored
  ([`STORAGE.md`](../app/STORAGE.md) Section 3.4);
  `command_expired` says the host was busy with other work and did not get to
  the action in time, so it was not applied and the operator tries again
  (Section 2, "A command the host did not get to"). It is the same message on
  every verb except start, because what it reports holds on each: the host
  never ran that command, so nothing was half-done and retrying is safe. A
  restart leaves nothing pending, so the restart message below would be wrong.
  Start has its own message, since a start stays pending on its Worker for the
  reconciler, whether its start command or its hydrate expired: the answer does
  not rule out an instance there
  ([`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5), and a retry
  answers `invalid_transition`. That message says the start
  stays pending, the system retries it on that host, and stopping the server
  cancels it (#3923). The controls offer Stop there, whether the server reads
  `unknown` or `stopped` (Section 6, the controls). A stop
  keeps its stop intent, and the system replays the stop on its own after a
  short wait, even though the host reports the server still running at about the
  same time. The wait is the full reconcile wait (about 11 minutes by default)
  instead if the API restarts in between, a newer intent commit lands, or the
  host then reports the server in another state. The message still asks for a
  retry rather than taking the stop message below, since trying again replays
  the stop at once;
  `command_failed`, the catch-all for a dispatch failure the Worker did not
  classify, says the action did not go through and sends the operator to check
  the server's state — a failed start is compensated back, but a failed stop or
  restart can leave the server moved, and a retry is not known to help;
  `failed_stop_orphan` says an earlier stop never finished, so the server's
  process may still be running — it never went down, and repeating the action is
  refused identically, so the message names that condition and says the host is
  converging it automatically, which it does; asking the operator to stop the
  server again would be redundant. It stays verb-agnostic for that reason: the
  sentence is about the server's state, not about what the refused verb would
  have done;
  `final_snapshot_refused`, a stop of a server held by a refused final
  snapshot whose Worker refused it again (#4056), says the server stays held,
  the save is retried automatically and "Release without saving…" frees it
  without the save (6.4; the admin Communities page words it apart, 6.12);
  `creation_incomplete`, a start of a server whose creation did not finish
  (#4068), says the server cannot be started and that the remedy is to delete
  it and create or import it again, since no retry clears it (6.4);
  `deletion_incomplete`, a start of a server whose delete did not finish
  (#4813), says the server cannot be changed or started and to delete it
  again. The Files, Backups, Plugins and Settings tabs and the header Export
  name it the same way.
  The refetch is unconditional on every lifecycle mutation regardless of the
  toast, so a moved server still shows up.
- The release without the snapshot (6.4) names its two 409s rather than
  taking the state-changed toast, since neither is a race: `invalid_transition`
  says the server is no longer held for a final save that was refused or
  keeps failing (#4007), which may have
  succeeded since, so nothing was released; `transition_conflict` says a stop
  or a final save of the server is still in progress, so nothing was released
  and the operator tries again in a moment. Like the lifecycle toasts, they
  name the server.
- On **stop** and **restart** those messages are replaced by verb-specific ones —
  `command_failed` and `worker_busy` on stop, `command_failed` and
  `server_not_running` on restart (`worker_busy` on restart applied nothing, and
  `server_busy` cannot occur on either). The API dispatches after committing the
  intent and compensates only on start, so these failures leave something
  *pending* rather than undone.
  A failed stop keeps `desired_state=stopped` over a still-running process — most
  stop failures do not prove the stop will not take effect, and after
  `command_expired`, which does prove the host never ran it and has its own
  message above, the operator's intent still holds — so the message says
  the server is still running and that the system will keep trying to stop it,
  rather than asking for a retry that is already happening. `worker_busy` on stop
  gets the same message for the same reason: the stop intent is committed before
  the Worker refuses. A failed restart keeps `desired_state=running`, so a server
  the Worker took down comes back on its own, and the message says so.
  `server_not_running` on restart — the Worker holding no live instance for the
  id — shares that message: the lifecycle controls offer restart for a
  server observed unknown under a running intent, so this refusal is
  not the race it is on the command surface, and what it leaves behind is the
  same `desired_state=running` the reconciler acts on. A crash that lands just
  before a restart of a running server gets the same answer. The controls no
  longer offer restart for a server observed crashed under a running intent,
  since the API always refuses it there.
- The same verb-specific treatment extends to the **503 `worker_unavailable`** —
  the API's rendering of a dispatch to a Worker that is not connected or lost
  its session, of one that timed out, of a stop's final snapshot that a
  connected Worker answered as failed while its upload was still being
  committed (#4004), and of a Worker that answered that its
  container runtime did not (a start or a restart's relaunch whose container
  calls timed out, or a container a failed start left behind that it could not
  end) — where the generic "wait a moment
  and try again" invites a retry of an intent that already stands. On stop it is unambiguous: `StopServer` can only
  raise it from a dispatch, which runs *after* `desired_state=stopped`
  is committed and the placement load decremented, and nothing is compensated —
  the stop itself, or, converging a server already desired-stopped, the final
  snapshot that precedes releasing its Worker. On
  restart `desired_state=running` stands, exactly as for `command_failed`. The
  wording is deliberately *not* the pending pair above: a refusal was reported by
  a host that answered, so those messages can say what the server did, while a
  timeout answers nothing — a graceful stop merely outliving the API's dispatch
  deadline is the commonest case, and it usually succeeds — so the 503 messages
  say the outcome is **unconfirmed** and the intent stands. The restart message
  promises a restart only as long as the host stays connected: the reconciler
  starts a server that stays down only on a connected Worker. `no_eligible_worker`
  and `jar_unavailable` stay verb-agnostic: both are raised before any intent is
  committed.
- **A Worker the API names `not_connected`** (the `worker_state` member of a
  lifecycle 503, [`AUTH_API.md`](../app/AUTH_API.md) Section 2) gets its own
  stop and restart messages. The unconfirmed ones fit a Worker that is
  connected and may still finish the command. A server that should be running
  gets no automatic recovery while its Worker is not connected: the reconciler
  skips it until the Worker returns, and nothing moves it on its own. A server
  under a stop intent is released from that Worker, without a final snapshot,
  once `reconciler.grace_seconds` lapses
  ([CONFIGURATION.md](../app/CONFIGURATION.md#56-divergence-reconciler)
  Section 5.6, "A Worker that never reconnects"). The stop message says the
  host is not reachable and the stop still stands: the system resumes the
  stop once the host is back in time, and a stop retried once it is back does
  that at once. That holds for a server still running there and for one whose
  process is gone and is owed only its final snapshot (issue #3983). The
  message promises no outcome there, since a host that refuses the stop or
  the final snapshot keeps the server held, and names no final snapshot
  for that return: none is taken of a server whose host is not known to hold
  the store's working set (`awaiting_hydrate`,
  [`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5). Nor does it say
  the stop resumes on the host: the return can release such a server with
  nothing sent to the host, as it does one whose row reads `crashed` and
  records no refusal. "Not
  reachable" also fits a Worker already back on a new session, which the
  same 503 can name. When a host back after the release reports a live instance
  of the server, the API stops it there while the server is still stopped, but
  not once it has been started again (`CONFIGURATION.md` Section 5.6, "A Worker
  that never reconnects"). A second stop while the host is down releases the
  server
  without a final snapshot, and a start then moves it to another host. While a
  save the host already sent is still being stored, that stop answers
  `409 transition_conflict` instead (#4483), so the message says to wait for
  the save first rather than promising the release at once. Right
  after an API restart, while the host has not reconnected to the new API, that
  stop answers `503 worker_not_yet_reconnected` and releases nothing (#3966): the
  host may still come back with the server running. Its message says so, and
  that the system then resumes the stop, with no outcome and no final
  snapshot promised, as above. It says that a stop once the system has been
  up for the full reconcile wait (about 11 minutes by default) releases the
  server without a final snapshot. A
  server held by a refused final snapshot, or by a stop the host refused
  over a leftover (#4596), is the exception: the second stop
  answers the same 503 and releases nothing (#4111), so its stop gets a
  message of its own (#4057). It says the host is not reachable, that it
  refused the stop or its final save, and that the stop released nothing, and
  it names what does release the server: the host's return once the stop
  completes there, the full reconcile wait without the save (about 11
  minutes by default), and the release without saving. It names no save for
  the host's return, which takes none of an `awaiting_hydrate` server. The
  client picks the message
  when it holds a refusal for the server or when the 503 carries a `detail`,
  which of the lifecycle 503s only the API's answer to a held stop does: a
  client that has yet to see the refusal still gets the `detail`, and a retry
  of the held server's snapshot whose session ends answers a bare 503 and
  keeps the refusal. The restart message says the system cannot restart the
  server and the restart is not sent again, so the operator restarts it once
  the host is back, or moves it: stop, stop again, start. Both say to move it
  only once the old host is known to be down: the release stops nothing there,
  and nothing fences an instance still alive on it, so the same world could
  run on two hosts. The messages carry these steps and that precondition
  themselves rather than pointing to that section, since not every member can
  read the repository docs. `no_answer`, and a 503 with no member (the
  Worker's own UNAVAILABLE answer), keep the unconfirmed messages. Start has
  messages of its own (the start bullets below).
- On **start**, `worker_busy` gets its own message, but a *hedged* one, because
  the reason is ambiguous at the edge. A **post-dispatch** `worker_busy`
  keeps `desired_state=running` and the assignment so `redispatch_start` can
  converge once the raced command settles — the start is pending; a
  **pre-dispatch** one — a refused hydrate before the start command was sent —
  keeps them too, since another command or a failed-stop orphan may still run
  the server on that Worker
  ([`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5). The message
  promises a retry, not that the start will succeed: it says the start stays
  pending, that the system retries it on that host, and that stopping the
  server cancels it (#3923), rather than the generic "wait and try again". That
  generic retry is actively misleading on the pending path — a retry while
  `desired_state=running` raises `invalid_transition`, which on **start** carries
  its own message ("already running or starting up") rather than the generic
  state-changed toast, so the operator does not get a second, contradictory
  answer. Stop and restart keep the state-changed treatment for
  `invalid_transition`: neither leaves a pending intent a retry collides with.
  A start answered `409 upload_in_flight` gets the same start-pending message:
  its Worker was not hydrated because a snapshot upload of the server from it
  was still in flight, and the start keeps `desired_state=running` and that
  Worker for the reconciler to retry ([`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md)
  Section 5).
- **Start has its own messages for 503 `worker_unavailable`** (#3923). A
  start or hydrate the Worker answered `UNAVAILABLE`, or left unanswered,
  keeps the start pending on that Worker, since a container or instance of the
  server may run there ([`CONTROL_PLANE.md`](../app/CONTROL_PLANE.md)
  Section 5), so a retry answers `invalid_transition`. The message says the
  host did not confirm the start, that the start normally stays pending and
  the system retries it on that host, and that stopping the server cancels it.
  It also says to start again if Start is offered again: a hydrate the API
  could not send for want of its data-plane settings arrives the same way and
  is compensated back to stopped. Under
  `not_connected` the message also covers a hydrate the Worker was not
  connected for, which is compensated too: if Start is offered again, nothing
  was started; otherwise the start waits for the host to reconnect, and a stop
  cancels it. That server reads `unknown`, so Stop is offered.
- **A start, stop or restart that no answer came back for** (#5990): one that
  failed in transit (no status, or 0), or that met a 5xx with no `reason`,
  such as a proxy's own error page: a 504, or the tunnel's 524 after 125
  seconds. The API runs the action to its end all the same, and a start, a
  stop or a restart can take longer than the tunnel waits. So the toast says
  that no answer came back, that the action may still be running, and to
  check the server's state before trying again, rather than the generic "try
  again", which could repeat a restart of a server that has just come back.
  An answer with a `reason` keeps its message above. The release without the
  snapshot and both Exports keep the generic message.
- **Two start 503s name the server's files, not the host** (#3317).
  `storage_unavailable` says the storage holding the server's files is
  unavailable: the start's EULA check or `accept_eula` write could not reach
  it (Section 2.3, "Storage outages on the working-set routes").
  `seed_failed` says the server's files could not be brought up to date: a
  change to its player groups could not be written to its `ops.json` or
  `whitelist.json` ([`DATABASE.md`](../app/DATABASE.md) Section 7, "Player
  groups"), or the steps an interrupted backup restore had left could not be
  finished (#5811). The API
  raises both before the start sets the server to run, so each message says nothing
  was started, to try again shortly, and to ask a platform administrator to
  check the storage if it keeps failing. Of the start, stop and restart, only
  a start answers either, so neither has a verb-specific form. Both Exports'
  grant mint answers them too, and its messages name the export instead.
  `storage_unavailable` (#4758) says the storage is unavailable, so the export
  could not be prepared (#4885). `seed_failed` (#5846) says an earlier backup
  restore or plugin change was interrupted and finishing it failed.
- **A start with no free Bedrock port says so** (#5828). When one of those
  restore steps finds every Bedrock port in use for a restored Geyser, the start
  answers `503 bedrock_port_range_exhausted`, not `seed_failed`. The message
  says that nothing was started, and to remove Geyser from a server that does
  not need it or ask a platform administrator to add Bedrock ports. An Export
  that meets the same (#5846) says that nothing was exported, with the same
  remedies.
- **An export the import would refuse** (#5025), a
  `409 export_metadata_too_large` from either Export's grant mint, gets its
  own message on both Exports, the header's and the danger zone's, instead of
  the state-changed or the generic toast. It says the details of the server's
  plugins or mods, or of its schedules, are too large for an import to read,
  that nothing was exported, and to remove some plugins, mods or schedules and
  export again: no retry clears it. A `409 export_too_many_files` or `export_too_large` (#4988) gets
  a message of its own on both Exports too. Each names the import's limit,
  9,999 files and client-only mods, or 8 GiB of them with the
  `export_metadata.json`, says nothing was
  exported, and points to what keeps a copy: a folder download from the
  Files tab, which has no cap, and, for too many files only, a backup
  from the Backups tab when the files take 8 GiB or less and
  number, with the folders, 1,000,000 or fewer: a backup is held to both,
  and the reason says neither. A `409 export_too_many_schedules` (#4988)
  gets one too: it names the 1,000 schedules an import re-creates, says
  nothing was exported, and to delete some schedules and export again.
- **A start no Worker can take** (#5787), a `503 no_eligible_worker`, gets one
  message per `worker_state`, and each names what helps. `not_connected` says
  that no host is available, and to wait if the system just restarted.
  `draining` says that the connected hosts are being drained, and names a
  platform administrator, who can end a drain. `at_server_cap` says that every
  host runs as many servers as it takes: stop another server, or ask an
  administrator to add a host. `insufficient_memory` says that no host has
  enough free memory for the server's memory limit: lower the limit, stop
  another server, or ask an administrator to add a host. It is also the state
  when no host could fit the limit even with nothing running, since stopping a
  server would not help then.
- **A start refused by the server's pinned Worker** (#4096), a
  `409 pinned_worker_unavailable`, gets one message per `worker_state`
  instead of the state-changed toast: `not_connected`, `draining` or `full`.
  Each says that the server could not start, that it runs only on the host
  chosen for it and why that host cannot take it, and names a platform
  administrator, who can change the choice. Members cannot see the fleet, so
  the message names the host's state, not the host. `not_connected` also says
  to start again once the host is back, and `draining` that an administrator
  can end the drain. The dashboard's quick actions show the same messages.
- Destructive operations (delete server/community/user/backup-restore) use
  typed-confirm dialogs.
- A confirmation of more than a sentence or two, such as the release without
  saving, the force stop and the drain, opens with what cannot be undone or
  what may be lost, then gives its cases as list items. It shows them all.

### 7.5 i18n & theming
- All strings through a `t('key')` dictionary; English and Japanese are
  provided (#502), each a dictionary with the same keys. A switch turns the
  page on screen into the new language and keeps its state: what is typed or
  open stays, and a create or a delete still running ends as it would have
  without the switch (#5630). A toast already showing keeps the language it was
  raised in, and so does an error already shown in a form, until the next
  submit. The page's `lang` attribute names the active language,
  and a toast's message the one it was raised in (#5876).
  An English count gives its noun the form the count takes, "1 file" and
  "2 files", never "file(s)": a `{count:file|files}` token picks it by the
  language's plural rules, and Japanese writes its one form (#6092).
  Dark theme via CSS custom properties. A light theme is not a token swap
  alone: `shell.css` sets colours as literals, outside the tokens, in 43
  places.

### 7.6 Tech stack
- SPA: **React + TypeScript + Vite**, TanStack Query (REST cache +
  invalidation), plain WebSocket wrappers, global CSS in
  `webui/src/styles/` (design tokens as custom properties, shared class
  names) — no heavy UI kit; the design system stays ours. Generated API
  client from the OpenAPI schema.
- Lives in `webui/` at the repo root, a self-contained npm package mirroring
  how `api/` and `worker/` are self-contained.

### 7.7 Serving & origin
- **Same-origin by design.** The API ships **no CORS middleware**, on purpose.
  The refresh cookie is `Secure; SameSite=Strict; Path=/api/auth` (see 7.1 and
  [`AUTH_API.md`](../app/AUTH_API.md) Section 5 for the cookie attributes), so a
  cross-origin SPA cannot authenticate — the browser would not attach the cookie
  to the refresh request. Every deployment posture below keeps the UI and the API
  on the same origin; do not add CORS to work around a split origin.
- **`/api` namespace.** The entire HTTP API (REST, WebSocket, and
  the OpenAPI schema/docs) lives under `/api`, so it can never share a path with
  an SPA client-side route. This makes the production fallback an absolute rule:
  `/api/*` is the API, *everything else* is the SPA. Without the namespace,
  deep-links such as `/communities/{cid}`,
  `/communities/{cid}/servers/{sid}` and `/communities/{cid}/servers/new` would
  collide with API GET routes and return JSON on a hard reload.
- **Development.** The Vite dev server proxies the single `/api` prefix (REST
  *and* the WebSocket event streams) to a local API instance, so the browser sees
  a single origin (the dev server). Because `/api` is never an SPA route, the
  proxy needs no Accept-header bypass for deep-links. No CORS is added anywhere.
- **Production.** The API container serves the built SPA (`webui/dist`) via
  FastAPI `StaticFiles` with an SPA fallback, on the same origin as the API. No
  reverse proxy and no new Compose service. The `/api/*` routes (including the WS
  paths and the health/readiness probes) and `/assets/*` (the built SPA
  chunks) are both excluded from the SPA fallback: a `/api/*` path is the API,
  and an unmatched `/assets/*` request returns 404 (a stale/renamed chunk, never
  a client-side route). Every other unmatched path falls back to the SPA's
  `index.html` so client-side routing works on deep links and reloads.

## 8. Out of scope

The Web UI does not provide:

- Metrics history or persistence — only live sparklines from the WS stream.
- `/metrics` (Prometheus) visualization — operators use Grafana.
- Mobile-optimized layouts — responsive down to tablet only.
- A light theme — the CSS custom-property structure carries one, but only the
  dark theme is provided (7.5).
- Active-session listing / revocation on the account page. The session API
  exists (`GET` / `DELETE /api/users/me/sessions`, AUTH_API.md Section 7); the
  account-page surface for it is not provided.

## 9. Design decisions

The decisions this specification rests on, with the sections that carry them:

| # | Topic | Decision | Refs |
|---|---|---|---|
| D1 | Stack | **React + TypeScript + Vite** (TanStack Query, generated OpenAPI client). | 7.6 |
| D2 | Refresh-token storage | **httpOnly cookie** — never `localStorage`, so the refresh token is never readable by JS. Carried by the API's cookie transport (AUTH_API.md Section 3). | 7.1 |
| D3 | "My permissions" endpoint | The API exposes the caller's effective set at `GET /communities/{cid}/me/permissions`, so the UI scopes controls from one call per community. | 3, 7.3 |
| D4 | Member-add lookup | `POST …/members` accepts exactly one of `user_id` or an exact `username`; there is no fuzzy user search. | 6.10 |
| D5 | Where the UI lives | **`webui/` in this monorepo**, alongside `api/` / `worker/` / `proto/` (REQUIREMENTS.md Section 1.2). Mockup stays under `docs/ui/mockup/` as a design reference. | 1, header |
