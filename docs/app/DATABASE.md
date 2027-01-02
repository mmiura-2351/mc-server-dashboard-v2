# Database

> Status: **Implemented** · Audience: contributors to `api/`
>
> This document defines the persistence model for the core entities sketched in
> [`REQUIREMENTS.md`](../REQUIREMENTS.md) Appendix B: the tables, their keys and
> relationships, the desired-state / observed-state split on `Server`, and the
> persistence-technology decision. It refines, but does not contradict,
> the requirements and [`ARCHITECTURE.md`](ARCHITECTURE.md); where they disagree,
> the requirements win and this document is wrong.
>
> **Scope.** This document covers **metadata only** — the relational records the
> API owns. Bulk artifacts (world data, server JARs, backup archives) are **not**
> stored here; they live behind the `Storage` Port and are specified in
> [`STORAGE.md`](STORAGE.md). A `Backup` row here is the *metadata* of
> a retained snapshot; the archive bytes are in `Storage`. The schema is versioned
> and applied by **Alembic** (`api/migrations/`); this document specifies the
> logical model, not the per-migration DDL. Runtime configuration is in
> `CONFIGURATION.md`.

## Table of Contents

1. [Persistence technology](#1-persistence-technology)
2. [Conventions](#2-conventions)
3. [Entity relationship overview](#3-entity-relationship-overview)
4. [Authentication & identity](#4-authentication--identity)
5. [Communities, membership & roles](#5-communities-membership--roles)
6. [Authorization grants](#6-authorization-grants)
7. [Servers & workers](#7-servers--workers)
8. [Backups, file history, sessions, resource packs & schedules](#8-backups-file-history-sessions-resource-packs--schedules)
9. [Audit log](#9-audit-log)
10. [Cascade behavior on member removal](#10-cascade-behavior-on-member-removal)
11. [Related documents](#11-related-documents)

---

## 1. Persistence technology

The core entities are persisted behind a **persistence Port** (NFR-PORT-1): the
`<Entity>Repository` interfaces plus a `UnitOfWork` for transactional grouping,
as cataloged in [`ARCHITECTURE.md`](ARCHITECTURE.md) Section 5.1. Business logic
depends only on those Port interfaces; the concrete database is a single adapter
bound at the edge. The choice below is therefore an **adapter** choice — it can
be replaced without touching `domain` or `application` code.

**Decision.** **PostgreSQL** is the relational store behind the persistence
Port.

**Alternatives considered.**

1. *SQLite* — a single embedded file, zero operational footprint. The natural
   minimum for a single-instance service (NFR-SCALE-1).
2. *A document/NoSQL store* — schemaless flexibility for the evolving model.

**Rationale.** The data is strongly relational: many-to-many membership,
Community-scoped roles, per-membership role assignments, and resource grants are
all join-shaped, and the model leans on foreign keys, uniqueness constraints, and
cascade rules (Section 10) to keep itself consistent. A relational engine
expresses these directly, which rules out alternative 2 — the "flexibility" of a
document store would be re-implemented as application-side referential integrity,
the opposite of simplicity-first.

Between PostgreSQL and SQLite (alternative 1) the deciding factors are
concurrency and feature fit, not scale. The API is a single instance
(NFR-SCALE-1), but it serves concurrent requests and a long-lived Worker control
stream that writes observed state (FR-SRV-4) while user requests mutate desired
state; SQLite's single-writer lock makes that contention awkward. PostgreSQL also
gives first-class `timestamptz`, native `uuid`, partial/expression indexes (a
partial one on the schedule path, an expression one on
`lower(username)`), and `ON DELETE` cascade semantics
the model relies on. The operational cost is one managed process, acceptable at
this scale and implied in any case by a server-side deployment. Because
everything is behind the persistence Port, a deployment that genuinely wants a
single file can provide a SQLite adapter later without a domain change — the
Port shape does not assume small scale (REQUIREMENTS.md Section 1.1).

**One PostgreSQL server, with no failover.** The API assumes a single
PostgreSQL server that is always the primary, as the bundled `compose.yaml`
runs it. So it does not count SQLSTATE `25006` (`read_only_sql_transaction`),
which a connection meets on a standby during a failover, as an outage (issue
#4115): such a request answers `500 internal_error`, not `503
database_unavailable` ([`AUTH_API.md`](AUTH_API.md) Section 2), and no retry
path waits it out. A deployment that fails over to a standby is outside this
assumption.

The concrete migration toolchain is **Alembic**, with the migrations under
`api/migrations/`.

### 1.1 The installation id

The `installation` table holds the database's own identity: one row, minted by
the migration that creates the table (`0045_installation`). Its id never changes
afterwards.

| Column | Type | Notes |
|---|---|---|
| `singleton` | boolean PK | always `true` (CHECK), so the table holds at most one row |
| `id` | uuid | the installation id, `gen_random_uuid()` at migration time |
| `created_at` | timestamptz | when it was minted |
| `store_marked_at` | timestamptz NULL | when this installation first had a store that carried its owner marker: the API's startup claim found or wrote one naming this id, or the claim command wrote one. Set once, never cleared. NULL until then, and on a database upgraded from before `0071_installation_store_marked` until its first API start that finds its own marker |

*Rationale.* The API's GCs delete what no row of this database names, so the
store they sweep must belong to this database alone. The store's owner marker
records the installation id of the database that claimed it, and every GC and
destructive sweep runs only while the marker names this one
([`STORAGE.md`](STORAGE.md) Section 4.3, issue #3870). The id travels with the
data: a dump restored elsewhere, or a restore to an earlier point, keeps it, so a
database cloned from a dump carries the same id as its source and must never be
pointed at the source's store. Downgrading past `0045_installation` drops the id,
and upgrading again mints a new one, which an existing marker no longer names;
so does upgrading a dump taken before `0045_installation`. The API reads the id
once, at startup, so stop it before replacing its database.

Once `store_marked_at` is set, an API start never claims a store that has no
marker, empty or not: it may stand in for a store that is away, such as an absent
mount or a wrong path or bucket, and claiming it would pass every check against
the missing store. Only the claim command claims such a store then
([`STORAGE.md`](STORAGE.md) Section 4.3). The record travels with the data like
the id: a dump restored elsewhere, or a clone, carries it.

---

## 2. Conventions

- **Primary keys** are `uuid` (application-generated), not auto-increment
  integers. UUIDs are stable across environments, do not leak counts, and let an
  entity be referenced (e.g. in an `AuditLog` target) without a round-trip.
  Some tables are keyed otherwise: a join table by the pair it joins
  (`membership_role`, `server_group`), `server_group_sync_pending` and
  `server_group_sync_unpublished` by `(server_id, kind)`,
  `server_resource_pack_assignments` by `server_id`, `worker_drain` by the
  Worker's id, `rowless_backup_archive` by the archive's `storage_ref`, and the
  one `installation` row by a `boolean` (Section 1.1).
- **Timestamps** are `timestamptz` (UTC). Most entities carry `created_at`, and
  most mutable ones also `updated_at`; each table below lists the ones it has.
  Some carry none (`player_group`, `group_player`, `membership_role`,
  `server_group`, `server_group_sync_pending`, `server_group_sync_unpublished`),
  or only the times of the event they record (`refresh_token`, `game_session`,
  `schedule_run`, `worker_drain`, `rowless_backup_archive`).
- **Soft vs hard delete.** Rows are hard-deleted. The audit trail (Section 9) is the
  record of what happened; entities themselves are removed on delete, with
  cascades (Section 10) keeping the graph consistent. `AuditLog` rows are
  retained even when their referenced actors/targets are gone (Section 9).
- **Naming.** Tables are singular (`user`, `server`), except `resource_packs` and
  `server_resource_pack_assignments`, with snake_case columns. Foreign
  keys are `<entity>_id`. This is a logical model; exact DDL is owned by the
  Alembic migrations (`api/migrations/`).
- **Enums** are stored as short text with a `CHECK` constraint (or a native enum
  type) rather than opaque integers, so rows are readable and new values are a
  migration, not a code-coupled magic number.

---

## 3. Entity relationship overview

```
                    ┌───────────┐
                    │   user    │ (global identity)
                    └─────┬─────┘
                          │ 1
            ┌─────────────┼───────────────┬──────────────────┐
            │ N           │ N             │ N                │ N
      ┌─────┴──────┐  ┌───┴──────────┐ ┌─┴─────────────┐ ┌──┴──────────┐
      │ membership │  │ resource_    │ │ refresh_token │ │ audit_log   │
      │            │  │ grant        │ │               │ │ (actor_id)  │
      └──┬──────┬──┘  └──────┬───────┘ └───────────────┘ └─────────────┘
         │ N    │ 1          │ N (target = a resource, e.g. server)
         │      │            │
    ┌────┴───┐  │       ┌────┴──────┐
    │community│◀─┘       (scoped to a server / community resource)
    └──┬─────┘  ▲ N
       │ 1      │
       │ N      │ 1
   ┌───┴────┐   │            ┌────────────────────────┐
   │  role  │   │            │ membership_role         │  (M:N join:
   └───┬────┘   │            │ (membership_id, role_id)│   roles per membership)
       │ N ─────┴────────────┴────────────────────────┘
       │
   ┌───┴────┐ 1      N ┌──────────┐    server.assigned_worker_id: nullable uuid,
   │community│────────▶│  server  │    a soft reference to the in-memory fleet
   └────────┘          └────┬─────┘    registry (no `worker` table, Section 7)
                            │ 1
                ┌───────────┼────────────────┬────────────────────────┐
                │ N         │ N              │ 0..1                   │ N
          ┌─────┴─────┐ ┌───┴────────────┐ ┌┴──────────────────────┐ ┌┴──────────┐
          │  backup   │ │ game_session   │ │ server_resource_pack_ │ │ (versions │
          └───────────┘ └────────────────┘ │ assignments           │ │  in       │
                                           └───────────┬───────────┘ │  Storage) │
                                                       │ FK          └───────────┘
                                              ┌────────┴────────┐
                                              │ resource_packs  │ (global, not community-scoped)
                                              └─────────────────┘
```

Reading aids:

- **Membership is many-to-many** (FR-MEM-2): `membership` is the join between
  `user` and `community`. Roles held within a Community attach to the
  *membership*, not the user, via the `membership_role` join — so the same user
  holds different roles in different Communities (FR-AUTHZ-4).
- **Roles are Community-scoped** (FR-AUTHZ-4): a `role` belongs to exactly one
  `community`; the same name in two Communities is two independent rows.
- **A `server` belongs to one `community`** (FR-SRV-3) and is optionally assigned
  to one Worker (FR-WRK-3, nullable — unassigned when stopped/unplaced). The
  assignment is a plain `assigned_worker_id` uuid with no FK; there is no durable
  `worker` table (Section 7).
- **`resource_grant`** ties a `user` to a specific resource with an extra
  permission set (FR-AUTHZ-2); the resource is always a `server`, the only
  `resource_type` the schema admits, and always a server of the grant's own
  Community. Section 6 covers its FK to `server` and what adding a second
  resource type would require.

---

## 4. Authentication & identity

### `user`

A global identity (FR-AUTH-5): not owned by any Community, so one account can join
many. The platform-administrator capability is a flag on this same record
(FR-AUTH-6; REQUIREMENTS.md Section 9, decision 8) — there is no separate admin
table.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `username` | text | unique, and unique on `lower(username)` too (`uq_user_username_lower`); at most 64 characters on write |
| `email` | text | unique; at most 254 characters on write |
| `password_hash` | text | bcrypt/argon2 output incl. per-user salt (FR-AUTH-3) |
| `is_platform_admin` | bool | the admin axis (FR-AUTH-6, FR-AUTHZ-5); default false, **except** the first user created on an empty table, which is auto-granted true at registration to bootstrap the platform admin — no manual DB step |
| `active` | bool | account lifecycle flag; default true. A deactivated account keeps its row but cannot authenticate: login refuses it with the uniform 401, and an outstanding access token is rejected on its next request |
| `created_at` / `updated_at` | timestamptz | |

Constraints: `UNIQUE(username)`, a unique index on `lower(username)`
(`uq_user_username_lower`), `UNIQUE(email)`.

The length caps (issue #3689) are application-level: the domain enforces them
on a value being created or changed, and the API schemas declare them on
creation. The columns stay unconstrained, so a row written before the caps may
exceed them; it still loads, signs in with a name of up to 512 characters (the
login's bound, [`AUTH_API.md`](AUTH_API.md) Section 2), and can be resubmitted
unchanged beside an edit to the other field (`PATCH /users/me`).

> The brute-force / lockout state from FR-AUTH-4 (per-username and per-IP failure
> counters over sliding windows, lockout with back-off) is **auth-hardening
> runtime state**, not a core entity, and is intentionally omitted from this core
> model. Its home is decided in [`SECURITY.md`](SECURITY.md) Section 3: dedicated
> DB-backed tables behind a Port, kept separate from this graph.

### `refresh_token`

Persisted long-lived session tokens (FR-AUTH-2); invalidated on logout
(FR-AUTH-3). Access tokens are short-lived and **not** persisted. Issued and
verified through the `TokenService` Port; this table is only the server-side
revocation/expiry record.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `user_id` | uuid FK → `user.id` | `ON DELETE CASCADE` |
| `chain_id` | uuid | the **rotation chain** (one sign-in session): login starts a new chain, and every rotation's successor inherits the presented token's. It is the session id the session endpoints expose (AUTH_API.md Section 7). Not a foreign key — the chain has no row of its own |
| `token_hash` | text | the token is stored **hashed**, never in plaintext |
| `issued_at` | timestamptz | |
| `expires_at` | timestamptz | |
| `revoked_at` | timestamptz nullable | set on logout; non-null ⇒ invalid |
| `revoked_reason` | text nullable | why revoked (`rotated` / `rotated_ungraced` (a rotated token of the session that "revoke all other sessions" kept, except the token the request named in `refresh_token`, which stays `rotated`) / `family` (the theft response) / `password_change` / `deactivated` / `logout` / `user_revoked` / `superseded`; a password change or a deactivation before issue #5705 is `family` too); null exactly when `revoked_at` is null. **No CHECK constraint** — unlike other enum-like columns (Section 2), this column is a plain `text` validated in application code, a bare `String` column. The null-exactly-when pairing is an application invariant, not a DB constraint |

Constraints: `UNIQUE(token_hash)`. Index on `(user_id)` for "revoke all sessions",
and an index on `(chain_id)` for logout and the session endpoints. A token is
valid iff `revoked_at IS NULL AND expires_at > now()`.

**Expiry sweep.** A lifespan task of the API, run with the control plane
disabled too, deletes the rows whose
`expires_at` has passed, revoked or not, once an hour (the first pass within ten
minutes of start), in batches of 10,000 rows, each in its own transaction. No
endpoint's answer depends on it: a token past its `expires_at` is an unknown
token everywhere. Refresh and restore refuse it, logout and a superseded cookie
revoke nothing for it, the session list shows only active tokens, and a
single-session revoke decides a hit from them alone (AUTH_API.md Section 7). The
sweep reads the table without an index, so logins and refreshes pay no index
write for it. It takes no session lock, and it skips a row another transaction
holds (`FOR UPDATE SKIP LOCKED`) and deletes it on a later pass.

Logout revokes the presented token's whole chain, not just that token: a refresh
rotated while its response was still in flight would otherwise leave a valid
successor whose late `Set-Cookie` revives the session in a browser that logged
out (AUTH_API.md Section 4). The user's other chains are untouched.

Every revocation that must also end what a rotation is extending — logout, a
single-session revoke (which revokes the chain as `user_revoked`), the
superseded cookie of a both-transports logout or refresh (whose chain is revoked
as `superseded`), and the bulk revocations of a password change, deactivation,
account deletion, theft response or "revoke all other sessions" — serializes
with rotation on the token owner's **session lock**: a transaction-scoped
advisory lock keyed by `user_id`. A row lock cannot, because the successor is a
new row the revocation's `UPDATE` would not see. Under the lock a revocation
sees every successor committed before it, and a rotation that waited reads its
token as revoked, so a successor still being minted is revoked too. A login
takes the lock as well, and stores its new chain only if the user re-read under
it still has the password hash it verified and is still active. The lock
order it takes part in — `user` rows, then session locks in ascending key
order, then `refresh_token` rows — is defined in one place, the
`RefreshTokenRepository` Port (`identity/domain/repositories.py`). The expiry
sweep stands outside that order: it never waits on a lock, so it cannot close
a wait cycle.

Tokens issued before the column existed carry no record of which token was
rotated from which, so a rotated predecessor and its live successor look like two
separate sign-ins. Migration `0040_refresh_token_chain` therefore puts each
user's pre-upgrade tokens into one shared **legacy chain** (an id derived from
`user_id`) rather than one chain per row, which would split a rotation spanning
the upgrade and let its successor survive a logout. A logout of any legacy
session thus revokes all of that user's legacy sessions — failing closed — and
the session listing shows them as one session.
Rotations inherit the legacy chain, so the coupling lasts until the user's legacy
sessions end and they sign in afresh; sessions started after the upgrade have
chains of their own.

`revoked_reason` records the *cause* so that a refresh (AUTH_API.md Section 4) can
grace, or past the grace window take for theft, only a `rotated` predecessor; a
`rotated_ungraced` one is theft at any time. "Revoke all other sessions" leaves
the token its request names in `refresh_token` as it was, so a rotated one keeps
what is left of its grace (AUTH_API.md Section 7). A token revoked for any other cause
is refused and revokes nothing. It is never re-issued, so an attacker cannot
escape a revocation by re-presenting a just-revoked successor inside the window.

---

## 5. Communities, membership & roles

### `community`

The isolation/ownership unit (FR-COMM-1). Created only by a platform administrator
(FR-COMM-2; REQUIREMENTS.md Section 9, decision 1).

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `name` | text | unique. The API stores it trimmed and writes at most 100 characters (code points, as for a server name, #4521); the column has no limit, so a row written before that rule can hold a longer name, which reads return as stored |
| `max_servers` | int nullable | **optional quota; reserved, unused** (REQUIREMENTS.md Section 9, decision 9) |
| `max_members` | int nullable | **optional quota; reserved, unused** (REQUIREMENTS.md Section 9, decision 9) |
| `created_at` / `updated_at` | timestamptz | |

The two `max_*` columns are the room for quotas left by REQUIREMENTS.md Section 9,
decision 9: nullable and unread by business logic. They exist so a later design
can enforce limits without a schema change. Nothing writes or checks them.

### `membership`

The many-to-many join between `user` and `community` (FR-MEM-2). The unit a member
is added to (FR-MEM-1) and removed from (FR-MEM-3).

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | surrogate key, so joins/grants reference it cleanly |
| `user_id` | uuid FK → `user.id` | `ON DELETE CASCADE` |
| `community_id` | uuid FK → `community.id` | `ON DELETE CASCADE` |
| `created_at` | timestamptz | when the user joined |

Constraints: `UNIQUE(user_id, community_id)` — a user is a member of a Community
at most once. `UNIQUE(id, user_id, community_id)` — redundant with the primary key
as a uniqueness rule; it exists as the target of `resource_grant`'s membership FK
(Section 6).

### `role`

A Community-scoped named permission set (FR-COMM-4, FR-AUTHZ-4). Seeded with at
least an **Owner** role granting all permissions on Community creation; owners may
define more.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `community_id` | uuid FK → `community.id` | `ON DELETE CASCADE` |
| `name` | text | unique **within** the Community. The API stores it trimmed and writes at most 100 characters (code points, as for a server name, #4521); the column has no limit, so a row written before that rule can hold a longer name, which reads return as stored |
| `permissions` | text[] | set of `<resource>:<action>` codes (Appendix A) |
| `is_preset` | bool | seeded preset (e.g. Owner) vs owner-defined; default false |
| `created_at` / `updated_at` | timestamptz | |

Constraints: `UNIQUE(community_id, name)` — names are unique per Community, not
globally (FR-AUTHZ-4).

> `permissions` is a set of operation codes from
> [`REQUIREMENTS.md`](../REQUIREMENTS.md) Appendix A, stored as a text array. At
> this scale a permissions-codes array on the role is simpler than a
> `role_permission` join table and is queried as a whole when computing the
> effective set (FR-AUTHZ-2); the array is validated against the authoritative
> catalog in `domain`. A join table is the alternative if per-permission querying
> is ever needed.

### `membership_role`

The join that assigns roles to a membership (Appendix B: "Membership — (user,
community) with role assignments"). A membership may hold several roles.

| Column | Type | Notes |
|---|---|---|
| `membership_id` | uuid FK → `membership.id` | `ON DELETE CASCADE` |
| `role_id` | uuid FK → `role.id` | `ON DELETE CASCADE` |

Primary key: composite `(membership_id, role_id)`. A role and the membership it is
assigned to are always in the same Community; this is an application invariant
(both FK to rows under one `community_id`), not enforceable by a single FK.

A member's assignments change as a set, in one transaction that holds the
member's `membership` row `FOR UPDATE` (`PUT /communities/{cid}/members/{uid}/roles`,
issue #4097). Two changes of one member therefore run one after the other, and
the second is refused (`409 roles_changed`) unless it started from the set the
first left. The lock order is in `community/application/permission_ceiling.py`.

### Owners and account deletion

An account that holds a Community's preset Owner role cannot be deleted
(`DELETE /users/me`, `DELETE /admin/users/{id}`): the delete would cascade its
memberships and role assignments and leave the Community without an Owner. The
refusal holds against every write that makes the account an Owner --
provisioning a Community with it as the initial owner, assigning it a role --
through one lock, the **account write lock**: a transaction-scoped advisory lock
keyed by `user_id`. The account's deletion takes it exclusively; a conferral of
ownership, a member addition and a grant creation for the account take it
shared. A deletion takes it right after its `user` row locks, then decides
whether the account owns a Community, and holds it until the delete commits. A
conferral takes it as the first statement of the transaction that writes the
assignment, then checks that the account exists. Whichever comes second waits
for the first to commit and decides from what it committed: the deletion is
refused as a Community owner (`409 owns_community`), or the conferral finds no
such account (provisioning `422 owner_not_found`, role assignment `404`).

Adding the account as a member and granting it a resource permission confer no
ownership, but each inserts a row whose foreign key references the account, so
they take the same lock, shared, as the first statement of their transaction and
check the account under it. Without it, a deletion committing between the
write's check and its insert would fail the insert's foreign key, and a grant
creation, which holds the account's membership before its insert, would
deadlock with the delete's cascade. Under it, whichever comes second waits for
the first to commit: a write after the deletion finds no such account (member
addition `422 user_not_found`, grant creation `404`), and a deletion after the
write cascades the row it inserted.

The lock uses PostgreSQL's two-`int4` key form (class `0x6D637364`, then a
32-bit hash of the user id), a key space apart from the `bigint` keys of the
session lock (Section 4) and every other advisory lock, so it collides with none
of them. Where it sits in each lock order is defined beside the locks: the
identity order in the `RefreshTokenRepository` Port
(`identity/domain/repositories.py`), the community order in
`community/application/permission_ceiling.py`, and how the two meet in
`core/adapters/account_write_lock.py`.

---

## 6. Authorization grants

### `resource_grant`

A permission scoped to a specific resource, granted to a specific member
(FR-AUTHZ-2). The effective permission set is `(role permissions in the
resource's Community) ∪ (resource grants to that member)`; this table is the
second term.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `membership_id` | uuid | the membership instance the grant was made under (composite FK below) |
| `user_id` | uuid FK → `user.id` | the granted member; `ON DELETE CASCADE` |
| `community_id` | uuid | the resource's Community, and the membership's (both composite FKs below) |
| `resource_type` | text | `server` (CHECK-constrained enum; the only M1 type) |
| `resource_id` | uuid | the specific resource (composite FK below) |
| `permissions` | text[] | `<resource>:<action>` codes granted on that resource |
| `created_at` / `updated_at` | timestamptz | |

Constraints: `UNIQUE(user_id, resource_type, resource_id)` — one grant row per
member per resource; a second grant for the same member and resource is refused
(`409 grant_exists`). Nothing amends a grant's `permissions` set: the API lists,
creates and revokes grants and has no route that changes one, so changing the
set means revoking the grant and creating it again. FK
`(membership_id, user_id, community_id)` → `membership(id, user_id, community_id)`
`ON DELETE CASCADE` — a grant belongs to the membership it was made under, and its
`user_id` / `community_id` are that membership's. FK
`(resource_id, community_id)` → `server(id, community_id)` `ON DELETE CASCADE` —
a grant names a server of its own Community, never one of another. The grant
has no FK onto `community` of its own: it reaches its Community through both of
these.

> The grant is keyed by `user_id`, not `membership_id`, because the grant is
> conceptually "to a user, on a resource that lives in a Community". Both of its
> parents are enforced foreign keys with `ON DELETE CASCADE`: the membership,
> through the composite `(membership_id, user_id, community_id)` reference, and
> the server, through the composite `(resource_id, community_id)` reference. The
> membership is referenced by its `id`, not by the reusable
> `(user_id, community_id)` pair: a member removed and re-added
> holds a new membership row, so a grant validated against the old one can never
> attach to the new one. Removing a member or deleting a server therefore removes
> its grants in the database (Section 10), and no grant can be inserted for a
> membership or server that is gone. Grant creation checks both up front for a
> clean error and holds both (`FOR KEY SHARE`) until it commits (issue #3241),
> so a removal or deletion either commits first and fails the check, or waits
> and then cascades to the grant. The foreign keys are the backstop (issue
> #3216): an INSERT whose parent is gone fails them, and the violation is
> reported as the same not-found the check would have given; so is an INSERT
> naming a server of another Community. `resource_id` references `server`
> because `server` is the only `resource_type` the CHECK admits; adding a second
> resource type means replacing this FK (e.g. with one nullable FK column per
> type), not dropping it.

---

## 7. Servers & workers

### `server`

The authoritative record of a Minecraft server (FR-SRV-3): identity, Community,
config, **desired** state, last-known **observed** state, and assigned Worker.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `community_id` | uuid FK → `community.id` | `ON DELETE RESTRICT` — a Community that holds a server cannot be deleted (Section 10) |
| `name` | text | unique within the Community. The API stores it trimmed and writes at most 100 characters (code points, #3915); the column has no limit, so a row written before that rule can hold a longer name, which reads return as stored |
| `mc_edition` | text | e.g. `java` |
| `mc_version` | text | e.g. `1.21.1` (FR-SRV-1) |
| `server_type` | text | `vanilla` / `paper` / `fabric` / `forge` / `neoforge` (CHECK enum). All are resolvable by the version catalog (forge and neoforge resolve to the installer JAR — the worker runs `--installServer` on first start) |
| `config` | jsonb | server configuration blob (properties, JVM args, plus the reserved keys catalogued below) |
| `game_port` | integer nullable | the Minecraft game port, assigned at create from the configured range (CONFIGURATION.md Section 5.8) and **unique deployment-wide**. Nullable at the schema level only: every API path (create, import) assigns a port, so a row without a tracked port can arise only outside the API (direct SQL); such a row is excluded from the taken-port set, and Postgres treats `NULL`s as distinct so they never collide |
| `bedrock_port` | integer nullable | the server's public Bedrock **UDP** port, allocated from the dedicated UDP window (CONFIGURATION.md Section 5.8), only while the Bedrock gate is on, when the server gets a Geyser plugin that it loads (enabled, with a side other than `client`), or at the API process's startup for a server that loads one and has no port, and released (`NULL`) on Geyser uninstall or on a backup restore that leaves no Geyser; a server delete drops the row and with it the port. **Unique deployment-wide.** A Geyser that is disabled or made client-only later, and the Bedrock gate turned off, keep the port, so non-`NULL` alone does not make the server Bedrock-joinable (CONFIGURATION.md Section 5.13) |
| `slug` | text | the relay hostname prefix (RELAY.md Section 3), e.g. `k7m2p9`. Auto-generated at create as a 6-character random lowercase-alphanumeric string (`[a-z0-9]{6}`) unless supplied, and **unique deployment-wide** (the hostname namespace is global). Renameable via the server update PATCH; released slugs are immediately reusable (RELAY.md Section 16). Validated as a lowercase DNS label (`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`) with a reserved-word list (`www`, `api`, `relay`, …). NOT NULL: every row carries one |
| `backup_retention` | jsonb nullable | the scheduled-backup retention policy: `{"keep_last": N}` (keep the newest N, N ≥ 1) **or** `{"daily": D, "weekly": W, "monthly": M}` (keep the newest scheduled backup of each of the most recent D UTC calendar days, W ISO weeks and M calendar months that hold one; each ≥ 0, at least one > 0). Rows are chosen as keepers in three ranks: first those whose `size_bytes` is recorded and whose `health` is `healthy`, `unknown` or `unreadable`, then a `quarantined` row whose `size_bytes` is recorded, then a row whose `size_bytes` is NULL, whatever its `health`; a row keeps only a slot or period no row of a rank above it is left to fill (Section 8). A SQL `NULL` or a JSON `null` means no retention (the API writes the latter: the column binds `None` as JSON `null`) — scheduled backups accumulate unbounded. Applies **only** to `source = scheduled` backup rows (Section 8); manual / uploaded / event rows are never auto-pruned. Validated in the domain (`RetentionPolicy`), not by a CHECK — the free-form `config` posture |
| `desired_state` | text | what the operator wants: `running` / `stopped` (CHECK enum) |
| `observed_state` | text | the instance state as last reported by the Worker or inferred by the API ("Desired / observed split" below): `starting` / `running` / `stopping` / `stopped` / `restarting` / `crashed` / `unknown` (CHECK enum) |
| `observed_at` | timestamptz nullable | when `observed_state` was last updated; for a Worker's report, when it reached the API ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.2) |
| `assigned_worker_id` | uuid nullable | the assigned Worker (FR-WRK-3); **no FK** — there is no `worker` table (Section 7). A soft reference to the in-memory fleet registry; kept when the Worker disconnects, and cleared when a stop releases the server or a failed start is undone (FR-WRK-4) |
| `pinned_worker_id` | uuid nullable | the Worker a platform admin pinned the server to (issue #4096); `NULL` is automatic placement. A pinned server is placed only on that Worker: a start it cannot take answers `409 pinned_worker_unavailable` ([`AUTH_API.md`](AUTH_API.md) Section 2) and leaves the row stopped and unassigned, and the reconciler's placement of a pinned server with no Worker counts as a failed attempt. Written only by `PUT …/servers/{sid}/worker`, in a single-column write that publishes no status frame, and only while the server is stopped and released, so a server that runs runs on its pin. Any well-formed id is accepted: the fleet registry is in memory, so the id need not be a Worker the running API knows. Not on the server read, which every `server:read` holder gets; only `GET …/servers/{sid}/worker` reads it, behind `worker:manage`. **No FK**, as `assigned_worker_id`. Existing rows read `NULL` |
| `crash_reason` | text nullable | the last crash's reason as the Worker classified it: `forge_install_failed` / `forge_install_out_of_memory` / `forge_install_java_incompatible` for a crash of the Forge or NeoForge install, `java_incompatible` / `out_of_memory` for a crash of the server process (CHECK enum, mirroring the control-plane `CrashReason`, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 6). `NULL` for an unclassified crash, and whenever `observed_state` is not `crashed` |
| `crash_detail` | text nullable | the last crash's free-text detail from the Worker, bounded to **4 KiB** of UTF-8: a longer one is cut on a character boundary and ends ` … [truncated]`, and NUL is dropped. `NULL` when the Worker sent none, and whenever `observed_state` is not `crashed` |
| `awaiting_hydrate` | boolean, default `false` | whether the assigned Worker is not known to hold the store's working set (issue #3890). Set by the write that places the server on a Worker for a start, and by a start re-sent to that Worker before it hydrates it (issue #4024), which puts back the value it found when that hydrate cannot have replaced the Worker's working set: it was refused before the pull, its transfer failed before the swap, as the Worker said (issue #4041), or it was never sent (best effort when a stop or drain withdrew the start: the stop may read the mark first). Cleared by that start once that Worker holds the store's working set (its hydrate succeeded, or the generation it holds is at least the store's or the base of its own publish of the store's, issue #4005), guarded on the placement it read so a newer placement keeps its own mark (the start reads the row under the row's lock and clears the mark before that transaction commits, so a settings edit or a restart waits for the clear rather than making it miss, issue #4800; the re-sent start's put-back compares the `updated_at` it read without that lock), when it reports the server `running`, and with the assignment by every release. While set, nothing publishes a snapshot from that Worker ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). Existing rows read `false`, what the API assumed of an assigned Worker before the column |
| `final_snapshot_refusal` | text nullable | why the assigned Worker refused the stop's final snapshot: `busy` / `unavailable` (CHECK enum, the control-plane `BUSY` / `UNAVAILABLE`, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 7; issue #4054). Written only while the row is `desired_state = stopped` and still assigned to the Worker that answered. A retry left unanswered (a timeout or a session end) keeps it, since the snapshot it records is still owed (issue #4111); only a release sets it back to `NULL`. Every write that clears the assignment does so: a lifecycle write that changes the assignment, a confirmed stop's unassign, the release after a final snapshot and the release of a stop left holding its Worker. The server read and the status frames carry it ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6). Written only by a stop's final snapshot, from its answer or its late result, and by a stop the Worker refuses `UNAVAILABLE` because it cannot end a container of the server it does not track, which records `unavailable`, the refusal that snapshot would draw (issue #4596), and, when that write failed on a row `awaiting_hydrate`, by the next stop sent to the server, before it is sent, whatever the Worker answers (issue #4643), all under the per-server stop exclusion: a refusal holds the Worker assigned and the reconciler retries the snapshot, or the stop (issue #3697, [`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6). Existing rows read `NULL` |
| `final_snapshot_failure` | text nullable | why the last stop was released without its final snapshot (issue #3977): the status the Worker answered (a control-plane code in lower case, such as `transfer_failed`, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 7), or one of two the API gives where no Worker answered: `not_connected` (the Worker was gone when the server was released) and `not_sent` (the API has no data-plane URL or Worker credential). One more is written on a server still held: `session_ended` (issue #4007), once three final snapshots in a row of one hold met the end of the assigned Worker's session, written only while the server is `desired_state=stopped` and still assigned to that Worker. The API counts those in memory, so an API restart starts the count again. The Worker's own message is only in the API log. **No CHECK**: the codes are the control plane's, and a value refused here would fail the release. A release's record is written in the transaction of the release, so a release that fails records nothing, keeps the server assigned, and the reconciler takes the snapshot again. These releases write it: after a final snapshot the Worker failed, in time or late, or that could not be sent, and a disconnected Worker's, except of a row `awaiting_hydrate`, which owes no snapshot, or of one whose Worker the API knows holds nothing for it: a periodic snapshot of it published while it was crashed, or that Worker answered that it holds no working set, with no report of the server and no start of it since (issue #4312). The API keeps that in memory, so after an API restart such a release records `not_connected`. Not written: a refusal (`final_snapshot_refusal`), the Worker's "holds no working set" answer, and the release an operator makes without the snapshot. Set back to `NULL` by the write that records the server `running`, so by the next start once the server runs (a start that fails first keeps it), and by the next snapshot of the server that publishes: a stop's final one, in time or late, a periodic one, or a running backup's. Every release of a held server also ends `session_ended`: a release that records a failure replaces it, and any other release clears it, the release without the snapshot included. Nothing else clears it. The server read and the status frames carry it ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6). Existing rows read `NULL` |
| `final_snapshot_failed_worker_id` | uuid nullable | the Worker that still holds the working set of that stop; written and cleared with `final_snapshot_failure`. **No FK**, as `assigned_worker_id` |
| `working_set_condition` | text nullable | why the server's last snapshot was refused for its working set (issue #900): `working_set_incomplete`, the data plane's `422` for a working set that lost some region files of a dimension the stored copy has ([`STORAGE.md`](STORAGE.md) Section 4.5), or `working_set_corrupt`, a region check that found corrupt region files: the data plane's `422`, or the Worker's refusal before it packs ([`STORAGE.md`](STORAGE.md) Section 8). CHECK enum `ck_server_working_set_condition`. Written by the refused publish in a transaction of its own, after the refusal, or by a periodic snapshot, or a stop's final snapshot answered in time, that the Worker refused `WORKING_SET_CORRUPT` ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 7), and only when the row holds a different record, so the same refusal repeated by every snapshot writes nothing. Set back to `NULL` by the next snapshot publish that commits, whatever its source: a periodic one, a stop's final one or a running backup's. A restore or an at-rest edit does not clear it. Of two publishes of the server that overlap, the row ends with the condition of the one the store decided later under the per-server lock, judged by the generation each was decided at, except that of two refusals at one generation the later write wins. The data plane's `422 working_set_corrupt`, decided before that lock, is superseded by a commit that moved the store past the generation the publish read before its upload. The Worker's refusal before it packs is written outside this order ([`STORAGE.md`](STORAGE.md) Section 4.5, issue #4639). A write that fails is logged at WARNING and leaves the publish's answer as it was. The server read and the status frames carry it ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6). Existing rows read `NULL` |
| `working_set_missing_regions` | jsonb nullable | what a `working_set_incomplete` refusal named of the lost region files, as its `422` body has it: `{affected_count, directories: [{directory, missing}], truncated}`, capped at 20 directories of 50 names, `truncated` set when a cap dropped some. Each path and name is escaped as the Files tab lists it, in the notation of an object key ([`STORAGE.md`](STORAGE.md) Section 7.3): a byte that is not UTF-8 as DEL and two hex digits, a DEL as DEL `7f`. `NULL` for `working_set_corrupt`, which names no files. Written and cleared with `working_set_condition` |
| `creation_incomplete` | boolean, default `false` | whether the server's creation has yet to finish (issue #4065). The insert that creates the row sets it, and a single-column write clears it once its last step has returned, still under the creation's lifecycle lock ("The per-server lifecycle lock" below): after the seed for a create, and after the plugin rows for an import and a modpack creation, whose files are published before them (#5834). That write is retried in a new transaction after a transient database error, such as a pool wait running out, up to three attempts in all (issue #4088). Each attempt is held only to the database bounds (CONFIGURATION.md Section 5.2). A failure of the last one is followed by one read of the row, held to the same bounds, to see whether the server still exists (issue #4416). So the write and that read can keep the lock held and the request open for about 40 s on a pool that stays exhausted, about 4 min when each of them runs out of the statement timeout, and up to about 8 min on a connection gone silent. Retrying a statement timeout is accepted (issue #4114): the long hold happens only while the database is stalled, and it holds back only starts of the new server, which are refused anyway. A creation that fails, is cancelled or dies before then leaves it set, as does a failure of that write. While it is set, a start answers `409 creation_incomplete` and writes and dispatches nothing; every other start path needs `desired_state = running`, which only that start sets. An export answers `409 creation_incomplete` too, and so does its download grant (issue #4069): the archive would import as a whole server that can start. Delete, the files API and backups stay open, so the files stay readable and can be downloaded or backed up. Nothing clears the flag, an edit of the files included: the only remedy is to delete the server and create or import it again. The server read carries it, and so does the status snapshot of the live streams; the clear publishes a status frame `{creation_incomplete: false}` after it commits (WEBUI_SPEC.md Section 2.6, issue #4068). Existing rows read `false`, startable as before the column |
| `deletion_incomplete` | boolean, default `false` | whether a delete of the server got past its working-set prune and the row stayed (issue #4813). `DeleteServer` sets it with a single-column write in a transaction of its own, from the prune's exclusion fence: once `final.tar.gz` is durable and before the prune removes anything ([`STORAGE.md`](STORAGE.md) Section 2.1). A row delete that then fails leaves it set. Nothing clears it: the retried delete takes the row. While it is set, the server is not quiescent, so every write to its working set answers `409 deletion_incomplete`, as do a manual backup, an export and its download grant; a start answers it too and writes and dispatches nothing. A scheduled start records a failed run, and so does a scheduled backup whose `only_when_running` is off; with it on, the default, the backup records `skipped` ("server not running"). Delete and reads stay open, and so does a settings edit of only the keys a running server accepts, which writes only the row. The retry then finds no new `current/` and keeps the first attempt's `final.tar.gz`. Not on the server read. Existing rows read `false` |
| `restore_incomplete` | boolean, default `false` | whether a backup restore of the server has steps left (issue #5811). `RestoreBackup` commits it with a single-column write in a transaction of its own, from the publish's exclusion fence, together with the restore's group-sync rows ("Player groups" below): right before the pointer flip. It clears it once its last step, the plugin-row reconcile, is done. A step that fails, or an API killed in between, leaves it set. Five things then finish the steps, under the lifecycle lock: one pass over the marked servers, in the background, at each start of the API; a start of the server, before it does anything else; an export or its download grant, before they read the rows (#5846); a settings edit that writes overrides into `server.properties`, before it compares and writes them (#5863), but not one of the memory limit, the CPU allocation or the snapshot interval alone, which leaves the file's overrides as they are; and a plugin install, update, enable, disable, side change or uninstall, or the apply of Resolve, before it reads the rows (#5850). They write the platform's `server.properties` keys again, make the overrides in `config` follow the restored file (#5855), and reconcile the plugin rows with the files, then clear it. A pass that fails is logged and leaves it to the server's start. None of the five runs a step while the store owner marker does not name this installation, or while this API left the store unclaimed at its start (STORAGE.md Section 4.3): the API cannot tell whether that store holds the server's working set, and an absent `mods/` there would read as no mods. Each then changes no row, writes no file and fails as a failed step does, so the mark stays until an API that claimed the store at its start finishes them (#6424). A start that cannot finish them answers `503 seed_failed`, or `503 bedrock_port_range_exhausted` when a restored Geyser finds no free Bedrock port (#5828), and starts nothing. An export, a settings edit and a plugin change answer the same, and `409 server_busy` while another operation holds the server. The client-mods downloads, `mods.zip` and the `.mrpack`, do not run the steps: while they are owed, the downloads answer `503 seed_failed`, since the plugin rows can still name the mods from before the restore (#6375). The finished steps can replace the plugin rows, so a change that names a plugin from before the restore is then `404 not_found`, unless the restored files hold a jar under its name. A restore whose store then fails on an outage without flipping, answering `503 storage_unavailable`, clears it again, unless the server had it before that restore (#6436). A mark left by a restore that failed any other way between the write and its flip, such as a lifecycle lock lost there, makes the same steps run over the prior files, which they leave as they were. Not finished: the quarantine of a force-restored corrupt backup, since the row does not say which backup that was. The backup reads as before until a check, or a restore without `force`, finds it corrupt again. A new restore sets and clears it for itself. Not on the server read. Existing rows read `false` |
| `working_set_torn_worker_id` | uuid nullable | the Worker that holds the server's working set **torn** (issue #3204): a region check of the set at rest found a corrupt region file, so that Worker neither launches the set nor hydrates over it until an operator has recovered the world ([`STORAGE.md`](STORAGE.md) Section 4.7). Set only on a row that carries no mark and is unassigned or assigned to that Worker: when the Worker refuses the server's start, hydrate or relaunch `WORKING_SET_TORN`, in a transaction of its own after the refusal, where a write that fails is logged at WARNING and leaves the `409 working_set_torn` as it was; in the release of a stop whose final snapshot the Worker refused `WORKING_SET_CORRUPT`, whether the answer came in time or late; and at a registration in which the Worker reports the set torn, before the ack, where a write that fails refuses the registration ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.1). While it is set, a start answers `409 working_set_torn` and places and dispatches nothing, whatever the server's `pinned_worker_id`, and the reconciler takes no action on a running intent. A start, and the reconciler's placement of a running intent, read the mark with the row, before they write anything, and again under the row's lock just before the write that places the server: a mark written in between refuses them there (issue #4809). A release, a later registration and a snapshot publish leave it: it and `working_set_condition` are written apart, and neither clears the other. Cleared only by a platform admin's `POST /admin/communities/{cid}/servers/{sid}/clear-torn-working-set`, audited as `server:admin_clear_torn_working_set`. A write that changes it publishes a status frame `{working_set_torn_worker_id}` after it commits; the server read, the admin's server list and the status snapshot carry it ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6). **No FK**, as `assigned_worker_id`. Existing rows read `NULL` |
| `created_at` / `updated_at` | timestamptz | |

Constraints: `UNIQUE(community_id, name)`, `UNIQUE(game_port)` (deployment-wide,
`NULL`s allowed and non-colliding), `UNIQUE(bedrock_port)` (deployment-wide,
`NULL`s allowed and non-colliding), `UNIQUE(slug)` (deployment-wide, NOT NULL),
`UNIQUE(id, community_id)` (redundant with the primary key as a uniqueness rule;
the target of `resource_grant`'s server FK, Section 6).
Index on `(assigned_worker_id)` for "all
servers on Worker X" (used on Worker disconnect, FR-WRK-4).

**Reserved `config` keys.** Alongside the free-form server properties and JVM
args, the `config` blob carries a small set of **reserved keys** with fixed
meaning. This table is the canonical list: a new reserved key must be registered
here when it is added, so the blob does not accumulate undocumented keys.

| Key | Unit / type | Set by |
|---|---|---|
| `resolved_jar_sha256` | string (JAR content hash) | **system** — written by the start use case when a JAR is resolved; hidden from the config-overrides editor and never operator-settable |
| `resolved_jar_source` | string (source fingerprint) | **system** — written by the start use case alongside `resolved_jar_sha256`; records the catalog's published digest or URL so a subsequent start can detect upstream updates without re-downloading. Format: `"{algorithm}:{hash}"` (e.g. `sha1:ab…`, `sha256:cd…`) or `"url:{download_url}"` (Fabric) |
| `delivered_jar_sha256` | string (JAR content hash) | **system** — written by a start once its hydrate, which carried `resolved_jar_sha256`, has landed on the Worker; the JAR-change warning of a start that skips the hydrate compares against it ([`STORAGE.md`](STORAGE.md) Section 8, "JAR posture") |
| `snapshot_interval_seconds` | integer seconds | **operator** — per-server snapshot-cadence override (FR-DATA-7), at least the configured floor and at most 31,536,000 (one year); a value outside that is refused (`422`, issue #4940), and a stored one, such as one saved before the floor was raised, is clamped into it and not rewritten |
| `memory_limit_mb` | integer mebibytes (MiB) | **operator** — per-server memory limit; absent means the operator's `memory_limit.max_mb` when one is set, read at each start ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.9, issue #4772), and no limit otherwise (the JVM heap stays at its default); a stored value above a later-lowered `max_mb` runs at `max_mb` and is not rewritten (issue #5042). A running server keeps the limit it started with until it is stopped and started (a Restart does not apply a new ceiling), while after an API restart placement counts it as if it had started under the new ceiling. The worker derives the JVM heap from it; the `container` driver also enforces it as a *hard* ceiling (see [`CONFIGURATION.md`](CONFIGURATION.md) Section 6.3) |
| `cpu_millis` | integer millicores (1000 = one core) | **operator** — per-server CPU allocation; absent means no allocation (the driver's default share). A **soft, rough relative share** (owner decision), not a hard cap; the `container` driver translates it to a relative weight `CPUShares` that bites only under contention (see [`CONFIGURATION.md`](CONFIGURATION.md) Section 6.3) |

The operator-settable keys are validated on write (a bad value is `422`), and
every edit — a name, port, or any config key — is gated by `server:update`. The
system-written `resolved_jar_sha256` is not editable through the config-overrides
surface. `backup_interval_hours` is **not** a config key but a *retired* one: the
API keeps a list of retired keys — names it recognises and deliberately refuses
rather than passing through to `server.properties` — and a create/update carrying
one is rejected with `422` `retired_config_key`. The backup cadence is a
first-class `backup` schedule (Section 8), the only cadence mechanism.

**Overrides are text** (issues #5820, #5845). Every key but `snapshot_interval_seconds`,
`memory_limit_mb` and `cpu_millis` holds a string, as `server.properties` is text. A
create, an update and an import store any other value as its JSON text: `true` as
`"true"`, an object as compact JSON. They also trim the whitespace around every
override but `motd` and `level-name`: vanilla reads `true` with a space after it as
false, but a space in `level-name` is part of the world folder's name. What a row
already holds is read by the same rule, and the next write of the row's `config`
stores it so. So a browser, which would round a `level-seed` that is a JSON number
above 2^53, sends back what it read.

**No override is a key the platform manages** (issue #5856): `server-port`,
`enable-rcon`, `rcon.port`, `rcon.password` and the four resource-pack keys. A create
or an update carrying one is rejected with `422` `platform_managed_key`, whose `key`
member names it. An import drops it, and one that a row already holds is not read, as
neither was ever written into `server.properties`.

**`config` bounds.** Beyond the individual keys, the blob as a whole is bounded
before it is staged: a create or an update carrying a `config` that breaks one of
these rules is rejected with `422` and the reason naming the rule, so the surface
can tell the operator what to change. Both limits are constants in the servers
domain (`MAX_CONFIG_BYTES`, `MAX_CONFIG_DEPTH`) and are stated here only — the
two routes' rows in [`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.3 name
the reasons and point back here rather than restating the numbers, which the Web
UI's own messages already quote. A key or value carrying an unpaired surrogate
(a `"\ud800"` escape), which no UTF-8 encoder accepts, never reaches these
rules: the request rule refuses it, like a NUL, as `422 validation_error`
(issue #4520, [`AUTH_API.md`](AUTH_API.md) Section 2).

| Reason | Rule | To satisfy it |
|---|---|---|
| `config_invalid_shape` | The top level must be a JSON object, and the blob may not nest deeper than **8** (`MAX_CONFIG_DEPTH`). Depth counts the innermost value: a scalar is depth 1 and every enclosing object or array adds one, so a flat blob of scalar overrides is depth 2, and a blob at exactly the cap is still accepted. Every number must be finite: `NaN`, `Infinity` and `-Infinity`, and a number too large for a double such as `1e999`, are no JSON value the column stores (#4521) | Send an object rather than an array or a scalar; flatten the value that nests deeper; send a finite number |
| `config_null_value` | No value anywhere in the blob may be JSON `null` — a `null` is never a meaningful `server.properties`-style value, and it is the shape a key-presence smuggle exploited | Give the key a real value, or remove the key |
| `config_too_large` | The blob's JSON serialization, measured in UTF-8 bytes (not the request body), may not exceed **64 KiB** (`MAX_CONFIG_BYTES`); exactly 64 KiB is accepted. It is measured so that a server's export imports again on any deployment whose default memory limit is under 10,000,000 MiB (issue #5082): with each override as the text it is stored as, with the `memory_limit_mb` alias merged, and without the system-written JAR keys the row holds, which an export leaves out (a request that sends them is measured with them). The `memory_limit_mb` entry counts as 7 digits, the built-in 1 TiB ceiling's, or as many as it has when that is more, and a blob without one counts it all the same: an import adds the deployment's default memory limit to a blob without one, and drops one the deployment refuses, and neither then changes the measure. A blob without a memory limit is therefore at most 65,508 bytes as stored. A default of 10,000,000 MiB or more has 8 digits and counts as it is: on a deployment with one, a create, or an import of a blob without a memory limit, can be refused for the digits past 7 | Shorten or remove values until the blob fits |

**A `null` `config`, and how to clear one (issue #3063).** The two routes read
a top-level `"config": null` differently, by owner decision. The update PATCH
is a partial edit, and every one of its fields (`name`, `config`, `game_port`,
`slug` and `memory_limit_mb`) reads `null` as not sent. So `"config": null`
there is read as if `config` were left out, and the stored config is
unchanged. The one place a caller sees this is the `memory_limit_mb` alias:
sent beside a `null` `config`, it is refused with `422`
`memory_limit_requires_config`, as it is when `config` is left out. Create's
`config` is `{}` when left out, and whatever is sent is checked as the blob, so
a `null` there is refused with `422` `config_invalid_shape`. A `null` therefore
clears nothing. The PATCH replaces the stored config with the one it sends, so
a caller clears it with `"config": {}`, and removes one key by sending the
stored config without that key. Clearing removes every key except the
system-written `resolved_jar_sha256`, `resolved_jar_source` and
`delivered_jar_sha256`, which the update leaves as the row holds them when
it writes, so a `delivered_jar_sha256` a start records after the update
read the row is kept (issue #4801).

**Desired / observed split (FR-SRV-3, FR-SRV-4).** The two state columns are the
heart of the model. `desired_state` is the **source of truth for intent**, mutated
only by API operations (start/stop). `observed_state` + `observed_at` are a cache
of reality, never an authority. A new row starts `stopped`, with `observed_at`
NULL. After that, the control-plane event handler writes them from Worker
reports (FR-SRV-4), and the API writes them in these cases: `running` when a
start or hydrate is answered `INVALID_STATE` because the instance already runs
on that Worker (issue #213); `stopped` when the Worker confirms a stop, or
answers it `SERVER_NOT_FOUND`, where a `crashed` row keeps its state (issue
#2448); and `unknown` on the API's paths listed below, the startup reset among
them. Divergence between the desired and observed state is normal and
expected (a server can be `desired=running, observed=crashed`); reconciliation
(re-issuing commands, marking servers on a dead Worker) reads both. This mirrors
[`ARCHITECTURE.md`](ARCHITECTURE.md) Section 3.3 (API holds desired state, Worker
reports observed state). The values (`starting` / `running` / `stopping` /
`stopped` / `restarting` / `crashed` / `unknown`) mirror the control-plane
`ServerState` enum ([`CONTROL_PLANE.md`](CONTROL_PLANE.md)) exactly. `unknown` has
these producers:

- A Worker reports it when it cannot currently confirm an instance's fate.
- The API infers it when the owning Worker's session ends, for every server of
  that Worker except a crashed one, which stays `crashed` (issue #3885). The
  Worker's next registration and the reconciler repeat that write when it may
  not have landed (issues #3745, #4130).
- The API writes it at startup, before the reconciler's first tick, for every
  assigned server reading `starting`, `running`, `stopping` or `restarting`
  (issue #224).
- A start writes it when it keeps the server on its placed Worker with no start
  command sent: that Worker refused the hydrate `BUSY`, `UNAVAILABLE` or
  `EXPIRED`, left it unanswered, or was never sent it because the wait for that
  Worker's uploads of the server left too little time to send it (issues #3890,
  #3923, #3950).
- The release of a stop left `stopping` on a disconnected Worker writes it,
  whether the reconciler or a later stop of the server runs that release
  (issues #2452, #3491).

`desired=running` with `observed=crashed` or `unknown` is closed by the
reconciler restarting the server on its assigned Worker while that Worker is
connected. It skips the server while the Worker is disconnected, and it skips
a crash whose `crash_reason` the Worker does not retry
(`forge_install_out_of_memory`, `forge_install_java_incompatible`) when that
crash is newer than the row's `updated_at` (`observed_at > updated_at`), since
the next attempt fails the same way. An intent commit or an edit of the row
bumps `updated_at`, so any such write after the crash re-arms one restart
([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6 lists them). A narrow write
leaves it as it is: an observed-state write, a backup-retention change, a pin
change or a working-set condition.
The server read and the status snapshot report the same rule as
`crash_not_restarted`. A stop of a crashed
server leaves `observed=crashed`. The Worker no
longer holds the instance, so it reports nothing more, and the crash stays
recorded as why the server is down. `(stopped, crashed)` with no assigned Worker is at rest and
startable.

**The last crash.** `crash_reason` and `crash_detail` ride the observed-state
write: the write that records `crashed` stores the report's reason and detail,
and the next write of any other state clears both, under the same ownership
and freshness guards (issue #3281). A Worker disconnect, and so a graceful API
restart, keeps both, because it leaves a crashed server `crashed` (issue #3885).
Under a stopped intent it moves only that row's `observed_at` to the
disconnect, so the release the reconciler owes it waits a full grace from
there.
So the server read and the status snapshot can
explain a crash to a client that missed its live frame, and the reconciler can
tell a crash that recurs on every attempt from one a restart may fix. A stop of
a crashed server keeps both, as it keeps `observed=crashed`.

**`assigned_worker_id` nullability and the missing FK.** A server is not
permanently assigned to a Worker (FR-WRK-6). The column is null when stopped/unplaced,
set on placement (FR-WRK-3), and cleared when a stop releases the server, so it
can be re-placed after hydrate (FR-WRK-4), or when a failed start is undone
(`StartServer._compensate`, `_unassign`). A stop whose final snapshot the Worker
refuses `BUSY` or `UNAVAILABLE` keeps it set, with the refusal in
`final_snapshot_refusal`, until a retry of the snapshot settles, an operator
releases the server without it, or its Worker stays away a full grace (issue
#3697). A stop while that Worker is not connected releases nothing (issue
#4111). A Worker disconnect does not clear the column:
the API marks the Worker's servers `observed=unknown` (a crashed one stays
`crashed`) and they stay assigned to it. A server whose Worker never comes back
is released by an operator stop (one held by a refused final snapshot, by the
release without it) and re-placed by a start, a server pinned to that Worker
once a platform admin has changed its pin ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6,
"A Worker that never reconnects"; whether the API should do it on its own is
issue #3809).
The server row survives the Worker; the Worker holds no authoritative state. The
column is a **plain nullable uuid with no foreign key**: there is no durable `worker`
table to reference (Section 7), so the API clears it on those paths, not a DB
`ON DELETE SET NULL`. Should a
later design add a `worker` table, the FK (with `ON DELETE SET NULL`) can be
introduced alongside it without changing this column's semantics.

### The per-server lifecycle lock

The at-rest-gated operations (a restore, a server delete, the file, plugin and
resource-pack changes, an update, a backup's creation, upload and deletion) and a
start's desired-state flip serialize per server on the **lifecycle lock**. It is
a session-level advisory lock keyed by a 64-bit hash of the server id, held on a
dedicated connection across the operation's several transactions and its storage
writes. A waiter gives up after a few seconds with `409 server_busy`
([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.2 sizes the pool for it).

A start takes it twice (issue #5939). Under the first hold it makes its checks
and writes an accepted `eula.txt`. It then downloads the server's JAR, if it needs
one, with neither the lock nor a transaction held, since that can take minutes.
Under the second hold it makes every check again and commits its flip. A change
that commits in between therefore ends the start with that check's own refusal,
such as `404` for a delete and `409 invalid_transition` for another start. An
update that changed the server's type or version, or another start that was
stopped again, ends it with `409 transition_conflict`.

A server's creation holds it too, from before its row commits until its last
create-time write: the seed of `server.properties` and `eula.txt`, and for an
import the publish of the archive and its plugin rows (issue #4045). Each of
those writes publishes on its own, so a start admitted in between would hydrate
the working set half-written. The id is new, so nothing else holds its lock; a
start racing the creation waits for it, and one still waiting when the acquire
budget runs out, as behind a large import, is the `409 server_busy`. A creation
that fails after its row commits (`503 seed_failed`, or `503
bedrock_port_range_exhausted` when its Geyser finds no free Bedrock port, #5843)
leaves the row and what was
written, and the row's `creation_incomplete` set (issue #4065), so a start after
it is refused `409 creation_incomplete` rather than hydrating that. A delete that
takes the creation's lock once it is lost (below) can remove the row first; the
503 then names no server (issue #4416).

PostgreSQL releases the lock when its session ends (a dropped connection, a
database restart, a terminated backend) and tells the holder nothing, so another
operation on the same server can take it while the first still runs (issue
#3927). So the holder checks that its own session still holds it, a query of
`pg_locks` on the lock's connection, right before each write that relies on the
lock, or before each run of such writes. A lock found lost, or a check that
fails or gets no answer within five seconds, stops the operation before that
write with `503 lifecycle_lock_lost`, and leaves what any failure at that point
leaves. Closing a connection that stopped answering takes up to two seconds
more. A restore and a server delete check inside the storage call, under the
per-server storage lock, right before the restore's flip and the prune's first
removal, so the slow copy or pack before them is covered too. A restore that
loses the lock after its flip answers `503 restore_incomplete` instead, as the
restored files are live and only the steps after the flip were skipped. It
answers the same when one of those steps fails on a store or database outage and
has no answer of its own, such as the removal of a client-only jar or the clear
of `restore_incomplete` (#6377). A restore whose store could not confirm its
flip answers `503 publish_unknown` in both cases, as for any failure after that
flip (#6437). A
create or an import whose server row is committed, and an update whose row
change is, answer `503 seed_failed` instead, as for a write that fails after
that commit (Section 9). A route that audits a busy lock records a lost one as
an `error` event. A loss that only the release finds is logged, not raised: every write the
operation made followed a check that passed, so it answers as it finished, with
its result or its own error. A release whose unlock gets no answer within five
seconds is logged the same way, and closes the lock's connection, which ends the
lock with its session (issue #3948).

The lock needs a direct or session-pooled connection to PostgreSQL. Behind a
transaction-mode pooler a session-level lock does not hold, and the check passes
or fails by chance, so that setup is unsupported. A pooler's own errors would
answer `500 internal_error`, not `503 database_unavailable`: PgBouncer reports
some of them with SQLSTATE `08P01`, which is not an outage
([`AUTH_API.md`](AUTH_API.md) Section 2).

What remains is the window from a check until the writes it guards are done: a
lock lost there goes unnoticed, and closing it would take fencing tokens that
neither the database writes nor the storage backends check.

### The API process lock

The API runs as one process per database (issue #3903;
[`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 4). At startup, before it
touches the store, it takes a session-level advisory lock on the fixed key
`0x6D63_7364_0002` and holds it on a connection of its own, in AUTOCOMMIT, until
it exits; it releases it after the rest of its shutdown. An advisory lock is
scoped to its database, so the lock is per database. A second API process waits
up to 10 s for it, then logs an ERROR naming the holder's session (pid, client
address, connection time) and does not start. Every 10 s the holder checks
`pg_locks` for its own session. A lock lost with its session is taken again on a
new one. A lock another session holds by then stops the process at once,
whether that session is another API process's or the process's own former one
that has not ended yet, as on a stalled connection to a remote database. The
operator commands do not take it. Like the lifecycle lock, it needs a direct or
session-pooled connection.

### `worker` — no table (in-memory registry)

**Decision: there is no durable `worker` table.** Worker registration,
capabilities, and liveness live **only** in the in-memory `WorkerRegistry`
([`ARCHITECTURE.md`](ARCHITECTURE.md) Section 5.1), fed by the control stream.

*Rationale.* Workers are stateless and **re-register on every connect**
(FR-WRK-4), so the registry is rebuilt from live connections rather than read
from the DB on startup. Liveness (FR-WRK-2) is inherently runtime state, not
durable data. With a single API instance (NFR-SCALE-1) a durable worker table
adds nothing the registry does not provide, while creating a DB ↔ registry sync
liability (stale rows, write-through on every heartbeat). Accordingly the registry
is in-memory and `server.assigned_worker_id` is a plain nullable uuid with no FK.
The one Worker fact that is operator intent rather than runtime state, drain, is
persisted on its own in `worker_drain` (below).

*Possible later shape.* A later design that needs registrations to survive API
restarts, or wants cross-instance visibility, can add a `worker` table by
migration **without breaking changes** — the `server.assigned_worker_id` column
exists and the FK (`ON DELETE SET NULL`) is layered on at that time. That shape
would be, roughly:

> | Column | Type | Notes |
> |---|---|---|
> | `id` | uuid PK | |
> | `name` | text | `UNIQUE`; operator-facing identifier |
> | `capabilities` | jsonb | advertised drivers + resources (FR-WRK-1), placement input (FR-WRK-3) |
> | `last_seen_at` | timestamptz nullable | last heartbeat (FR-WRK-2); a durable echo of live liveness, not the placement source of truth |
> | `created_at` / `updated_at` | timestamptz | |
>
> This table is **not** part of the schema; it documents a possible later shape
> only.

### `worker_drain`

The Workers an operator has drained (FR-WRK-5). One row per drained Worker id.

| Column | Type | Notes |
|---|---|---|
| `worker_id` | uuid PK | the drained Worker's id (registration admits only UUIDs, [`CONFIGURATION.md`](CONFIGURATION.md) Section 6.1 `worker.id`); **no FK**, since there is no `worker` table |
| `drained_at` | timestamptz | when the Worker was first drained; a repeated drain keeps it |

*Rationale.* Drain is the operator's decommissioning intent, durable in the same
way a server's `desired_state` is, so it must survive an API restart; the
registry alone kept it across a Worker reconnect only (issue #3535). The row is
the intent, not a Worker record: liveness, capabilities, and the drain flag the
registry reports stay in memory. `PUT /workers/{wid}/drain` inserts the row
(idempotently) and `DELETE` removes it, each committing before the registry's
flag changes. At startup the API loads every row into the registry before the
control-plane gRPC server accepts a registration, so a drained Worker that
re-registers after a restart comes back `draining` and stays excluded from
placement. A row whose Worker never returns (a decommissioned host) stays and is
inert: the drain endpoints answer `404` for a Worker that is not registered, so
it can only be cleared once that Worker has registered with the running API.

### Player groups

Reusable, Community-scoped player lists (OP / whitelist) attached to many servers
and synced to a server's `ops.json` / `whitelist.json`. Four normalized tables
(matching the relational model of the rest of this document, Section 2). The
group tooling lives in a `groups` slice **inside the servers bounded context** —
player groups are server-content tooling, not membership/authz, so the Community
context stays pure authorization. The Community-level permission codes guarding
the endpoints are `group:read` / `group:manage` (Appendix A).

#### `player_group`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `community_id` | uuid FK → `community.id` | `ON DELETE CASCADE` |
| `name` | text | unique within `(community_id, kind)`. The API stores it trimmed and writes at most 100 characters (code points, as for a server name, #4521); the column has no limit, so a row written before that rule can hold a longer name, which reads return as stored |
| `kind` | text | `op` / `whitelist` (CHECK enum); immutable for the group's lifetime (it selects the target file) |

Constraints: `UNIQUE(community_id, kind, name)` — a group name is unique per
Community per kind, so `op`/`admins` and `whitelist`/`admins` coexist.

#### `group_player`

A player row under a group (the player set). Membership is keyed by
`player_uuid` (the upsert key): adding an existing uuid updates its username.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `group_id` | uuid FK → `player_group.id` | `ON DELETE CASCADE` |
| `player_uuid` | uuid | the Minecraft account uuid (the file's stable key) |
| `username` | text | display name written into the file |

Constraints: `UNIQUE(group_id, player_uuid)` — one row per player per group.

#### `server_group`

The many-to-many attachment join between groups and servers.

| Column | Type | Notes |
|---|---|---|
| `group_id` | uuid FK → `player_group.id` | `ON DELETE CASCADE` |
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE` |

Primary key: composite `(group_id, server_id)`. Both FKs cascade, so deleting a
group or a server tidies its attachments automatically. Index
`ix_server_group_server_id` on `server_id` covers the reverse lookup direction
(`list_groups_for_server`).

**File-sync posture.** On any change
that affects an attached server's authoritative player file — attach, detach, or a
player add/remove on an attached group — the API regenerates that server's
`ops.json` (kind `op`; entries `{uuid, name, level, bypassesPlayerLimit}`, level
defaulting to 4) or `whitelist.json` (kind `whitelist`; entries `{uuid, name}`)
through the existing at-rest file write seam (versioned). The file is the
**union-merge** of every attached group of that kind, ordered by uuid so it is
byte-stable diff-to-diff. **Only at-rest servers are written at the time of the
change.** A running or otherwise unsettled server cannot be: the Worker's live
working set, and the final snapshot taken from it at stop, would overwrite the
authoritative copy, and a hydrate only ships whatever that copy holds. So every
change also records, in its own transaction, a `server_group_sync_pending` row
for each affected server, and the server's **next start** regenerates the owed
file from the then-current union before it decides whether to hydrate:

- The start does this under the per-server lifecycle lock and only for a stopped,
  unassigned server, i.e. after the previous run's final snapshot has settled, so
  no snapshot publishes over the regenerated file. A start that finds the
  assignment still held by that snapshot is refused at once with 409
  `transition_conflict`, so it cannot go on to launch once the hold is released.
- A change to a group itself (rename, player add/remove, delete) locks the group
  row before it reads the group, writes anything or lists the attached servers,
  so a concurrent attach either is in that list or waits for the change; no
  attached server is left without a row. Taking the lock before the player rows
  are written keeps a player edit and a group delete on one lock order, and
  reading under it means a change behind another sees what that one committed:
  an edit keeps the earlier edit, and a second delete finds the group gone. The
  lock matches the group's community as well, so a request naming another
  community's group locks nothing.
- Recording the row locks the server row (`FOR KEY SHARE`, in id order). That
  holds off the server's deletion, an observed-state write (it locks the row
  `FOR UPDATE`) and a change of a unique column such as the slug, but not a plain
  update such as a `desired_state` or assignment change. A detach and a group
  delete record their rows before they remove any `server_group` row, the order
  a server deletion takes: the server row, then its attachments.
- The write advances the working-set generation like any at-rest edit, so a
  Worker still holding the previous run's scratch hydrates instead of booting the
  pre-change file ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1).
- A file whose bytes already equal the union is not rewritten: the change was
  made at rest, or it undid one the store never held, such as a player added
  while the server ran, written by a restart, and removed again.
- The store's file says nothing of the working set a Worker holds. A start that
  skips the hydrate, because its Worker holds a working set at least as new as
  the store's (a stop whose final snapshot failed leaves one), runs that set,
  which may still hold the pre-change file. So the start carries the owed files
  on its `StartServer` command, and the Worker writes them into the set it
  launches, as on the reconciler's re-dispatch (below). A start that hydrates
  carries them too, with the files a launch wrote into a Worker's working set
  that no snapshot has published yet (below). A start that skips the hydrate
  carries those only when its Worker's set is not known to hold them.
- A storage failure fails the start with 503 `seed_failed` before anything is
  launched, and the row stays for the next attempt. A directory at the file's
  name fails it with 409 `launch_file_is_a_directory` instead, since no retry
  clears it: the user deletes the directory (#4608).
- The rows are cleared once the Worker answers that the launch succeeded, each
  only if its `token` is still the one the start read, so a change committed
  meanwhile stays owed for the start after. When the answer of a launch that
  hydrated never comes, the Worker's `running` report records the files as held
  by that Worker instead (below).

The write at the time of the change follows its commit and is best-effort, for
one server (attach, detach) as for several: a failure there is logged and the
change still succeeds, since failing it would not take it back. The row
stands, so the server's next start writes the file (#3317).

**The rule: a group change takes effect at the server's next start or restart
of any kind, crash recovery included** (issue #3271). An admin enforces one on a
running server by restarting it. Which launches apply owed files, and how:

| Launch | Owed files |
|---|---|
| Start (operator or schedule) | Applied, as above. The files also ride its `StartServer` command, for the Worker to write into the working set it launches, the one it holds or the one it hydrated, with the recorded files that set is not known to hold (below). |
| Reconciler placement of an unassigned server | Applied before placing; this launch always hydrates from the store. The files ride its `StartServer` command too, with every recorded one. |
| Restart (operator or schedule) | Applied on the Worker. The files ride the `RestartServer` command, and the Worker writes them into its own working set once the stop has confirmed and before the relaunch, with the recorded files that set is not known to hold (below). |
| Reconciler re-dispatch onto the Worker that still holds the server (typically after a crash) | Applied on the Worker. The files ride the `StartServer` command, and the Worker writes them into the working set it launches. That is its retained scratch, which may be newer than the store, or the store's working set when the Worker does not hold that one and the re-dispatch hydrates it first, as it always has. The recorded files that set is not known to hold ride it too (below). |

The two launches on the Worker relaunch a working set the store does not have
yet, so they write nothing to the store and force no hydrate; a hydrate there
would roll the world back to the last snapshot. The Worker writes each file as a
file edit is written ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5,
`edits_before_launch`), under the launch's reservation, so no instance of the
server is running while it writes. A write the Worker refuses fails the launch,
and nothing is launched on the file it was to replace: a failed restart leaves
the server stopped, and the reconciler's re-dispatch then carries the same
files. Once the Worker answers that the launch succeeded, the rows are cleared,
each only if its `token` is still the one the launch read, and the file of each
row the launch read is recorded in `server_group_sync_unpublished` as held by
that Worker, whatever the token (#6348).

The store gets those files only with a snapshot of that working set. Until one
publishes, the store holds the older files, and a start hydrates them when a write
at rest has moved the store past the Worker's working set, when it starts on
another Worker, or when the Worker has lost that working set. So a launch carries
the recorded files, as it carries the owed ones, over any working set that may
not hold them, and no start writes them to the store: that write would make a
start on the Worker holding the newer working set hydrate over it and roll its
world back. If the Worker loses that working set, the next start, on any Worker,
hydrates the store's older world and writes the files over it, and so does every
later launch until a snapshot of a working set known to hold them publishes them
(below).

Each record names the Worker whose working set holds the file. A successful
launch names its Worker for each record it read, since it carried or kept every
one, and a hydrate names none, since it replaces the set with the store's older
copy; it does so before it is sent, so a hydrate whose answer is lost counts too.
A hydrate that fails before it replaces the set, as when the Worker refuses it
because an instance of the server already runs there, names again the Worker each
record named before.
A launch that reuses the named Worker's working set (a restart, a re-dispatch or
a start that skips the hydrate) does not carry a recorded file that has no row in
`server_group_sync_pending`. That set holds it as the last launch there wrote or
kept it, with what the game changed since, such as an operator added with `/op`,
and a relaunch keeps those changes. This rests on two facts. A group change made
while a Worker holds the server records a row, which only a launch carrying it
clears, once its success is answered or, for one that hydrated, once its Worker
reports the server running (below): the clears at rest below run only while the
server is at rest and released, under its lifecycle lock. And a change at rest that leaves no row
writes the store, so every start hydrates.

A snapshot clears the records of the files its working set holds, the ones that
name its Worker. The stop's final snapshot, when it publishes, clears each such
record, and a periodic or on-demand snapshot of the running server the ones it
read before it was dispatched, since a restart can write the files while a
running snapshot still packs the working set from before it. A record that names
no Worker stays: the last launch that carried its file may have been refused
before it wrote it, and a snapshot of that set then publishes the older copy
(#6365). Only the success of a launch carrying the file names a Worker again, or
the `running` report of one that hydrated and whose answer never came.

A launch that hydrated its Worker and whose answer never came, lost or later
than the API waited, may be running there. Each row it carried, here and in
`server_group_sync_unpublished`, records that Worker in `sent_to_worker_id`, only
while the row still holds the token the launch read. When that Worker's
`running` report lands, each such row here clears and its file is recorded in
`server_group_sync_unpublished` as held by that Worker, and each such record
there names it, both with no `generation` (#6390). The Worker refuses a hydrate
while it holds an instance of the server, and a start while it holds one
without writing anything, so each instance it reports running after the hydrate
landed was launched by that launch or a later one, and a later one carries every
row still owed. A launch that skipped the hydrate, or a restart, records
nothing: the instance the Worker reports may be one from before it, which the
report does not tell apart. After one of those whose answer never came, the next
launch writes the file again, even over the set that holds it, and drops what
the game changed in it since.

A snapshot that published while the API never recorded its answer leaves its
records: the answer was lost, or a retry of the final snapshot found the working
set gone, or the release found the row released already. The store's stamp still
says it: it names the Worker whose snapshot published the current generation
([`STORAGE.md`](STORAGE.md) Section 2), and each record names the generation
read once the launch that named its Worker succeeded. A start, before it reads
the files it owes and before it writes the store, drops each record whose Worker
published the store's current generation above the record's: that snapshot took
a set packed after the launch, which holds the file, so the store holds it
(#6368). Only a publish whose commit flipped the store to it counts: a commit
writes the stamp before it flips the store's current working set, and one whose
flip failed leaves the stamp naming its Worker over the working set from before.
The stamp records the snapshot it was written for, and the store compares it
with the one it serves ([`STORAGE.md`](STORAGE.md) Section 2). A write at rest
since names the API as the publisher, so the record stays, and the next launch
writes the file again. The start's own writes name the API too, so the drop
commits in a transaction of its own before them: the `eula.txt` of a start
that accepts the EULA (#6405), and the owed files. A start that fails after
such a write, as one no Worker can take, keeps the drop (#6414). The steps an
interrupted restore or plugin change left, which a start runs before either,
are writes at rest of that operation.

The generation is read only once no upload of the server from that Worker is
in flight, and is null while one is: the count a start's hydrate waits on
([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). The Worker runs a launch of
a server only once a snapshot of it queued ahead has answered, and a snapshot
body that outlives its answer, at its deadline or with its session, can no
longer start an upload. So a set packed before the launch can publish after it
only through an upload the API goes on committing after the snapshot answered.
Such a publish would name the Worker above the generation with the older copy.
A record with no generation stays until a snapshot's answer clears it.

Pushing live changes to a running server via the Worker (EditFile + RCON reload)
is deferred: not implemented.

The row is also what separates a file a group change made stale from one no
group ever managed: a server with no row, here or in
`server_group_sync_unpublished`, keeps its `ops.json` / `whitelist.json` exactly
as the game and the operator left them, including changes made in-game (`/op`,
`/whitelist add`). While a file a launch wrote is still recorded there, a launch
writes it again over a working set not known to hold it, such as the store's
older copy. Detaching or deleting
a server's last group of a kind records a row too, and its regeneration is the
empty list.

When the write at the time of that change lands, because the server is at rest
and released, the file then holds the empty list it was owed and no group
manages it any more, so the write clears the row (#6095), and the record in
`server_group_sync_unpublished` of a file a launch wrote. It clears the row too
when it finds the file already empty and writes nothing, unless a file a launch
wrote is recorded: the store did not move, so a start on the Worker that holds the
launch's working set can skip the hydrate and run the file the launch wrote there,
and only the row makes that start carry the empty list (#6325). When the
server could not be written then (it ran, or a stop still held it), or the write
failed, the row stands. A Files operation that then writes the root file at rest
clears it, and that record, too, while no group of the kind is attached: a save,
an upload or an archive extract, a version rollback, or a file rename onto it.
The file it wrote is what the next start launches. Both clears read the row
before the server's groups and clear it only while it still carries the token
they read, so an attach committed in
between keeps its row. A save on a running server does not clear it: it lands in
the live working set, and the store gets the file only with the stop's final
snapshot. With the row standing, the next start writes the empty list over
whatever the file holds by then. While a group of the kind is still attached,
neither write clears the row, so the next start regenerates the file over an
edit saved before it.

A backup restore records a row too (#4822), for each kind that has a group
attached when it runs, right before it publishes, so an API killed after the
publish still owes the files (#5811). The restore republishes the backup's `ops.json` /
`whitelist.json`, and a launch since the last group change may have cleared the
row that change left. The restore does not write the files, so until the next
start the store holds the backup's copy. The next start regenerates each from
the current union: an entry of the backup's file that no attached group holds,
a member removed since or a player added in-game, is not in the file it
launches. A kind with no group attached gets no row from the restore and keeps
the backup's file, unless a row an earlier change left still stands, or a file a
launch wrote is still recorded in `server_group_sync_unpublished`. That
includes a kind whose last group was detached or deleted after the backup was
taken, once the row the detach or delete left is cleared: by its own write at
rest, by a Files write of the file, or by a launch.

An instance a server adopts records a row too, for each kind that has a group
attached, with the write of `observed=running` that clears the server's
`awaiting_hydrate` (Section 9, `server:adopt_instance`;
[`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). The server does not record
who set that mark, so the instance may be one that no launch of the store's
working set started, whose snapshots publish its own files. The server's own
instance, when a re-sent start that hydrates has marked the server again, gets
the rows too, and the next start after a stop writes the group lists over what
the game changed in those files. A start that keeps its Worker without
learning whether such an instance runs there (its hydrate refused `BUSY`,
`UNAVAILABLE` or `EXPIRED`, left unanswered, or not sent because the wait for
that Worker's uploads ran out) records no row: while the mark stands nothing
publishes from that Worker but an upload that passed the data plane's check
before the mark was set, and a retry that hydrates and launches there keeps the
in-game changes the last snapshot published (#6439). A retry that skips the
hydrate clears the mark before its start, so when the Worker refuses that start
because the server runs there, the write of `observed=running` adopts nothing
and records no row either.

#### `server_group_sync_pending`

One row per server and kind whose file is owed a regeneration.

| Column | Type | Notes |
|---|---|---|
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE` |
| `kind` | text | `op` / `whitelist` (CHECK enum) |
| `token` | uuid | replaced every time the row is recorded again; a launch, or an at-rest write of the file while no group of its kind is attached, clears the row only while it still holds the token it read |
| `sent_to_worker_id` | uuid, nullable | the Worker a launch that hydrated it carried the row to, when the launch's answer never came, set only while the row still holds the token the launch read; that Worker's `running` report clears the row and records the file in `server_group_sync_unpublished` as held by it. Null when the row is recorded again. No FK, as `server.assigned_worker_id` |

Primary key: composite `(server_id, kind)`.

#### `server_group_sync_unpublished`

One row per server and kind whose file a restart or a reconciler re-dispatch wrote
into a Worker's working set and no snapshot is known to have published. While the
row stands, a launch carries the file over any working set other than the one the
row names.

| Column | Type | Notes |
|---|---|---|
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE` |
| `kind` | text | `op` / `whitelist` (CHECK enum) |
| `token` | uuid | replaced every time a launch records the row again; a snapshot of the running server clears the row only while it still holds the token read before the snapshot was dispatched, and only if the row named the snapshot's Worker then. The stop's final snapshot, when it publishes, clears every row of the server that names its Worker. An at-rest write of the file while no group of its kind is attached clears the row, and so does a start that finds the store's current generation published by the row's Worker above its `generation`, only while the row still holds the token read |
| `worker_id` | uuid, nullable | the Worker whose working set holds the file; a successful launch names its Worker for each row it read, only while the row still holds the token it read, and a hydrate sets it null for every row of the server. A hydrate that failed before it replaced the set puts back what it set null, with `generation`. No FK, as `server.assigned_worker_id` |
| `generation` | bigint, nullable | the store's working-set generation read once the launch that named `worker_id` succeeded; null with no `worker_id`, when the store could not be read, when an upload of the server from that Worker was in flight then, or when a `running` report named `worker_id`, and then no start drops the row |
| `sent_to_worker_id` | uuid, nullable | as in `server_group_sync_pending`; that Worker's `running` report names it in `worker_id`. Null when a launch records the row again or names a Worker for it. No FK |

Primary key: composite `(server_id, kind)`.

### Server plugins

One row per plugin/mod jar installed in a server's content directory (`mods/`
for Fabric/Forge/NeoForge, `plugins/` for Paper). Like player groups, the tooling lives
inside the servers bounded context — a plugin shares the `Server` aggregate and
its at-rest state policy. **Metadata only**: the jar bytes live behind the
`Storage` Port (STORAGE.md) in the content-addressed plugin cache, keyed by
`sha256`; a cached blob no row references is reclaimed by the plugin-cache GC
([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.12). The endpoints are guarded
by the `plugin:read` / `plugin:manage` permission codes (Appendix A).

#### `server_plugin`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE`; indexed (`ix_server_plugin_server_id`) for listing a server's plugins |
| `rel_path` | text | path within the working set, e.g. `mods/fabric-api.jar` |
| `filename` | text | the jar filename (sanitized to a basename at ingest) |
| `display_name` | text | operator- / catalog-facing name |
| `description` | text nullable | optional description |
| `loader_type` | text | `mod` / `plugin` (CHECK enum) — the loader family the jar targets |
| `source` | text | `local` / `modrinth` / `geyser` / `unknown` (CHECK enum). `geyser` is GeyserMC's own download API, the only publisher of the Floodgate-Spigot build Modrinth does not carry for Paper ([`BEDROCK.md`](BEDROCK.md)). `unknown` is provenance lost in a backup restore: a jar re-ingested against the restored filesystem is matched by `checksum_sha512` against the catalog rows on the same community's servers to recover its origin, and marked `unknown` only when no match is found — so the loss is recorded honestly instead of asserting a `local` manual upload. Another community's rows are never matched: an import states its rows' catalog fields, and what a community installed is not another's to see. So a jar that only another community installed comes back `unknown` (#6230). A jar of a Modrinth modpack that Modrinth does not know by its SHA-512 is `unknown` too: it was not uploaded by hand, and its origin is not known (issue #4987). `modrinth` / `geyser` are the catalog sources whose latest version is re-resolvable, so only they support an in-place update check; a `local` upload or an `unknown` row has no upstream |
| `source_project_id` | text nullable | catalog project id, when catalog-sourced; the key catalog dependencies are matched against first. A dependency is also present when its project's id or slug equals a manifest id a row provides (`mod_identifier` or `provides`): a jar uploaded by hand has no project id, and that is how it satisfies one (#4742, #4915). The Plugins checklist makes no catalog request, so it knows a slug only as a row's `catalog_dependencies` stored it ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.14). An install stores the project's canonical id even when the request named its slug, so the one-version-per-project guard sees an install by slug and one by id as the same project (#4738). A row from an install by slug made before that fix holds the slug; the guard also matches the identifier the request sends, so an install that names that slug is refused against it, while one that names the canonical id still passes and adds a second row, as before the fix |
| `source_version_id` | text nullable | catalog version id, when catalog-sourced. A backup restore that puts other bytes under a catalog row's jar keeps the row's source and project, and takes this and `version_number` from a row of that source and project, on a server of the same community, that records a version for the restored jar's `checksum_sha512` (#6230). With none, both are NULL: the version is not known, and the update check offers the project's latest. A row whose `checksum_sha512` is NULL cannot tell whether its jar changed, and keeps both (#6006) |
| `version_number` | text nullable | the version string as published: the catalog's label for the version, which can differ from the version the jar declares (`v5.4.113-fabric` for `5.4.113`). A dependency's range is not compared with it but with `provided_versions` (#4743). The one exception is Resolve choosing a catalog version to import: it checks the range against this label, because the jar is not downloaded until it is installed |
| `checksum_sha512` | text nullable | SHA-512 of the jar bytes at install (Modrinth integrity verification). A catalog install or update records it for both sources: Modrinth's published one, which the download is checked against, and for GeyserMC, which publishes only a SHA-256, the one computed from the bytes. A `geyser` row written before that holds NULL (#6006). Indexed (`ix_server_plugin_checksum_sha512`): the download cache maps a published SHA-512 to the cached `sha256`, so the same version is not re-downloaded per server. That lookup spans communities, so a cached jar whose bytes do not have the published SHA-512 counts as a miss, and the file is downloaded. An import computes this and `sha256` from the archive's jar, never from the hashes the archive states, and leaves both NULL for a row whose jar the archive lacks (#5775) |
| `sha256` | text(64) nullable | content address of the jar in the content-addressed cache: identical content shares one cached blob keyed by this hash. A row with no cached blob recorded is NULL and is simply not deduped |
| `size_bytes` | bigint nullable | jar size |
| `enabled` | bool | NOT NULL, defaults true. Tracks the `.disabled`-suffix rename convention: a disabled plugin's `rel_path` ends with `.disabled` |
| `installed_by` | uuid nullable | the user who installed it; **soft reference** (no FK) so the row survives the actor's deletion (Section 9) |
| `mod_identifier` | text nullable | the jar manifest's declared id; NULL when the jar carried no recognized manifest. An ingest or an import stores at most 128 characters, twice what Fabric and Forge allow, and a warning gives the length and first 16 characters of an id it does not store (#5010). An ingest takes a manifest whose id is longer for one without an id, as it does a garbled one, and one with a NUL or a lone surrogate in any value it would store, which PostgreSQL refuses (#5851). An import stores such an entry as an install of its jar would: NULL here, and nothing in `provides`, `aliases`, `provided_versions`, `dependencies` or `mc_versions`; its other fields, `side` and the catalog's among them, as exported. The id is never cut, since a cut id could name another mod |
| `provides` | jsonb nullable | the other ids the jar satisfies: its declared aliases (Fabric/Quilt `provides`, and `plugin.yml` `provides`), and the id and aliases of each mod nested in a Fabric jar, which its `fabric.mod.json` lists under `jars`, at every level (#4745). Nested jars are read within caps on their depth, count and bytes; one past a cap is skipped and the install goes on. A Forge or NeoForge jar provides the id of each `[[mods]]` entry after the first, and their `[[dependencies.<id>]]` are stored in `dependencies` with the first's (#4889); its nested jars are not read. An ingest or an import stores an id of at most 128 characters, and the ids in order while they take at most 64 KiB, measured as JSON; a warning says how many it left out (#5020) |
| `aliases` | jsonb nullable | `{mod id: [id, ...]}`: for each mod in a Fabric or Quilt jar, its own or a nested one, the ids that its descriptor declares in `provides` (#5619). Fabric Loader has to load a copy of each top-level mod, the jar itself or one nested in another jar, and beside it no separate copy of an id that it declares. So an id that every copy of a top-level mod declares, among the enabled plugins of a place, is held: it has the versions of those copies alone. It is not held when the column of a plugin with such a copy is NULL, or when another mod declares the top-level mod's id. Of the disabled plugins, only one with another copy of that mod could change this once enabled: its copy counts beside the held versions when it declares the id too, and every copy of the id does when it does not. NULL is not known, and every copy of its ids counts: a row written before `0063`, a jar of another loader, one whose copies of one mod declare different ids, or an entry past 64 KiB |
| `provided_versions` | jsonb nullable | `{id: [version, ...]}`: the versions declared for `mod_identifier` and for each id in `provides` (Fabric `version`, Quilt `quilt_loader.version`, Forge/NeoForge `mods.toml` `version` of each `[[mods]]` entry, whose `${file.jarVersion}` is read from the jar's `MANIFEST.MF` `Implementation-Version`). A nested mod's ids take the version that mod declares, and an id that the jar and its nested mods provide more than once lists each copy's version once (#4745; one version an id from `0057`, a list from `0058`). Dependency ranges are compared with it (#4743). Fabric Loader loads one copy of an id, any one that all the requirements on it accept. So the requirements of the enabled plugins that load in one place, the server or a player's machine, are met when one copy's version is in the ranges of them all (#5576), and a `breaks` fires only when each copy that they accept is in its range, or in that of another `breaks` (#4745, #5621). It does not fire on a mod that only nested jars have and that no plugin requires, by its id or an alias, since the loader leaves that mod out (#5737). An id that a top-level mod holds has the versions of that mod's copies alone (`aliases`, #5619). An id it does not name has an unknown version, which is never a finding: a requirement on it is met, and a ranged `breaks` on it does not fire. A copy that declares no version, or one longer than 128 characters, makes its id unknown, and so do more than 8 distinct versions of one id, in the row or across the server's rows (`catalog_deps.add_copy`) |
| `dependencies` | jsonb nullable | manifest dependencies: `[{mod_identifier, version_range, required, conflict}]`. A `version_range` longer than 512 characters is unknown and is not compared: a requirement with it on a present id is met, a `breaks` with it does not fire, and Resolve choosing a catalog version to import ignores it (`version_range.MAX_RANGE_CHARS`, #4902). The checklist and Resolve compare at most 64 KiB of ranges for one server, `mc_versions` included, each distinct range on an id counted once. One past that, in the order of the plugins, is read as one that is too long, and the API logs a warning (`catalog_deps.MAX_SERVER_RANGE_CHARS`, #5801). An ingest or an import stores such a requirement with the range `""`, which any version meets as well, and leaves such a `breaks` out, as it does an entry whose `mod_identifier` is longer than 128 characters, with a warning that says how many (#5020). An ingest or an import stores at most 128 entries, and a warning says how many it left out (#4994). An ingest keeps the first in the order the parser reads them: Fabric `depends`, `recommends`, then `breaks`; Quilt `depends`, then `breaks`; Forge and NeoForge the tables of each `[[mods]]` entry in turn; a `plugin.yml`'s `depend`, then `softdepend`; a `paper-plugin.yml`'s `dependencies.server` entries, each required unless its `required` is false, as Paper reads them, or else the entries of its legacy `dependencies` list, which Paper migrates, each optional unless its `required` is true; an entry that is not a mapping is not read, nor is a legacy one with `bootstrap: true`. An entry's `required` may come from a mapping merged into it with `<<`, written there or named by an alias, as Paper 26.3 reads it (#6026). A `paper-plugin.yml`'s `depend`, `softdepend` and `dependencies.bootstrap` are not read. An import keeps the first its export descriptor lists |
| `mc_versions` | jsonb nullable | the declared compatible Minecraft versions. An entry longer than 512 characters is not compared and covers any server version (#4902). So does the whole list when an entry is past what is compared for one server (`dependencies`, #5801). An ingest or an import stores none, which covers any server version too, when an entry is longer or the list takes more than 4 KiB, measured as JSON, with a warning (#5020) |
| `side` | text | `server` / `client` / `both` (CHECK enum). NOT NULL, server default `both` (the safe default — a `both` jar is present everywhere). Governs working-set presence: only a jar with side in {`server`, `both`} deploys to the running server; a `client`-only jar is tracked and cached but never placed. Paper plugins are always `server` (Paper/Bukkit plugins are server-side only; a Paper server accepts no other value) |
| `mod_sides` | jsonb nullable | `{mod id: "server" / "client" / "both"}`: for each mod in a Fabric jar, its own and the nested ones, the side that its own `environment` names, read at ingest; empty when all are for both. A mod nested in one for a single side has that side, and one with copies for different sides is `both`. `side` can differ from the jar's, since Modrinth or a user sets it. Fabric Loader skips a mod outside its `environment` before it reads the jars nested in it. So where that is the jar's own mod, the plugin does not load: its `dependencies` and `breaks` do not count. What a skipped mod declares or nests does not count there either; its own id and version still meet a dependency when no mod that the loader reads has that id (#5636). NULL is not known: a row written before `0064`, until its jar is read again, or a jar of another loader. Such a jar counts on both sides, but does not hide a skipped mod's id, and a `breaks` on an id that only such jars have is judged by every copy there, the skipped ones too |
| `catalog_dependencies` | jsonb nullable | the **required** and **incompatible** Modrinth catalog dependencies of the selected version, keyed by project id: `[{project_id, required, slug, title}]` for a required one, and `incompatible` in place of `required` for the other. An incompatible one is a conflict in the checklist. A different namespace from the manifest `dependencies`, which many popular mods leave empty; local uploads carry none |
| `manifest_parser` | text nullable | which parser read the manifest columns from the jar: a digest of the source of `plugin_manifest.py` and of every project module it imports (#5838). NULL is not known: a row written before `0067`, or manifest columns an import took from its archive. See "Facts an older parser read" below |
| `previous` | jsonb nullable | what a change of the plugin still owes its file: `{"row": {field: value}}`, the values that the change replaced, or `{"row": null}` for an install (#5812). It commits with the changed row and is cleared by a commit of its own once the file step is done. NULL owes nothing. See "A change cut off by a kill" below |
| `created_at` / `updated_at` | timestamptz | |

Constraints: `UNIQUE(server_id, rel_path)` (`uq_server_plugin_server_rel`) — one
row per jar path per server. Indexes on `(server_id)` and `(checksum_sha512)`.
Rows cascade away when their server is deleted; a Community that holds a
server is not deleted (Section 10). The manifest columns
(`mod_identifier`, `provides`, `aliases`, `provided_versions`, `dependencies`,
`mc_versions` and `mod_sides`) and `catalog_dependencies` are nullable. An ingest
writes NULL to `mod_identifier` when the jar carried no recognized manifest, or
only one whose id is past its cap (#5010).

In `aliases` and `mod_sides`, NULL means not known. A row written before the column
was added holds it, but an ingest writes it too: for a jar whose `mod_identifier` it
stores as NULL, whatever the server's loader, and in the cases that the two entries
above give, a Paper jar among them. So a NULL there does not mean that a re-install
would fill it in. An empty object is known: no mod that the ingest read declares an
alias, or each is for both sides. The repository returns the NULL as it is, and an
update of the row keeps it.

To each of the other JSON columns, an ingest writes an empty list (an empty object
for `provided_versions`) for metadata it did not produce, and never NULL. A NULL
there is from before the column was added (`0021`, `0023`, `0057`). The repository
maps it to an empty list or object, and any update of the row writes that back:
enable, disable and a side change do so without reading the jar. So on a row that
old, an empty value does not show that the jar declares nothing until the jar is
read again ("Facts an older parser read" below). That does not pick up
`catalog_dependencies`, which a re-install or an update of the plugin does.

An ingest or an import stores at most 64 KiB of
`provided_versions`, measured as JSON (#4901): it keeps the ids in order,
`mod_identifier` first, and leaves out the first id past the budget and every
id after it. Those ids stay in `provides`, and their version is unknown.

**The row and the jar's file change in one order** (issue #4001). Install,
catalog install, update, enable, disable and side change each commit the row
first and then write, rename or delete the jar's file in the working set. A
failed commit therefore leaves no file that no row describes (#1706, #1826).
Whenever the write, or the rename or delete of the reconcile, raises, the same
use case writes the row back as it was and commits that too, still under the
server's lifecycle lock, before the error reaches the route. A store outage
says nothing about whether the step was applied: on the object backend the
write's answer can be lost after it landed, the pointer rewrite after the
change can fail, or a rename can stop after its copy and before its delete.
Nor does a 4xx the object store answers with, such as a 403 on that delete
(#4817). So on an outage or a 4xx the use case first reads the working set back
(#4231). Install,
catalog install and update check that the jar's path holds the new jar's bytes,
as an update can keep its file's name. Enable, disable and side change check
the clean path, the name the server loads, or the `.disabled` path when the
step leaves the clean one alone. A step that landed keeps its row, and the
request succeeds. One that did not, or whose read-back fails too, is written
back as above, so a repeat converges, and the route answers the outage `503
storage_unavailable` (#3317), or the 4xx as a `500`. An update removes its old file after that step,
in an undo of its own (#4472): a failure there puts the row back on the old
version and leaves the new file beside the old one, and a repeat writes the new
file again and removes the old one. A path the store
refuses answers `422` with the
store's reason (`invalid_path`, `name_too_long`), and a content directory that
is a regular file answers `409 destination_exists` (#4233), on either backend
(#4318). So does anything at the name enable or disable moves the jar to, a
directory (#4351), another file or a symlink on the fs backend that stays inside
the server's files, dangling or not (#4680), on either backend, unless it is a
file that holds the jar the row records or the same bytes as the file being
moved: the copy a move stopped between its copy and its delete leaves. So does
the same at the name a side change, an install or a catalog install writes the
jar to, or an update to a new file name writes the new version to (#4684),
unless it is a file that holds the jar being written, the one the row records or
the new one: the copy an install whose write landed but was taken back leaves.
An update that keeps its file name replaces any file at that name, as it is the
plugin's own jar, but answers the same for a directory there, or a symlink on
the fs backend that stays inside the server's files, with the row unchanged
(#4679).
Enable, disable and side change check that name after the row's commit, and an
outage on the check moves nothing. So they read it back by checking the name
again: what that check refuses with `409 destination_exists` is refused so, with
the row written back, rather than answered with the outage (#4699). Only a step
that passed the check is read back at the clean or `.disabled` path as above.
The one failure that is not undone is a jar missing from the content-addressed
cache as well: no retry can bring its bytes back, so the change stands and
enable, disable and side change answer `409 plugin_jar_missing` (#3437,
Section 9).

**A change cut off by a kill** (#5812). An API killed between the row's commit
and the end of the file step cannot take the row back, and leaves `previous`
set. The change is then ended as above, by what the working set holds: when the
new jar is in place, or the move or delete is done, the row stays and the file
that the plugin had before is deleted; otherwise the row from `previous` comes
back, or the row of an install goes, with the Bedrock port of a Geyser. The
plugin cache is not read, so a jar missing there changes nothing, and a catalog
plugin keeps its source either way. The GC keeps the jar that `previous` names.
What ends it, under the server's lifecycle lock, is whichever comes first:

- the pass at the API's start, a start of the server, an export (#5846), a
  settings edit that writes overrides (#5863), or the next plugin change on the
  server, an uninstall among them (#5850). Each finishes a restore too
  (`restore_incomplete` above), and none ends it while the store owner marker
  refuses (STORAGE.md Section 4.3). All but the pass answer
  `503 seed_failed` when they cannot. The client-mods downloads end nothing:
  they answer `503 seed_failed` while it is set (#6375);
- the steps after a restore's publish, before they reconcile the rows: the
  restored files decide, and no `previous` outlives a restore.

**Facts an older parser read** (#5838). A row whose `manifest_parser` is not the
running API's is read again from its jar, in the background, so a fix of the
parser reaches the plugins already installed. The API's start does it for every
server, after the pass above, and an import and a restore do it for their own
server once they are done. One pass takes one jar at a time, from the plugin
cache, or else, when the cache lacks it or cannot read it, from the server's
files when the file there has the row's `checksum_sha512`. It writes the
manifest columns and `manifest_parser` alone, without the lifecycle lock, and
only while the row still names the same jar and owes no change (`previous`).
`side` stays, since Modrinth or a user can have set it. A row whose jar is
missing or cannot be read keeps its facts and its `manifest_parser`, with one
log line per server, and the next pass tries it again.

**A removal deletes the jar first, then the row** (#3317), the reverse of the
order above, so it never leaves a jar that no row describes. A store outage on
the delete is read back: when the read-back finds the jar gone the row is deleted
and the removal succeeds; otherwise nothing is committed, and the route answers
`503 storage_unavailable` with the row and the jar in place, or with the jar
already gone when the delete landed and the read-back failed too; a repeat
then finds the jar gone and deletes the row. A failed commit after
the delete leaves the row without its jar until a repeat, which finds the jar
gone and deletes the row.

A Geyser that the server loads is what drives `server.bedrock_port` allocation
(Section 7): while the Bedrock gate is on, the port is allocated when the server
gets one, by an install, an enable, a side change, an import, a modpack creation
or a backup restore, and at the API process's startup for a server that loads one
and has no port; it is released on uninstall or on a backup restore that leaves no
Geyser ([`BEDROCK.md`](BEDROCK.md), [`CONFIGURATION.md`](CONFIGURATION.md)
Section 5.13).

---

## 8. Backups, file history, sessions, resource packs & schedules

### `backup`

Retained-snapshot **metadata** for a server (FR-BAK-1, Appendix B). A backup is
effectively a retained snapshot and does **not** depend on a specific Worker
(FR-BAK-2). The archive bytes live behind the `Storage` Port (STORAGE.md);
this row only points at them.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE` |
| `storage_ref` | text | locator of the archive in `Storage` (opaque to the DB) |
| `size_bytes` | bigint nullable | recorded archive size; set by the insert that records the row, once the archive is written (issue #4086). NULL only on older rows: those from before size tracking, and those a create committed ahead of its archive. NULL is reported as "unknown" in statistics — an honest gap, not a wrong total |
| `source` | text | `manual` / `scheduled` / `event` / `uploaded` (CHECK enum). `uploaded` is an off-host archive brought in via the upload endpoint |
| `health` | text | `healthy` / `quarantined` / `unreadable` / `unknown` (CHECK enum). Health of the archive and its contents. A backup created through the integrity-gated create path is `healthy` by construction, as its row is recorded only once the gated archive is written; an `uploaded` archive (which bypasses that gate) is `unknown` until the operator-run integrity sweep (`integrity_sweep_cli`, STORAGE.md) classifies it; a row a check found structurally corrupt is `quarantined` (still restorable with the `?force=true` override); a row whose archive could not be read back at all, or is missing, is `unreadable` (not restorable). The sweep re-checks every row, so a later sound read returns `quarantined` / `unreadable` to `healthy`. NOT NULL, defaults `unknown` |
| `created_by` | uuid nullable | the user who triggered the backup; **soft reference** (no FK) so the row survives the actor's deletion (Section 9) |
| `created_at` | timestamptz | |
| `generation` | bigint nullable | the store generation a `scheduled` backup read before it wrote its archive, so the archive holds at least that generation (issue #4083). A scheduled backup of a server at rest is skipped while the store is still at the generation of the server's newest `scheduled` row whose `health` is neither `unreadable` nor `quarantined` ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.14). NULL for every other source and for rows from before the column; a NULL never matches |

Constraints: index on `(server_id, created_at)` for listing a server's backups
newest-first. Deleting a backup row must also delete the archive in `Storage`;
that two-store cleanup is a use-case concern (orchestrated in `application`), not a
DB cascade.

Creating a backup is the same two-store write in the other order (issue #4086). A
create or an upload writes the archive first and inserts the row, with its size,
in one transaction once the archive exists. The INSERT is sent in a savepoint
before the COMMIT, so a refused INSERT raises before any COMMIT is sent. A failure
after the archive write and before the COMMIT is sent, a cancellation included,
deletes the archive again, best effort. So no row is recorded ahead of its
archive. Once the COMMIT is sent, its outcome is unknown: a COMMIT can apply and
still raise, as when its answer is lost with the connection or the caller is
cancelled while awaiting it. The archive is then kept and a WARNING logged, so a
row that did land keeps its archive. A crash, a delete that fails, or an
unconfirmed COMMIT that did not apply leaves an archive with no row instead: no
listing shows it, and the row-less archive reclaim deletes it once its grace has
passed since a pass first saw it with no row (`rowless_backup_archive`, below;
STORAGE.md Section 4.3).

Backups are downloadable and uploadable: download streams the
archive in its native `tar.gz` form (no recompression); upload validates the
archive (it must open as a gzip tar whose every member passes the restore
member rule, STORAGE.md Section 3.3, bounded by the shared upload cap) before storing it as a `source = uploaded` row, restorable
through the normal restore flow. Per-server (`backup:read`) and platform-admin
statistics endpoints aggregate count / total known bytes / unknown-size count /
newest+oldest from these rows.

> **Scheduled backups (FR-BAK-3)** need a schedule (cron-like) and execution
> history. The schedule is a first-class `backup`-action row of the `schedule`
> table (this Section) — the only cadence mechanism; `backup_interval_hours` is
> not a `server.config` key (Section 7) — and each run that writes an archive
> produces a `backup` row with `source = scheduled` — which
> *is* the archive history (a listing of scheduled rows with their
> `created_at`), alongside the runner's `schedule_run` outcome rows.

`source = scheduled` rows are additionally subject to the server's
`backup_retention` policy (Section 7): after each successful
scheduled backup run — and on every policy write, in the background once the
write has committed (issue #4168) — the rows the policy no longer keeps are
pruned through the same archive-first/row-last delete path as a manual
delete, each deletion audited as `backup:delete` with no actor.
Each deletion stands alone (issue #4061): one that fails is logged at WARNING
and audited as `backup:delete` with outcome `error`, its row stays for the next
run, and the prune goes on with the next row. A lost lifecycle lock still stops
the prune (issue #3927). A prune failure never fails the backup run or the
policy write that fired it.
The tiered form keeps the newest scheduled row of each of the most recent
`daily` UTC days, `weekly` ISO weeks and `monthly` calendar months that hold a
scheduled row (issue #5453). A period that holds none does not count, so after
a pause in backups, as while a server is stopped, the rows from before it still
fill the counts. A row any tier keeps survives, so at most `daily + weekly +
monthly` rows are kept.
Rows are chosen as keepers in three ranks (issues #1864, #4105): first those
whose `size_bytes` is recorded and whose `health` is `healthy`, `unknown` or
`unreadable`, then a `quarantined` row whose `size_bytes` is recorded, then a
row whose `size_bytes` is NULL, whatever its `health`. A row keeps a keep-N
slot only when too few rows of the ranks above it are left to fill the N, and a
tier's period only when the period holds no row of a rank above it. The ranks do
not choose the periods: one that holds only rows of the lower ranks counts too.
Within a rank, the newest claims first; every other scheduled row is pruned.
Keep-N therefore keeps as many rows as it would ignoring health, every period
stays filled, and a set whose rows all share one rank keeps the health-blind
selection.
`unknown` ranks with `healthy` because no check has read the row yet, and
`unreadable` because the verdict has documented false positives: a half-up
backend or a read limit marks an intact archive `unreadable` (STORAGE.md).
Retention stays health-blind for it. A `quarantined` row holds a corrupt world,
but its archive exists and can still be force-restored. A NULL `size_bytes`
ranks behind it because a row is recorded with its size once its archive exists
(issue #4086). A NULL size therefore marks a legacy row, most often one a create
committed ahead of an archive it never wrote. Two legacy populations can be NULL
and still have an archive: a create before issue #4119 that wrote its archive
but was interrupted before its separate size update, and a row from the day
between backups landing (issue #123) and creates recording a size (issue #283).
The prune sizes the NULL-size rows before it ranks them (below), so such a row
ranks as the sized row it is. A row whose archive went missing after its size
was recorded, as when a delete is interrupted between its archive removal and
its row removal, still ranks by its `health`.
Manual / uploaded / event rows are never auto-pruned.

Before it ranks, the prune sizes each scheduled row whose `size_bytes` is NULL,
as a listing does (issue #4107): a storage HEAD per row, with no unit of work
open across it (the lifecycle lock's own connection stays held), and the sizes
recorded in a short transaction of their own. A row whose archive the store
reports missing stays NULL, so it ranks last. That pass does not delete it,
even when the policy selects it (issue #4162): a NotFound that was false, from
a store that flapped, would take the real archive with the row. The next pass
sends its HEAD again. A row whose archive is truly gone therefore stays until
the dangling-row repair removes it (STORAGE.md Section 7.3) or a user deletes
it by hand: the archive delete is idempotent, so the row delete follows. Any
other store failure stops the prune before it selects or deletes anything, with
a WARNING; the next run retries.

### `rowless_backup_archive`

When the row-less archive reclaim first saw an archive of a live server that no
`backup` row names (issue #4171). One row per such archive.

| Column | Type | Notes |
|---|---|---|
| `storage_ref` | text PK | the archive's locator in `Storage`, as `backup.storage_ref` |
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE` |
| `first_seen_at` | timestamptz | when a pass first listed the archive and found no row naming it; a later pass keeps it |

*Rationale.* The reclaim deletes such an archive once its grace has passed since
this time ([`STORAGE.md`](STORAGE.md) Section 4.3). An archive's store time says
when it was written, not when it lost its row: an archive as old as its backup
can lose its row, to a false NotFound of the dangling-row repair or to a
database restored to an earlier point, and must still get the whole grace. In
memory the time would not survive a restart. Each pass over a server, in the
transaction that reads its backup rows, records its archives no row names and
removes its rows for every other archive: one a row names again, so the grace
starts over if it loses the row again, and one that is gone, whoever deleted
it. A server's rows here go with it. Under a deleted server the reclaim ages an
archive by its store time instead: one other than the archive the delete kept
was written after the delete, and never had a row to lose. A dump keeps
the table as it was at the dump: an archive the store gained since has no row
there, and gets the whole grace from the first pass after a restore.

### `file_edit_history` — Storage-layer only (no DB table)

Prior versions of each file, for rollback to any retained version (FR-FILE-3,
Appendix B). On a stopped server each edit retains the content it replaces; on
a running server it retains the content as of the last snapshot, so at most one
edit between two snapshots adds a version.

**Implementation note.** This entity has **no database table**. Prior file
versions are stored entirely in the `Storage` layer as immutable blobs
under `versions/<relative-file-path>/<version-id>` inside each server's
authoritative namespace (STORAGE.md Section 5). Version listing and rollback
are `Storage` Port operations (`list_file_versions`, `read_file_version`,
`rollback_file` — STORAGE.md Section 3.5), not database queries. The per-file
retention count is bounded by `storage.version_retention` (CONFIGURATION.md
Section 5.2). There is no `file_edit_history` table in the migration set.

Who changed the file away from a version, and how, is stored beside the
version too: a `<version-id>.meta` sidecar holds the acting user's id and the
audit operation code of the change (STORAGE.md Section 5, issue #4989). The
user id is a soft reference, as `backups.created_by` is: the history resolves
it to a username at read time, and a deleted user's id stays until its version
is pruned.

### Game sessions

Relay-originated player session records (RELAY.md Section 8, Section 14). One row
per accepted **login** session recorded by the relay; status pings are not
recorded. Populated via `ReportSessions` (RELAY.md Section 6). `username` /
`player_uuid` are the values *claimed* in Login Start — pre-authentication (with
`online-mode` on, a session of meaningful duration implies a verified identity;
the column is labelled "claimed identity" in the UI).

#### `game_session`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | Relay-minted session id (the `ReportSessions` idempotency key) |
| `server_id` | uuid FK → `server.id` nullable | `ON DELETE CASCADE`; indexed with `started_at` for newest-first listing. Nullable so a `SessionEnd` arriving before its `SessionStart` (an out-of-order batch retry) can create a placeholder row |
| `hostname` | text nullable | The slug actually used at join (slugs are renameable; this is the value at join time, not the server's current slug). An empty string, not NULL, on a Bedrock row: the relay sees no hostname there |
| `player_ip` | inet nullable | The player's source address as seen by the relay |
| `username` | text nullable | Claimed in Login Start (RELAY.md Section 8) |
| `player_uuid` | uuid nullable | Claimed; present on protocols that send it |
| `started_at` | timestamptz nullable | |
| `ended_at` | timestamptz nullable | NULL = still open (or relay crashed; healed on `Register`) |
| `source` | text nullable | the relay ingress path the session was accepted on: `java` / `bedrock`, so a Bedrock flow-session is labelled honestly rather than as a Java login-session with an unparseable claimed identity. NULL = unspecified: the relay left `SessionStart.source` unset (a relay build that does not send the field). **No CHECK constraint** — like `refresh_token.revoked_reason` (Section 4), the column is a plain `text` validated in application code |

Index: `(server_id, started_at)` for the newest-first paginated listing.
Rows cascade away when their server is deleted. A retention prune loop
(`relay.session_retention_days`, default 90) deletes rows older than the window,
only while `relay.enabled` is on.

Access is gated by the `session:read` permission (RELAY.md Section 8, Appendix A);
player IPs are PII so the data is role-restricted.

### Resource packs

Global resource pack library (not community-scoped) and per-server assignment. Two
tables.

#### `resource_packs`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `filename` | text | original upload filename |
| `display_name` | text | operator-chosen display name |
| `description` | text nullable | optional description |
| `sha1_hash` | text(40) | SHA-1 digest (used by the Minecraft client for resource pack verification) |
| `sha256_hash` | text(64) | SHA-256 digest |
| `size_bytes` | bigint | archive size |
| `uploaded_by` | uuid | **soft reference** (no FK) — the row survives the actor's deletion |
| `created_at` / `updated_at` | timestamptz | |

#### `server_resource_pack_assignments`

At most one resource pack per server (the primary key is `server_id`). Index
`ix_srv_rp_assignments_resource_pack_id` on `resource_pack_id` covers the
reverse lookup (`list_assignments_for_pack`).

| Column | Type | Notes |
|---|---|---|
| `server_id` | uuid PK, FK → `server.id` | `ON DELETE CASCADE` |
| `resource_pack_id` | uuid FK → `resource_packs.id` | |
| `require_resource_pack` | bool | whether the client must accept the pack; default false |
| `resource_pack_prompt` | text nullable | optional prompt message shown to the player, as typed; an assign, a backup restore and every start or restart of a server with an assigned port write it to `server.properties` as a JSON string, the form the server parses. A prompt assigned before the fix of issue #5747 and typed as plain text needs no step. One typed as JSON, such as `{"text":"Hello"}`, shows players the JSON itself, so it must be typed again as plain text ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 9) |
| `assigned_by` | uuid | **soft reference** (no FK) |
| `created_at` / `updated_at` | timestamptz | |

### Schedules

The general scheduler: per-server recurring actions and their execution
history. A schedule fires on a **cron expression XOR a fixed
interval**, evaluated in a per-schedule IANA timezone (cron) or as absolute
elapsed time with a deterministic per-schedule jitter (interval). The runner
polls `next_run_at` over enabled schedules. Scheduled backups (FR-BAK-3) are
`action = backup` schedules; this table is the only backup-cadence mechanism
(`backup_interval_hours` is not a config key, Section 7). A backup schedule
with `only_when_running` (the default) records a `skipped` run instead of an
archive when its server is stopped at fire time. Of a server at rest, a backup
schedule records a `skipped` run with the detail `unchanged` when the store is
still at the `generation` of the server's newest scheduled backup (issue
#4083). A failed scheduled
backup does not retry every tick — it gets the runner's bounded retry (one,
~30 minutes) plus a notification, then waits for the next occurrence.

#### `schedule`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `server_id` | uuid FK → `server.id` | `ON DELETE CASCADE`; lookups ride the `UNIQUE(server_id, name)` index (leading column) |
| `name` | text | operator-chosen; `UNIQUE(server_id, name)`. The API stores it trimmed and writes at most 100 characters (code points, as for a server name, #4521); the column has no limit, so a row written before that rule can hold a longer name, which reads return as stored |
| `action` | text | `command` / `start` / `stop` / `restart` / `backup` (CHECK enum) |
| `payload` | jsonb | per-action payload: `{"command": <line>}` for `command`; optional `{"warnings": [{offset_minutes, message}, …]}` for `stop`/`restart` (≤ 5 steps, offsets positive, distinct, ≤ 120 min); `{"only_when_running": <bool>}` for `backup` (required — `true` skips an occurrence that finds the server stopped; CHECK `ck_schedule_backup_only_when_running` holds the key to `backup` rows as a boolean); `{}` otherwise |
| `cron` | text nullable | 5-field cron expression. The API writes at most 1,024 characters (#5095); the column has no limit, so a row written before that rule can hold a longer one, which reads return as stored |
| `interval_seconds` | int nullable | fixed interval, minimum 60 s (domain-validated, matching cron's minute granularity) and at most 2,147,483,647 s, the column's largest value (the HTTP schema's `maximum`, #4521); CHECK exactly one of `cron` / `interval_seconds` is non-NULL (`ck_schedule_cadence_xor`) |
| `timezone` | text | IANA zone the cron cadence is evaluated in; NOT NULL, defaults `UTC` |
| `enabled` | bool | NOT NULL |
| `next_run_at` | timestamptz nullable | the due instant the runner polls on; NULL exactly while disabled. Partial index `ix_schedule_next_run_at` on `(next_run_at) WHERE enabled` |
| `last_run_at` | timestamptz nullable | |
| `created_by` | uuid nullable | **soft reference** (no FK) so the row survives the actor's deletion (Section 9) |
| `created_at` / `updated_at` | timestamptz | |

#### `schedule_run`

One row per run (an occurrence, a backup's retry, or a skip the runner decides
itself), written after it completes. The runner mints the `id` once per run and
inserts the row `ON CONFLICT (id) DO NOTHING`, so a record that is retried
writes no second row. History is capped at 50 rows per schedule by the runner's
prune, not by the schema.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `schedule_id` | uuid FK → `schedule.id` | `ON DELETE CASCADE`; indexed with `started_at` for the newest-first history listing |
| `started_at` / `finished_at` | timestamptz | |
| `outcome` | text | `success` / `failure` / `skipped` / `unknown` (CHECK enum); `skipped` records a fired occurrence whose precondition was unmet (e.g. stop while not running); `unknown` records an action whose result the Worker did not confirm, which may have run or may still take effect: a command, stop or restart the Worker did not answer in time or whose Worker disconnected while it awaited the answer, a start whose intent still stands after the error (an unreachable Worker, a lost answer or a `BUSY` refusal at the start command, or a hydrate refused `BUSY`, `UNAVAILABLE` or `EXPIRED`), or a stop the Worker refused `BUSY`, whose intent stands too, both of which the reconciler converges. A backup whose snapshot was not answered is a `failure`: the archive is written only after the snapshot returns, so no backup exists, and the runner's one retry follows |
| `detail` | text nullable | sanitized outcome note (a failure category, a skip reason) — never a raw worker/OS message |

---

## 9. Audit log

### `audit_log`

The activity trail (FR-AUD-1): actor, Community, operation, target, outcome,
timestamp. Written **fire-after-commit, must-not-raise** (FR-AUD-2) by the
`AuditWriter` Port ([`ARCHITECTURE.md`](ARCHITECTURE.md) Section 5.1) — a
change's row is appended only after the business transaction commits, and a
failed audit write never rolls back or raises into the operation. Append-only,
and nothing prunes it, so a request that a client can repeat at will without a
credential must not add a row: a login does only when its password was judged,
not when a lockout or the per-IP throttle refused it, and a logout only when it
ended a session
([`SECURITY.md`](SECURITY.md) Section 3).

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `actor_id` | uuid nullable | the acting user; **soft reference** (no FK) so the row survives the actor's deletion |
| `community_id` | uuid nullable | the scope, for member-scoped queries (FR-AUD-3); soft reference |
| `operation` | text | the `<resource>:<action>` code of the operation (`audit/domain/operations.py`), not always an Appendix A permission code |
| `target_type` | text nullable | e.g. `server` |
| `target_id` | uuid nullable | the affected resource id; soft reference |
| `outcome` | text | `success` / `denied` / `error` (CHECK enum) |
| `created_at` | timestamptz | the event time |

**A committed change is audited as `success` even when the response is an
error because a follow-up step failed.** Some routes commit their change and
then write the working set. If that later write fails, the route answers an
error, but the change stands. The route still records the event its success
path records, with outcome `success`. The row has no detail column, so the
event cannot say that the follow-up failed. The error response tells the
caller. Routes that follow this rule:

- plugin enable, disable, and side change answering 409 `plugin_jar_missing`
  (#3437);
- a port change answering 409 `server_properties_missing` because the file
  vanished after the pre-commit check (#3448);
- server create, import, and update answering 503 `seed_failed` (#3483), but not
  an update that could not first finish an interrupted restore, and an
  import or a modpack creation answering 503 `bedrock_port_range_exhausted`
  (#5843);
- a resource-pack assign answering 503 `seed_failed` (#4496);
- a dependency resolution's apply that installed a dependency before it
  stopped, whatever error it answers (#5776); one that installed nothing
  records its refusal as below;
- a file write to a running server answering 503 `storage_unavailable`
  because recording who made it failed after the Worker applied it (#4989).

Every route that refuses a `deletion_incomplete` server (Section 7) records
`denied` whenever it refuses the server as not at rest, still assigned to a
Worker, or `deletion_incomplete`, though nothing changed (#5031); a `HEAD`
probe of the export records nothing. Server delete retries a
`deletion_incomplete` server instead of refusing it, and records `denied` the
same way when it refuses the server as not at rest or still assigned to a
Worker: as `server:delete`, or `server:admin_delete` on the admin route (#5043).
A route that audits a busy lifecycle lock records an event there too: `denied`
for a busy lock and `error` for a lost one (Section 7, #3927).
A mutating file route that answers 503 `storage_unavailable` (a file write,
upload, make-dir, rename, delete or rollback; #3317, #4488) records no event,
though the store may have applied the change in part or in whole before it
stopped answering. The repeat of a
delete that landed answers 404 and records nothing either, so that delete
leaves no `file:delete` row of any outcome.
A file write to a running server that answers 503 `worker_unavailable` or 409
`command_failed` records `error` as `file:write`, with the user who sent it
(#5938). The Worker writes the file before it answers, so the edit may stand when
its answer is lost. The file history names no user for such an edit.
Backup restore is the exception: any failure after its publish records `error`.
That covers 503 `seed_failed`, 503 `plugin_reconcile_incomplete`, 503
`publish_incomplete` from a store that failed after its flip, 503
`publish_unknown` from one that could not confirm its flip (#3564), whatever
failed after it (#6437), 503 `restore_incomplete` from a lifecycle lock lost
after a confirmed flip (#3927) or from a step after one that failed on a store
or database outage (#6377), 503
`bedrock_port_range_exhausted` and 409 `bedrock_port_taken` from a restored
Geyser that found no Bedrock port (#4823), and an unmapped 500. When the published backup was a forced corrupt one, that `error`
is recorded as `backup:force_restore`, not `backup:restore` (#3269).
Server delete is the other exception: its working-set prune and archive deletes
come before the row delete's commit. It records `error` as `server:delete`, or
`server:admin_delete` on the admin route, in two cases and no other. A failure
after the prune passed its lifecycle-lock check and before that commit leaves
the delete incomplete: the row stays, marked `deletion_incomplete` (Section 7),
but the server's Storage changed. It answers as the same failure does before
the prune (#3961). A store failure before the prune passed that check answers
503 `storage_unavailable`: the prune removed nothing, so the row and the
working set are as they were. A final pack that cannot read a file of the world
fails this way on every try, until a backup is restored (#6194). The row has no
detail column, so the steps an incomplete delete completed, and the file a
failed pack stopped at, are logged at `WARNING`.

**A process killed between a commit and its audit records no event.** The
event is written after the commit, so an API process killed in between leaves a
change that stands with no row of any outcome. Server create and import make
that window wide: they commit the server row before they write its working
set, and the route audits only once that write has returned, so a process
killed in between leaves a server with no `server:create` or `server:import`
event (issue #4070). One killed before the creation finished also leaves the
server's `creation_incomplete` set (Section 7). The window is accepted.

**A live instance a start keeps is recorded as `server:adopt_instance`.** The
Worker the server is placed on already runs it, and the server keeps that
instance instead of launching one ([`CONTROL_PLANE.md`](CONTROL_PLANE.md)
Section 5). The row, outcome `success`, is written with the write of
`observed=running` that clears the server's `awaiting_hydrate`: the start's
own, or the Worker's `running` report when that lands first (issues #4004 and
#4728). Its actor is the user only when a user's start writes it. A scheduled
start, the reconciler's placement and its re-sent start, and a report write it
with no actor. A user's start whose own hydrate finds the server live answers
`409 invalid_transition`, so the route also records `server:start` `denied`.
The row is written after the commit of that write, so the window above applies
to it too.

**No foreign keys on purpose.** `actor_id`, `community_id`, and `target_id` are
deliberately *not* FKs: an audit trail must outlive the entities it describes
(deleting a user or Community must not erase the record of what they did, and must
not be blocked by audit rows). The IDs are stored as plain values for forensic
reference. The model abandons referential integrity by design here and in the
other columns this document marks **no FK** or soft: the Worker ids (there is no
`worker` table) and the user who installed, uploaded, assigned or created a
row.

Indexes: `(community_id, created_at)` for member-scoped, Community-bounded queries
(FR-AUD-3); `(actor_id, created_at)` for "what did this user do"; `(created_at)`
for the platform-admin global view.

---

## 10. Cascade behavior on member removal

FR-MEM-3 is the sharpest consistency requirement: **removing a member revokes
that Community's roles and resource grants for the user** — and *only* that
Community's, leaving the user's other memberships untouched.

Removing a member deletes the user's `membership` row for that Community. The
following must then be gone for that `(user, community)` pair, and nothing else:

| What | How it is removed |
|---|---|
| Role assignments in this Community | `membership_role` rows `ON DELETE CASCADE` from the deleted `membership` |
| Resource grants in this Community | `resource_grant` rows `ON DELETE CASCADE` from the deleted `membership` (composite FK on `membership_id`, Section 6) |
| The membership itself | the `membership` row is the delete target |

What must **not** be touched:

- The `user` (global; may belong to other Communities — FR-AUTH-5).
- The user's memberships, roles, or grants in **other** Communities.
- `role` rows themselves (a role is the Community's, shared by members; deleting a
  member removes their *assignment*, not the role definition).
- `audit_log` rows referencing the user (soft references; Section 9).

Distinct from member removal, **deleting a whole Community** removes every row
reachable from `community.id` through `ON DELETE CASCADE` foreign keys.
Rather than enumerate the full transitive set here (where it drifts each time a
table is added), each table definition in Sections 5–8 documents its own FK and
cascade behavior — the cascade column in any table that carries
`ON DELETE CASCADE` from `community` (directly or transitively through
`membership`, `role`, or `player_group`) is the authoritative source. `audit_log`
is the deliberate exception: its references are soft (no FK), so its rows survive
the deletion (Section 9).

**Servers are not part of that cascade.** `server.community_id` is
`ON DELETE RESTRICT`: a Community that still holds a server, in any state, is not
deleted (`DELETE /communities/{cid}` answers 409 `community_has_servers`), and
nothing it would have cascaded to is removed either. A row delete cannot do what
deleting a server requires — the at-rest check, the lifecycle lock, and the
storage retention of STORAGE.md Section 2.1 — so each server is deleted through
its own deletion first.

**The deletion is refused before its `DELETE` runs** (issue #4033). It locks
the `community` row `FOR UPDATE`, the lock the `DELETE` takes, then reads whether
a server references the Community. The foreign key alone refuses only after the
`DELETE` has cascaded to every other table. Such a cascade deadlocked with a
server deletion, which locks its server and then cascades to the server's
grants: the Community's cascade had taken those grants, then waited for the
server. A refused deletion now holds the `community` row alone, and the foreign
key stays as the backstop. The check takes no lock, so it still counts a server
whose deletion has not committed: a Community deletion racing the deletion of
its last server is refused, where it used to wait for it.

The lock also orders the check against a concurrent server creation. The
creation's INSERT holds the `community` row `FOR KEY SHARE` for its foreign key
until it commits, and that conflicts with the lock. So a Community deletion
either waits for the creation and then finds its server, or locks first, and the
creation waits for it and fails as "community not found". A second deletion of
the same Community waits at the lock, then finds the row gone and answers 404.

**A Community deletion and a concurrent write in that Community wait for each
other at the `community` row** (issue #4021). The deletion's `DELETE` locks
that row before any row it cascades to. A write that locks one of those rows
and can then wait for another holds the `community` row `FOR KEY SHARE` first:
role creation, role update (a rename too), a member's role change, grant
creation and member removal. A rename counts because its `UPDATE`
locks the role row and its new name's unique entry can then wait for a
deletion that deleted a role of that name. That is step 1 of the lock order in
`community/application/permission_ceiling.py`. Whichever of the two locks the
row first, the other waits for it, so these writes cannot deadlock with the
deletion, whatever order the cascades run in. The schema does not fix that
order: a row's cascades run in the order of their trigger names, which embed
OIDs. A role deletion takes no hold: a deletion deletes every role before any
role assignment, so the two cannot wait for each other. A deletion or rename
waiting for the row does not stop later writes from taking it, so a steady
overlap of writes can delay it, as their foreign-key checks already could.

- **The deletion first.** The write waits for the deletion and then answers
  404 `not_found`, the answer the route's gate gives a non-member (issue
  #2967). A member addition, a role creation and a grant creation answer this
  way, as do the other writes listed above. A member addition locks no row of
  the Community before its `INSERT`. It meets the deletion at the `INSERT`'s
  foreign key onto `community` instead, with the same answer.
- **The write first.** The deletion waits for the write to commit, then
  cascades the new row away. A grant names a server of the Community, so the
  deletion that waited for a grant creation is then refused 409
  `community_has_servers`.

**An account deletion and a Community deletion meet only at the account's
membership** (issue #4033). Each would cascade to the account's membership, its
role assignments and its grants in that Community, in its own trigger-name
order. But a grant names a server of its Community (Section 6), so a Community
deletion that cascades at all reaches no grant. For the membership and its
assignments, both take the membership first: an assignment is a grandchild of
each, and a cascade's own cascades run after all of its first-level ones.
Whichever deletes the membership first, the other waits there holding nothing
the first needs.
Before the server check moved ahead of the cascade, the two deadlocked over the
membership and the grant whenever the account's grants cascaded before its
memberships, an order a recreated foreign key produces.

**A role deletion or a grant revocation that loses a race answers 404.** Its
pre-read still sees the row. Its `DELETE` then waits for the transaction that
is removing the row, and once that commits it matches nothing: a deletion of the
role's Community, or a revocation of the grant or a cascade to it from its
membership, server or account. The use case checks the `DELETE`'s row count
and answers its not-found (404), not 204 (issue #4033).

Also distinct, **deleting a single server** (without deleting its Community)
removes the `resource_grant` rows that point at it, `ON DELETE CASCADE` through
the composite FK on `(resource_id, community_id)` (Section 6).

Both grant-cleanup paths are cascades rather than use-case sweeps on purpose. A
sweep only deletes the grants its transaction can see, so a grant creation that
passed its checks before the removal or deletion and committed after it would
survive — for a removed member, a grant that re-adding the user would silently
reactivate. Grant creation holds the membership and the server `FOR KEY SHARE`
from its checks until it commits (issue #3241, Section 6), so a removal or
deletion either commits first and fails the check, or waits for the creation
and then cascades to the new grant. The foreign keys are the backstop
(issue #3216).

---

## 11. Related documents

| Doc | Covers |
|---|---|
| [`../REQUIREMENTS.md`](../REQUIREMENTS.md) | What v2 must do; entity sketch (Appendix B), permission catalog (Appendix A), design decisions (Section 9) |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Hexagonal layering, the persistence Port (`<Entity>Repository` + `UnitOfWork`), the desired/observed authority split |
| [`STORAGE.md`](STORAGE.md) | The `Storage` Port: world/JAR/backup-archive bytes that this model references but does not store |
| [`CONFIGURATION.md`](CONFIGURATION.md) | Runtime configuration & adapter selection (incl. which persistence adapter is bound) |
