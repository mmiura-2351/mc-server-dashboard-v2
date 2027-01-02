# Storage

> Status: **Design** · Audience: contributors to `api/`
>
> This document defines the API-side authoritative store: the `Storage` Port
> contract, the layout of authoritative data, the atomic snapshot-publish
> mechanism, file version retention, path-traversal protection, and the three
> adapter families (fs / remote-fs / object). It refines, but does not
> contradict, [`../REQUIREMENTS.md`](../REQUIREMENTS.md) (especially Sections
> 6.8–6.12, FR-DATA-1…7, FR-FILE-3, FR-FILE-4) and is consistent with the
> Ports catalog and layering in [`ARCHITECTURE.md`](ARCHITECTURE.md). Where this
> document and the requirements disagree, the requirements win and this document
> is wrong.

## Table of Contents

1. [Scope & posture](#1-scope--posture)
2. [Authoritative data layout](#2-authoritative-data-layout)
3. [The `Storage` Port contract](#3-the-storage-port-contract)
4. [Atomic publish](#4-atomic-publish)
5. [File version retention](#5-file-version-retention)
6. [Path-traversal protection](#6-path-traversal-protection)
7. [Adapter families](#7-adapter-families)
8. [Data plane (HTTP transfer)](#8-data-plane-http-transfer)
9. [Design decisions](#9-design-decisions)
10. [Related documents](#10-related-documents)

---

## 1. Scope & posture

The `Storage` Port is the API-side authoritative store for **world data, server
JARs, and backups** (REQUIREMENTS.md FR-DATA-1). It is the **only** component
that touches the pluggable backend, apart from the capacity probe, which only
measures how full the backend's filesystem is (Section 7.5); the Worker is
storage-backend-agnostic and
reaches authoritative data exclusively through the API-mediated data plane
(FR-DATA-3). The backend is config-selected — filesystem, remote filesystem, or
object storage — and switching it is a configuration change, not a code change
(FR-DATA-2).

The Port contract (Sections 3–7) specifies **what the Port guarantees**, not
how the bytes move between API and Worker. The data-plane HTTP transfer
endpoints (hydrate / snapshot wire format, chunking) are the
transport those guarantees plug into; they are outside the Port and are
specified separately in Section 8. Where the data plane meets `Storage`, the
boundary is named but not specified (Sections 3.1, 4).

Target scale is small (NFR-SCALE-1): a few dozen Communities, tens of concurrent
servers, a single API instance. The contract is therefore deliberately thin —
enough operations to satisfy Sections 6.8–6.12, no speculative generality — while
keeping the *shape* backend-neutral so a larger backend can replace the default one
without touching business logic (REQUIREMENTS.md Section 1.1).

### 1.1 What lives behind the Port vs. above it

- **Blob layout** (the byte-level on-backend layout of working sets, JARs,
  backup archives, and file versions) is owned by this document.
- **Metadata** (the `Server`, `Backup` rows that index those blobs, schedules,
  audit) lives in the database and is owned by `DATABASE.md`. File
  versions are the exception: they carry no metadata rows and live wholly
  behind the Port (Section 5). `Storage` returns opaque keys/handles; the metadata
  layer records them. The Port never queries the database and the database never
  reaches into the backend.
- **Config key names** for selecting and tuning a backend are owned by
  `CONFIGURATION.md`. This document defines **what** is selectable and
  tunable (the backend family, the snapshot/version-retention knobs);
  `CONFIGURATION.md` names the keys.

---

## 2. Authoritative data layout

Authoritative data is namespaced **per Community, then per server**, mirroring
the isolation unit in REQUIREMENTS.md Section 6.2. JARs are **shared across all
Communities** because they are immutable, content-addressed artifacts reused
across servers (FR-VER-3) and contain no Community data.

```
<root>/
├── mcsd-owner.json                           # the store owner marker: which database this store belongs to (Section 4.3)
├── communities/
│   └── <community-id>/
│       └── servers/
│           └── <server-id>/
│               ├── current -> snapshots/<snapshot-id>/  # symlink to the live snapshot; the publish pointer (Section 4)
│               ├── generation                # combined marker (Section 3.1): line 1 the monotonic working-set generation counter (bumped on each authoritative publish: commit_snapshot, restore_backup, and authoritative file edits; also by the post-delete prune, which never removes it), line 2 (optional) the publishing Worker id, line 3 (optional) the base generation that Worker declared, line 4 (optional) the snapshot a commit wrote the marker for
│               ├── snapshots/                # published working-set snapshots; current points at the live one
│               │   └── <snapshot-id>/        # the full working directory for one published state
│               │       ├── world/
│               │       ├── server.properties
│               │       └── ...
│               ├── incoming/                 # staging area for in-flight snapshot/restore transfers and single-file writes (Section 4)
│               │   ├── <transfer-id>/        # an in-flight snapshot being streamed in
│               │   ├── restore-<backup-id>/  # a backup being extracted before publish (Section 4.1)
│               │   └── write-<id>            # the staged bytes of one single-file write (Section 4.4)
│               ├── versions/                 # retained per-file versions for rollback (Section 5)
│               │   └── <relative-file-path>/ # fs: a component named <version-id> or <version-id>.meta is led by DEL (Section 5)
│               │       ├── <version-id>      # an immutable prior content of that file
│               │       ├── <version-id>.meta # optional: who changed the file away from that version, and how (Section 5)
│               │       └── ...
│               ├── backups/
│               │   ├── <backup-id>.<archive-ext>  # a retained, self-contained snapshot archive
│               │   └── ...
│               ├── final.tar.gz                # post-delete retained working set (Section 2.1); no DB row
│               └── kept-backup.json            # post-delete record of the backup archive DeleteServer kept (Section 2.1)
├── jars/                                     # shared, content-addressed server JARs (FR-VER-3)
│   └── <sha256>.jar
├── plugin-cache/                             # object backend only: content-addressed plugin/mod JAR cache
│   └── <sha256>
└── resource-packs/                           # object backend only: uploaded resource packs
    └── <pack-id>/
        └── <filename>
```

Notes:

- `current` is a **symlink** to the live entry under `snapshots/`; it names the
  authoritative copy and is the atomic-publish pointer (Section 4.2).
  Dereferencing `current/` reaches the authoritative working set. While a server
  is running that copy is temporarily stale (FR-DATA-4); `Storage` does not know
  server state — the application layer decides when to read `current/` vs.
  read-through to the Worker per the REQUIREMENTS.md Section 6.9 state-branching
  policy.
- `snapshots/<snapshot-id>/` holds published working-set states. Only the one
  targeted by the `current` symlink is authoritative; prior snapshots are
  reclaimed after a publish (Section 4.3). Single-file edits (Section 4.4) mutate
  the live snapshot in place by a rename from a file staged under `incoming/`,
  atomic at file granularity; whole-working-set publishes mint a new snapshot
  and flip the pointer.
- `<community-id>` and `<server-id>` are opaque identifiers minted by the API
  (not user-supplied names), so the namespace cannot collide and is not subject
  to path-traversal from naming (Section 6).
- `incoming/<transfer-id>/` exists only during a snapshot transfer; it is the
  partial copy that must never become authoritative until the transfer is proven
  complete (Section 4). `incoming/write-<id>` exists only during a single-file
  write: it holds the new bytes until the rename puts them in the working set
  (Section 4.4).
- `backups/` holds whole-working-set archives. A backup is a retained snapshot
  that does **not** depend on a specific Worker (FR-BAK-2); restoring one
  republishes it into `current/`. The archive codec (`<archive-ext>`) is
  **adapter-internal** — callers hold only the opaque `BackupKey` and never the
  on-disk name; the `fs` adapter uses gzip (`.tar.gz`); zstd is reserved, not
  implemented.
- `generation` is a plain-text marker holding **four** values: line 1 is the
  current authoritative working-set generation counter (a monotonically
  increasing integer, starting at 1 after the first publish or prune); line 2 (optional)
  is the **publisher id** the latest marker write recorded — after a commit,
  the id of the Worker whose commit wrote the marker, which produced `current`
  unless that commit's flip failed after its bump (below); after a restore, the
  API sentinel `api-restore`; after an at-rest edit, the API sentinel
  `api-edit`; a prune keeps the id or drops it — used by the publish-time
  generation guard (Section 8) to tell a same-Worker re-publish (lost-response
  self-heal) from a different-Worker stale publish (A→B→A); line 3 (optional)
  is the **base generation** the committing Worker declared, the generation its
  scratch was at when it packed (issue #4005). Only a
  `commit_snapshot` whose publisher declared a base writes line 3; every other
  write (a restore, an at-rest edit, a prune) drops it. The servers context's
  skip-hydrate decision reads it: a Worker that holds that base, as the API
  recorded in its current registration, and that the marker names lost only the
  answer to its publish, or had its commit's flip fail after the bump (below),
  so its scratch is the tree it packed, or newer
  ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1).
  A marker without line 3 reads as no base, and a reader that predates it
  ignores it. Line 4 (optional) is the **snapshot** a `commit_snapshot` that
  names its publisher wrote the marker for, the one it is about to flip
  `current` to (the snapshot directory's name on fs, its prefix on object
  backends); such a commit with no declared base leaves line 3 empty, and every
  other write drops line 4. `settled_stamp` compares it with the snapshot
  `current` names, under the same lock, and reports whether the commit that wrote
  the marker flipped: a commit whose flip failed leaves the marker naming its
  Worker over the world from before. The servers context's group-file drop trusts
  a Worker's publish only when it flipped ([`DATABASE.md`](DATABASE.md)
  Section 7). A marker without line 4 reads as not flipped. All are written as
  **one atomic marker** (a single temp-sibling + atomic rename on `fs`, a single
  object `PUT` on object backends): a crash between two separate writes could
  attribute the *prior* publisher to the *new* generation and invert the guard,
  so the values must be all-or-nothing.
  In a **pointer-flip publish** the marker is a separate sequential write,
  immediately **before** the flip, under the per-server lock once the publish's
  refusals have passed: a `restore_backup` (#3564) and a `commit_snapshot`
  (#4495; on fs once its staging has moved into `snapshots/`, as the last step
  before the replace of `current`) both write it there. Written after the flip,
  a failure between the two left the new world live at the OLD generation: a
  Worker holding that generation skipped the hydrate it needed, booted an older
  world and published it over the new one, and a scheduled backup of a server
  at rest skipped the new world as unchanged
  ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.14). For a restore no Worker
  holds the restored world, so even the Worker that last ran the server skipped
  the hydrate and booted the PRE-restore world. A failure between the bump and the flip instead
  over-states by one: the prior world stays live under the new generation, so
  every holder of the old generation hydrates it again. That is the accepted
  cost: a stopped Worker's scratch progress that was never published is
  displaced by that hydrate on its next start and lost, where without the failed
  publish it would have booted and been published. After a failed restore that
  is the progress of a failed final snapshot, in a world the operator was
  replacing with the backup anyway. After a failed commit it is the commit's own
  world, and only for a Worker with no held generation recorded in its current
  registration: one that registered again since, one that started on the
  generation it advertised at registration and has neither hydrated nor
  committed a snapshot since, or any Worker after a first publish. A Worker
  whose held generation is recorded holds the base the marker names, so its
  start runs that tree (the marker's line 3, above). A first
  publish whose flip fails leaves generation 1 with no `current`. The snapshot
  upload guard takes its base with
  `settled_generation`, under the per-server lock, so it never observes a restore
  (or any other mutation) half done (#3564). An **in-place authoritative
  file edit** (`write_file` / `delete_file` / `delete_dir` / `rename_file` /
  `rename_dir` / `make_dir` / `rollback_file`, and the first file of a
  never-published server, whose publish flips a fresh pointer) writes it
  **before** its mutation too (#3279), once its refusals have passed. A failure
  after the mutation (its answer lost, the pointer rewrite, the parent-dir fsync)
  or partway through a multi-member one (`delete_dir` on fs uses `rmtree` —
  per-member unlinks; on object backends `delete_dir` / `rename_dir` /
  `rename_file` are per-object loops, Section 4.4 accepted gap) leaves whatever
  landed live at the advanced generation, so every holder of the old one hydrates
  it. Written after the mutation, as it was before #3279, the marker left such a
  change live at the OLD generation: a same-Worker scratch with `held == store`
  skipped the post-edit hydrate and booted the PRE-edit world, and a repeat of
  the edit that found nothing left to write never bumped it. A failure between
  the bump and the mutation over-states by one, the cost a restore's failed flip
  has. To keep these windows crash-recoverable rather
  than racy against a concurrent publish, the edit's bump+mutate — and a
  `commit_snapshot`'s stale re-check + bump + flip — run under a per-server
  lock so a concurrent publish/edit cannot interleave between the two steps. An edit
  resolves its read-set (the live pointer / `current` symlink) **inside** that
  lock: resolving it outside would let it write back a snapshot the commit has
  already flipped away and reclaimed, losing the world. The lock covers only the
  re-check + bump + pointer flip (and the gates that must be atomic with the flip);
  a publish's bulk staging→snapshot copy runs **before** the lock and the prior
  snapshot's reclaim runs **after** it, so a multi-minute copy never blocks edits.
  The post-lock reclaim is safe because once an edit re-reads the pointer under
  the lock it cannot observe the pre-flip snapshot. The lock is **in-process
  only** (the API runs as a single uvicorn process); a multi-process deployment
  would need a shared lock. After any successful publish/edit return the pointer,
  generation, and publisher are in agreement. A publish that declared no
  Worker id omits line 2 (no publisher claim, so the guard cannot prove a later
  publisher foreign and refuses no stale base on that ground). A
  server that was never published or pruned has no `generation` marker; reading it in that
  state returns generation 0 / no publisher. A first publish that failed after its
  bump (a restore's or a first file's) leaves a marker with no pointer, the
  shape a prune leaves too. On object backends it is a single key
  `generation` under the server prefix. The post-delete prune (Section 2.1)
  **advances** it rather than removing it, so nothing ever lowers the generation:
  `DeleteServer` commits its row delete only after the prune, and a row that
  survives a failed commit must never read a generation below one a Worker may
  still hold, or that Worker's next start would skip the hydrate and boot stale
  scratch over a newer publish (issue #3434).
- On object backends the tree above is a **key prefix scheme**, not real
  directories (Section 7.3); the same logical layout applies.
- `plugin-cache/` and `resource-packs/` exist on the object backend only, where
  their stores share the bucket; on fs / remote-fs neither store is built, and
  a route that needs one answers 503. They sit outside the `Storage` Port: the
  pack and plugin rows are the source of truth for what is in them, and each is
  reclaimed by its own GC (the resource-pack GC is in Section 4.3). The four
  top-level prefixes are named once, in the object adapter's `KeyNamespace`.

### 2.1 Post-delete retention

Deleting a server cascades its DB rows (the server row, its backup rows) but does
**not** wipe its Storage. To bound the disk cost while keeping the latest stored
state, `DeleteServer` retains **exactly two** artifacts under the server directory,
**neither of which has a DB row** (they are operator-level artifacts):

1. **The latest backup archive, if one exists** — `backups/<newest-id>.tar.gz`. The
   newest backup by `created_at` whose archive the store lists is kept; every
   other archive is deleted, archive-first per the `delete_backup` ordering
   convention (Section 3.3). A newer backup whose archive is already gone (a
   dangling row) is passed over, so the archive kept is the latest that exists
   (issue #4815). (The
   per-file `versions/` tree is not pruned here — it is removed by the working-set
   prune in point 2, before any archive delete.) Selection is otherwise the literal
   latest-by-`created_at` **regardless of `health`** ("latest existing", not
   "latest healthy"): a QUARANTINED newest archive is still the one kept. The mandatory `final.tar.gz`
   below is the safety net and the recommended recovery source if the retained
   backup is suspect. It holds the stored world as the delete found it, so it is
   not always newer: after a restore of an older backup, it holds that older
   world and what was published since.
2. **The current working set, packed as `final.tar.gz`** — mandatory. The live
   `current/` snapshot is packed into a single self-contained `tar.gz` at the server
   root, then the unpacked working-set tree (`snapshots/`, `incoming/`, `versions/`,
   and the `current` pointer) is removed and the generation marker is advanced
   (Section 2, generation marker). Packing is
   **fail-closed**: if it fails, the working set is left intact and the delete fails,
   so a deletion never silently loses the latest stored state. A server that never published
   a snapshot has no `final.tar.gz`, but its generation marker is still advanced, so
   a first upload racing the delete is refused at commit like any other (issue
   #3439). The pack deliberately **bypasses the `.mca`
   integrity gate** (the gate applied to `create_backup_from_current`): a corrupt
   server must still be deletable, so torn regions are packed as-is.

**A delete after a failed final save loses the newest changes** (issue #6248).
A stop released after its final snapshot failed or could not be confirmed
records `final_snapshot_failure` ([`DATABASE.md`](DATABASE.md) Section 7), and
the server's newest world may then exist only in the scratch of the Worker that
held it. The delete does not read that field: it packs the stored world into
`final.tar.gz`, and after the delete commits, that Worker removes its scratch
(`ReclaimDeletedServer`, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, or at
its next registration, Section 4.1). So the changes made since the last
published snapshot are lost. While the field is set, the server's notice and
its delete dialog say so ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Sections
6.4 and 6.9).

Everything else for the server is removed; after the prune the server directory
holds only `backups/<newest-id>.tar.gz` (if any), `final.tar.gz` (if published),
the `generation` marker and the `kept-backup.json` record (below) — no
`snapshots/`, `incoming/`, `versions/`, or `current` pointer remain. On fs, what
the prune fails to remove of `snapshots/` and `incoming/` is left to the sweep
(Section 4.3), but nothing sweeps `versions/`: a fault removing it, such as an
`EIO`, fails the delete. The row stays, marked `deletion_incomplete`, and the
retry removes the rest (Crash-retry safety, below). Nothing
removes the server directory after a successful delete, so the few-byte marker
and record are retained with the archives until an operator reclaims the
directory. The retained archives are unreferenced orphans by design (not the bug the
`delete_backup` ordering guards against).

**The kept-archive record** (issue #4165). Once the rows cascade, nothing in the
database says which archive under the server was kept on purpose. So, after it
deletes the older archives and before it deletes the row, `DeleteServer` writes
`kept-backup.json` at the server root: `{"kept_backup": "<newest-id>"}`, or
`{"kept_backup": null}` when the server had no backup archive. An archive can still land
in `backups/` after the delete, from a backup that lost its lifecycle lock, and
none of its rows can name it. The row-less archive reclaim (Section 4.3) deletes
each archive under a deleted server that the record does not name, once that
archive is older than the grace. It never touches `final.tar.gz` or the record.
A server deleted before the record existed has none, and the reclaim leaves its
directory alone.

**Crash-retry safety.** A `DeleteServer` retry is the advertised recovery path, so
the working-set prune is ordered to be idempotent: the pointer (object adapter) /
`current` symlink (fs adapter) — the one marker that says the working set is still
live and re-packable — is invalidated the instant `final.tar.gz` is durable, before
any other GC. A retry that finds the pointer already gone treats the prune as done
and finishes the GC without re-packing, so it can never overwrite a good
`final.tar.gz` with an empty/partial pack built from a half-deleted source. Nor
can a write between the attempts give the retry a new `current/` to pack over it
(issue #4813): once `final.tar.gz` is durable and before the prune removes
anything, `DeleteServer` commits the row's `deletion_incomplete` in a transaction
of its own ([`DATABASE.md`](DATABASE.md) Section 7). A row that survives the
failed attempt keeps it, and while it is set every write to the working set, a
start, a manual backup and an export answer `409 deletion_incomplete`. Deleting
the server again is the one action left. Each
attempt writes the kept-archive record again, replacing the last one, so a retry
whose latest existing archive changed since the failed attempt records its own
choice: the record the reclaim reads is the one the attempt whose row delete
committed wrote.

**Operator recovery / disk reclaim.** Both retained artifacts are plain `tar.gz`
archives in the server's prior directory. To recover the data, an operator creates
a fresh server and **uploads** the chosen archive as a backup (the upload-backup
flow, Section 3.3), then **restores** it — `restore_backup` republishes the `tar.gz`
into the new server's `current/`. This works only for an archive within the
upload gate's caps (Section 3.3): 8 GiB decompressed and 1,000,000 members.
Both are constants in the code, not settings, and a forced restore is held to
the 8 GiB as well. The delete packs `final.tar.gz` with no cap, so a working set
past them (a snapshot can be up to 50 GiB, Section 8) leaves a `final.tar.gz`
that this procedure cannot bring back. To reclaim the disk instead, delete the
server directory tree.

---

## 3. The `Storage` Port contract

The Port is defined in `api/`'s domain layer and depended on by use cases
(ARCHITECTURE.md Section 5.1). Every operation is scoped by an explicit
`(community_id, server_id)` (or, for JARs, unscoped) so the adapter can resolve
the namespace and enforce isolation; no operation accepts an absolute path.

Operations are grouped by the requirement area they serve. Signatures are
language-neutral sketches; the binding Python interface is the `Storage` ABC in
`api/`'s storage domain layer (`storage/domain/port.py`).

**Outages.** Every operation, and every stream and view it hands out, reports a
fault of the store's own I/O as `StorageUnavailableError` on every backend, so a
caller can tell "the store is down, retry" from a refusal or a miss (issues
#2555, #3316). On object that is a 5xx answer or a transport failure
(`ObjectStoreUnavailableError`). On fs and remote-fs it is an `OSError` whose
errno says the device or the mount is failing: `EIO`, `ENODEV`, `ENXIO`, `ESTALE`
and `EBUSY`, and the networked-mount transport errnos `ETIMEDOUT`, `ENOTCONN`,
`EHOSTDOWN`, `EHOSTUNREACH`, `ENETDOWN` and `ENETUNREACH`. So is `EMFILE`, the
process out of file descriptors (issue #3989): `delete_dir` and a directory
rename's measure hold one a level of the tree they walk, and the descriptors
come free as other work ends. The local spool an
object operation stages through answers the same errnos the same way, from its
creation to its last read (issue #4226): `write_snapshot`,
`prune_to_final_snapshot`, `put_jar`, `create_backup_from_current`,
`restore_backup` and `check_backup_health` have one. What the caller's own stream
raises there is not a fault of the spool and keeps its type. Every other errno
keeps the outcome the operation gives it. A path that names nothing (`ENOENT`,
`ENOTDIR`, `EISDIR`, `ELOOP`, `ENAMETOOLONG`) is the operation's miss or refusal,
such as `NotFoundError`. A standing condition an operator has to clear (`EACCES`,
`EPERM`, `EROFS`, `ENOSPC`, `EDQUOT`) stays the raw `OSError`, which the API
answers 500: a 503 would invite a retry that never succeeds.

**What the API log says.** The fs adapter, and the object adapter for its
spools, log each fault they translate at WARNING, naming the errno and the path
the `OSError` names, at most once every 30 seconds for each errno, since a
failing disk fails every request and the 503 names no cause. The
`StorageUnavailableError` this translation raises leaves the fault out of its
message, so a caller that logs it does not name it again:

```text
storage I/O fault, answered as storage unavailable (EIO: [Errno 5] Input/output error: '<root>/communities/<id>/servers/<id>/current'): faults with this errno are not logged again for 30 s
```

A fault on an open descriptor, such as a read or a write of a file, names no
path. A fault that stops the fs pack of a deleted server's `final.tar.gz` is
logged by the pack instead, on every attempt, with the file it stopped at
(Section 2.1). A raw `OSError` that the API answers 500 is logged with its
traceback. A create, an import, a change of the port or of the overrides and a
restore's rewrite of `server.properties` answer one of their writes that fails
503 `seed_failed`, and their WARNING names the error, such as
`OSError: [Errno 28] No space left on device`.

### 3.1 Working-set hydrate / snapshot

Serve the runtime data lifecycle (FR-DATA-4). These move the whole working set
between `current/` and the data plane; they do **not** transfer to the Worker
directly (that is the data-plane endpoint's job, Section 8). `Storage` provides the
authoritative-side stream and the atomic-publish handshake.

| Operation | Purpose | Notes |
|---|---|---|
| `open_hydrate_source(community_id, server_id) -> ReadStream` | Open a read stream over the current authoritative working set | The data plane reads from this to feed a Worker on start/relocation (hydrate). Reads `current/`. |
| `begin_snapshot(community_id, server_id) -> SnapshotHandle` | Start an incoming snapshot transfer | Allocates an isolated `incoming/<transfer-id>/` staging area. |
| `write_snapshot(handle, WriteStream, expected_base?)` | Stream the Worker's working set into staging | Writes only into staging, never `current/`. May be called incrementally. Staging a concurrent delete's prune removed mid-write is refused as `PrunedStoreError` (Section 4.1). |
| `commit_snapshot(handle, *, publisher=None, expected_base=None, publisher_fence=None, declared_base=None) -> int` | Atomically publish the staged snapshot as the new authoritative copy; return the new generation | Atomic publish (Section 4). After return, `current/` reflects the staged set or the prior copy, never a mix of the two: the flip is atomic. Whether the staged set is the complete transfer is the snapshot endpoint's check, not this call's (below). Bumps and returns the working-set generation counter (the new integer the Worker records as the generation its scratch is at) and records `publisher` (the producing Worker's id) alongside it in one atomic marker, read back via `current_publisher`. A `None` publisher records no id (the guard then cannot prove a later publisher foreign, so it refuses no stale base on that ground). `declared_base` (the base the publisher declared, issue #4005) rides in the same marker, read back via `settled_stamp`; the data plane passes the request's `X-Working-Set-Base-Generation`, and `None` records none. `expected_base` is the commit-time stale re-check: the generation the data-plane publish guard validated against before the upload stream (what `current` was at guard time). The commit re-reads the generation under the per-server publish/edit lock (Section 2 generation marker) and refuses with `StaleGenerationError` when it advanced past `expected_base` — another publish, a restore, an at-rest edit or a prune (`PrunedStoreError`, a subclass) that landed DURING the (multi-minute) upload window — so the just-bumped `current` is not clobbered; `None` skips the re-check. The data plane always passes the `current` it read at guard time, whether or not the Worker declared a base. `publisher_fence` is the caller's async check that the publisher may still publish, awaited once under the same lock immediately before the publish; `False` refuses with `PublisherFencedError`. The data plane passes its assignment fence here, because the commit's slow steps before the lock (the fs staging fsync, the object copy) can outlast a release and re-placement. The fence runs while the lock is held, so it must not wait on anything that can wait on this server's lock; `None` skips it. Refuses with `IncompleteTransferError` a staging area that is missing or empty. It cannot tell whether the transfer was complete: the snapshot endpoint's count of the streamed bytes against `Content-Length` is that gate (Sections 4.1 and 8). Refuses with `IntegrityCheckError` if the staged set contains corrupt `.mca` region files, using the single region rule set (Section 8): a non-4096-aligned tail is the normal on-disk shape of a 26.x world, not a tear, on any source — the byte-precise check catches realistic tears. Refuses with `MissingRegionsError` if the staged set dropped some-but-not-all `.mca` files of a still-live dimension (the partial-loss corruption signature) — a full-dimension delete (ALL regions of a dir gone) is allowed, only a partial loss is refused; the error carries the per-directory lost names (recovery in Section 4.5). Refused publishes do NOT bump the generation; the staging is discarded. |
| `abort_snapshot(handle)` | Discard an incomplete/failed transfer | Deletes the staging area; `current/` is untouched. Also the cleanup path for crash recovery (Section 4.3). |
| `current_generation(community_id, server_id) -> int` | Return the current authoritative working-set generation | The counter `commit_snapshot` bumps, read back so the hydrate data plane can stamp the generation it serves (Section 8). Returns 0 while no `generation` marker has been written (Section 2). A prune writes one even for a server that never published. |
| `settled_generation(community_id, server_id) -> int` | Return the generation once no publish is in progress | `current_generation` read under the per-server publish/edit lock, so it waits for a `commit_snapshot` that has passed its `publisher_fence` and not yet flipped. A caller that commits a state the fence refuses (another Worker assigned) before this read therefore sees every publish the fence let through. The servers context's skip-hydrate decision reads the marker this way (`settled_stamp`): read after the start's placement commits, it sees every publish that passed its assignment fence, so a late publish of the previous Worker's final snapshot cannot land after the skip-hydrate decision (#3552). The snapshot upload guard reads its base this way too (#3564). Every mutation of the published working set runs whole under that lock: a commit's or a restore's bump and flip, an at-rest edit's bump and write (rollback and first-file seeding included), and a prune. So the guard sees each one either not started or complete, and one completing after the read advances the generation, which `commit_snapshot`'s `expected_base` re-check refuses. |
| `settled_stamp(community_id, server_id) -> GenerationStamp` | Return the whole generation marker once no publish is in progress | The generation, the publisher, the declared base (issue #4005) and the snapshot a commit wrote the marker for, from one read of the marker, under the same lock as `settled_generation`. Generation 0 with none of them while no marker has been written. Under the same lock it reads the snapshot `current` names, and `flipped` says whether that is the marker's snapshot: whether the commit that wrote the marker published (Section 2). The servers context's skip-hydrate decision reads it ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1), and so does its group-file drop ([`DATABASE.md`](DATABASE.md) Section 7). |
| `current_publisher(community_id, server_id) -> str \| None` | Return the publisher the generation marker records | The id the latest write of the marker recorded: a `commit_snapshot` records its Worker, and a restore or an at-rest edit an API sentinel. Read back from the combined `generation` marker so the publish-time generation guard (Section 8) can allow a same-Worker re-publish (lost-response self-heal) while refusing a different-Worker stale publish (A→B→A). `None` when no snapshot has been published, or the last write recorded no publisher (a publish that sent no `X-Worker-Id`, or a prune) — in which case the guard cannot prove a foreign publisher and refuses no stale base on that ground. |
| `check_current_health(community_id, server_id) -> WorkingSetReport \| None` | Structurally fsck the on-disk authoritative snapshot | Walk `current/` for corrupt `.mca` region files. On fs the walk holds a reader lease, which is per process, so a publish in another process can reclaim the snapshot under it: the API's, under the integrity-sweep CLI's walk. So once the walk ends, or fails with an I/O error, it re-reads `current`: moved by a publish, the new `current` is walked (issue #3537). Read-only — never mutates `current/`. Raises `NotFoundError` if no snapshot has been published, or if `current` is gone once the walk ends (a delete's prune). `None` means the backend **examined nothing** — the answer of an adapter with no local working set to walk (object, the Section 7.3 limitation), deliberately not a healthy report, so the sweep can tell "nothing was looked at" from "looked at and clean". A backend answering `None` answers it for every server, published or not, since it reads nothing that would tell the two apart; the `NotFoundError` clause is the contract of an adapter that does examine. |
| `prune_to_final_snapshot(community_id, server_id, *, fence=None)` | Collapse the working set to one retained `final.tar.gz` and drop the tree | The `DeleteServer` reclaim path (Section 2.1). Packs `current/` then removes `snapshots/`, `incoming/`, `versions/`, and the `current` pointer; advances the generation before the pointer goes, so the generation never goes down even when the caller's row delete then fails — carrying the current publisher forward until the pointer is gone, so a pointer that survives a failed prune keeps the publish-time guard refusing a stale different-publisher upload, and clearing it afterwards; leaves `backups/`. The pointer/symlink is invalidated the instant `final.tar.gz` is durable, so a crash-retry is idempotent and never re-packs over a good final. Fail-closed on a pack failure; on fs a failed removal of `versions/`, which no sweep reclaims, raises too, so the caller's retry finishes it; bypasses the `.mca` gate so a corrupt server stays deletable; with nothing published there is nothing to pack, and it still removes `snapshots/`, `incoming/` and `versions/` and advances the generation, so an upload in flight is refused at commit (Section 2.1). `fence` is the caller's async check that it still holds the exclusion it started under (`DeleteServer` passes its lifecycle lock's, DATABASE.md Section 7), awaited once under the per-server lock after `final.tar.gz` is durable and before the generation advance, or before the GC when nothing is published; what it raises propagates with nothing removed or advanced. It runs while the lock is held, so it must not wait on anything that can wait on this server's lock; `None` skips it. |

The hydrate/snapshot **wire transport** (how `ReadStream`/`WriteStream` bytes
cross the API↔Worker boundary) is the data plane (Section 8). `Storage` only
guarantees the authoritative-side semantics above.

### 3.2 JAR store / reuse

Serve version management (FR-VER-3). JARs are immutable and content-addressed by
their SHA-256, so an identical JAR is stored once and reused across servers and
Communities.

| Operation | Purpose | Notes |
|---|---|---|
| `put_jar(ReadStream) -> JarKey` | Store a JAR, returning its content key | Idempotent: storing the same bytes yields the same key and no duplicate. Key = `sha256`. |
| `has_jar(JarKey) -> bool` | Test presence before downloading from an external source | Lets the `VersionCatalog` adapter skip a redundant fetch. |
| `open_jar(JarKey) -> ReadStream` | Read a stored JAR | The data plane streams this to a Worker as part of hydrate. |
| `jar_pool_stats() -> JarPoolStats` | Count + total bytes of the pooled JARs | A bounded scan of the one `jars/` namespace; platform-admin operational visibility. |
| `list_jars() -> [JarPoolEntry]` | Enumerate pooled JARs with key, size, and store time | The input the reference-counted GC diffs against the live reference set; each entry's `modified_at` feeds the GC safety window. |
| `delete_jar(JarKey)` | Remove a pooled JAR | Idempotent (no error if absent). The reclaim primitive the GC calls on an unreferenced JAR; the reference decision is the GC's, not Storage's. |

**Reference-counted GC.** The pool is reclaimed by a reference-counted
garbage collector: a periodic API-side loop (config `jar_gc.interval_seconds`,
default daily, gated on the control plane with the other schedulers) plus a
platform-admin `POST /versions/jar-pool/gc` manual trigger (audited; returns
`{scanned, deleted, freed_bytes, failed}`). Both run only on a store this database owns;
otherwise the manual trigger answers `409 store_not_owned`, with the reason as
`detail` (Section 4.3).

*Reference model.* A pooled JAR is **live** iff some server row's config records it
as its resolved JAR (`resolved_jar_sha256`, Section 8) — the authoritative
reference set is that bounded DB scan. Snapshots and backups do **not** pin pool
JARs: the hydrate endpoint *injects* the resolved JAR into the working-set tar at
transfer time (Section 8), so the Worker's working dir carries `server.jar` and a
snapshot/backup of it **embeds the JAR inside its own tar**. A start after a restore
pools the JAR again if it is gone. Deleting a server removes its row, and with it
that server's reference. Everything in the pool referenced by no row is an orphan
to reclaim.

*Safety window.* `StartServer` ensures (downloads + stores) the resolved JAR into
the pool **before** it commits the server row carrying that JAR's key
(ensure-then-commit ordering). So a freshly-pooled JAR is briefly present but
unreferenced — exactly an orphan to the GC — while an in-flight start finishes
committing. A pass therefore lists the pool once, at its start, and spares each
JAR whose store/upload time in that listing is less than a fixed safety window old
(one hour, comfortably beyond a normal start's put-to-commit gap). A JAR first
pooled after the listing is not in the pass. One the listing shows older than the
window is judged by that time even when a start pools it again during the pass:
on fs and remote-fs the put replaces the file, restarting its time after the
listing read it, and on the object backend the put skips the upload, so the time
does not change. Such a JAR is kept only when its row has committed by the time
the pass re-checks the live references, immediately before its delete. Otherwise
it is deleted, even under a start that has not committed its row yet.

*Record and failures* (issue #3871). The JAR-pool GC, the plugin-cache GC and the
resource-pack GC (Section 4.3) run a pass the same way:

- Each object a pass reclaims is logged at INFO with its key, its size and its
  age. A resource pack's line also names its pack id. A resource pack's key is
  logged escaped, here, in the WARNING below and in the DEBUG line that says
  where a pass starts: it ends in the upload's filename, and a pack stored before
  the upload refused control characters may carry them (issue #3907). The object
  client's errors and the resource-pack store's name the key escaped too, so a
  failed download's traceback carries it escaped in the `text` log format, which
  keeps a traceback's own line breaks (issue #3922).
- Each pass ends with one summary line: how many objects it listed, how many it
  reclaimed and their bytes, how many deletes failed, and how long it took. The
  line is at INFO when the pass reclaimed or failed anything, and at DEBUG
  otherwise, so a pass with nothing to do leaves no INFO line.
- A delete that fails is logged at WARNING with the key and the error. The pass
  skips that object and goes on, and the next pass tries it again, so one object
  that keeps failing does not starve the ones after it. The manual trigger counts
  these in `failed`.
- Five failed deletes in a row end the pass (issue #3906); a successful delete
  starts the count again. Each failed delete can cost botocore's retries on a
  5xx, so a store that fails them all would otherwise cost every object its
  retries and a WARNING with a traceback. The pass still logs its summary, at
  WARNING with the field `reason=stopped_after_consecutive_failures`, and the
  manual trigger returns what it did so far. The objects it never reached count
  in neither `deleted` nor `failed`; the next pass tries them.
- A delete the store gave no answer to at all ends the pass at once, since every
  later delete would wait out the same timeouts. On the object backend that is a
  transport failure (connection refused, a connect or read timeout, a dropped
  connection) once botocore's retries are spent. A store that answered, even with
  a 5xx or a refusal, failed only that key. On fs and remote-fs (the JAR pool
  only) it is an errno that says the device or the mount's transport is gone:
  `EIO`, `ENODEV`, `ENXIO`, `ESTALE`, `ETIMEDOUT`, `ENOTCONN`, `EHOSTDOWN`,
  `EHOSTUNREACH`, `ENETDOWN` or `ENETUNREACH`. `EIO` is among them because a soft
  NFS mount reports a server that stopped answering that way. `EBUSY`, `EACCES`
  and the rest can be about one file, and only skip it. `EROFS` is a
  whole-filesystem state, but each delete fails at once, so it skips the JAR too,
  and five in a row end the pass.
- A pass that ends early remembers the key it ended at, and the next pass starts
  after it (issue #3934). Ending early means a delete the store gave no answer
  to, or the fifth failed delete in a row. Each GC walks its listing in key
  order, from the key after that one round to the start, so that key comes last.
  From the first pass that ends early, the passes therefore form one continuous
  scan round the keys: each later one moves the scan on by at least one key, or
  by five at the stop.
  - Failures that are in fact tied to keys therefore no longer starve the keys
    after them. Examples are a malformed legacy key the object client cannot
    send, a local-disk `EIO` on one JAR, or objects whose deletes keep being
    refused. With one key that gets no answer, every other orphan is reclaimed
    within two passes. Ten adjacent keys whose deletes keep failing hold back the
    orphan above them for up to two passes.
  - A key whose delete keeps failing still fails in each pass that reaches it.
    One that gets no answer ends that pass with an ERROR from the loop (and, for
    the JAR pool, a `503 storage_unavailable` from the manual trigger) until it is
    fixed or removed.
  - A store that is down ends each pass at its first delete as before, and the
    key moves on to the next orphan each pass.
  - A pass that walks the whole listing without ending early clears the key.
  - The key lives in the API process's memory, so a restart forgets it. The
    periodic JAR-pool GC and its manual trigger share one.
  - A pass with no key starts at a random place in key order and walks up or
    down from it at random, wrapping round (issue #3965). That is the first pass
    of a process, and the pass after one that came round. A pass with a key
    always walks up from after it, so the pass after one that walked down walks
    back over the keys that one met. In one process that costs at worst one more
    pass: six adjacent keys whose deletes keep failing can then hold back the
    orphan above them for up to two passes, as many as ten do.
  - At the default daily intervals, an API process that lives under a day never
    runs the pass that resumes, so across restarts only passes with no key run.
    With one key that gets no answer, such a pass reaches any other orphan with a
    chance of exactly one half, wherever it lies: two restarts on average. With
    several such keys, an orphan with k keys strictly between the two bad keys
    around it is reached with a chance of (k + 1) / 2N, where N is the number of
    keys listed. Two that split the listing in half give one quarter, four
    restarts on average, for every key between them. Sampled over 100 listed
    keys in 400 runs each, the means were 1.9 to 2.0 and 3.6 to 4.1 restarts.
  - A pass that starts after a key says so in a DEBUG line.
- A cancellation (shutdown) ends the pass at once too. A pass that ends at once
  logs no summary; the per-object INFO lines still record what it reclaimed. The
  owner marker's refusal (Section 4.3) stops a pass before it lists anything, as
  before.

### 3.3 Backup archive create / list / restore / delete / transfer

Serve backup management (FR-BAK-1, FR-BAK-2, FR-BAK-4) and off-host transfer
(download / upload). A backup is a self-contained archive of a working set; it does not
depend on a Worker.

| Operation | Purpose | Notes |
|---|---|---|
| `create_backup_from_current(community_id, server_id) -> BackupKey` | Archive the authoritative `current/` into `backups/` | The **stopped-server** path (REQUIREMENTS.md Section 6.9). For a **running** server the Worker quiesces the live world (save-off → save-all → settle-wait, capped at 180 s: a save still writing then refuses the snapshot `quiesce_unavailable`) and commits an on-demand snapshot (`commit_snapshot`) → then the application calls this; `Storage` only ever archives the authoritative copy. The writer counts the tar it writes, every byte of the stream restore will decompress, and a working set whose tar would pass the decompressed-size cap (8 GiB) raises `ArchiveTooLargeError` with nothing written (issue #3859): restore and the upload gate count the same stream toward the same cap, so such a backup could be neither restored nor uploaded again. The writer also counts the members it writes, and a working set whose tar would hold more than 1,000,000 of them, the backup upload gate's entry cap, raises `ArchiveTooLargeError` the same way (issue #3932): the fs writer writes a member for each file and directory, the object writer one for each object. The servers seam answers `409 working_set_too_large`. |
| `list_backups(community_id, server_id) -> [BackupKey]` | Enumerate a server's backups | Metadata (label, timestamp, size) lives in the DB (DATABASE.md); this returns the keys. |
| `list_backup_entries(community_id, server_id) -> [BackupEntry]` | Enumerate a server's backup archives with their store times | The archives `list_backups` lists, each with `modified_at`: the file's mtime on fs, the object's `LastModified` on the object backend. The row-less archive reclaim (Section 4.3) ages a deleted server's archives by it. |
| `record_kept_backup(community_id, server_id, BackupKey \| None)` | Record the archive `DeleteServer` keeps | Writes `kept-backup.json` at the server root (Section 2.1) in one atomic step: a temp sibling and a rename on fs, one PUT on object. It replaces any earlier record. `None` records that no archive is kept. |
| `list_stored_servers() -> [StoredServer]` | Enumerate every server the store holds data for, with its kept-archive record | One entry per `communities/<id>/servers/<id>/` directory or prefix. A name that is not an id is skipped. The record is `None` when the server has none, or one that does not read as a record. The row-less archive reclaim (Section 4.3) reads it for the servers with no row. |
| `restore_backup(community_id, server_id, BackupKey, *, force=False, fence=None, check_properties=None)` | Atomically republish a backup into `current/` | Atomic publish (Section 4). Caller must ensure the server is **stopped** (FR-BAK-4); `Storage` enforces atomicity, the application enforces the stop precondition. A restore replaces `current/`, so it **bumps the working-set generation** like a `commit_snapshot` — otherwise a same-Worker scratch with `held == store` would skip the post-restore hydrate on the next start and boot the PRE-restore world. The publisher is stamped with the `api-restore` sentinel (no producing Worker), so the publish-time guard (Section 8) treats a later publish on an older base as a different-publisher publish and refuses it, unless its Worker is the assigned one and does not await a hydrate. An upload already in flight at the bump is refused by the commit's re-check of the generation. The extracted backup is validated through the integrity gate: a corrupt backup is refused with `IntegrityCheckError` (carrying the `WorkingSetReport`); `current/` is left untouched. Quarantining the backup is an application-layer concern — the caller receives the report and decides what to do. `force=True` (the `?force=true` API override, operator-only) publishes despite corruption and returns the `WorkingSetReport` so the caller can quarantine and audit. An archive whose bytes do not read back as a `tar.gz` at all — truncated, or damaged gzip/tar framing — raises `ArchiveUnreadableError` whatever `force` says, with `current/` untouched (Section 7.3, `UNREADABLE` vs. `QUARANTINED`). A restore **bypasses the missing-region gate (Section 4.5) by design**: that gate diffs a staged set against the prior `current/` to catch a Worker accidentally dropping live regions, but a backup is a **complete, self-consistent set captured as a whole** — it is the authoritative replacement, not an incremental delta over `current/`, so a backup that legitimately holds fewer regions than the current world (an older/smaller world being restored) is exactly the intended operation and must not be refused. The structural `.mca` integrity gate applies regardless (a backup cannot be *internally* corrupt); only the prior-set partial-loss comparison is skipped. **Restore marker↔flip window:** as in `commit_snapshot`, the generation/publisher marker is written *before* the `current` flip (Section 2 generation marker), so a failure between the two leaves the prior world live at the advanced generation with the `api-restore` publisher: holders of the old generation hydrate it again and an upload in flight is refused. The accepted cost: a stopped Worker's unpublished scratch progress is displaced and lost by that hydrate on its next start. The per-server lock serializes the window so no concurrent publish can interleave. A failure *after* the flip — the fs parent-dir fsync, an object pointer write the store applied but whose response was lost — leaves the restored world live at the advanced generation and raises `RestorePartiallyPublishedError` carrying the `WorkingSetReport` and the failure as its `cause`. The caller treats it as a published restore whose later step failed: it quarantines a forced corrupt backup, runs its post-restore steps over the live working set, and audits a forced corrupt restore as published (#3564). On fs a replace of `current` that returned is a known flip, so a failure after it is reported as published with no re-read. A replace that raised may still have renamed (a remote filesystem such as NFS can apply a rename and report it failed), so one read of the link settles it: naming the restored snapshot, it published; naming the prior one, it did not and the failure is re-raised; anything else, or a failed read, is `RestorePublicationUnknownError`. On the object backend a failed pointer write is confirmed by re-reading the pointer (up to 3 reads with a short backoff); when no read answers, `RestorePublicationUnknownError` (same fields) says the restore may have published, and the caller handles it the same way. The copied snapshot is never deleted once its pointer write was attempted. On both backends a failed staging cleanup (on fs, its path probe can itself raise on a failing mount) is logged rather than raised over the outcome on its way out, and the sweep reclaims what is left. `fence` is the caller's async check that it still holds the exclusion it started under (`RestoreBackup` passes its lifecycle lock's, DATABASE.md Section 7), awaited once under the per-server lock after the lock-free extraction and copy and before the generation bump; what it raises propagates with nothing bumped or published. It runs while the lock is held, so it must not wait on anything that can wait on this server's lock; `None` skips it. `check_properties` is the caller's async check of the staged root `server.properties` file, given its bytes (at most 4 MiB by the member rule, Section 3.3), or `None` when the staging holds none (issue #5115). It is awaited once, without the lock, after the extraction and the integrity gate and before the copy and `fence`; what it raises propagates with nothing bumped or published. `RestoreBackup` refuses there a file that the platform keys it re-applies after the publish, or the server's next start, would take past 4 MiB; `None` skips it. |
| `delete_backup(community_id, server_id, BackupKey)` | Remove a backup archive | Idempotent. |
| `open_backup(community_id, server_id, BackupKey, byte_range=None) -> ReadStream` | Stream a stored archive (or one byte range of it) in its native format | Download: yields the archive bytes **verbatim** — the adapter-internal `tar.gz` (Section 2), no recompression. `NotFoundError` for an unknown key. `byte_range` is an **inclusive** `(first, last)` pair the caller has already resolved against `backup_size`, and the stream then yields exactly `last - first + 1` bytes — how a download interrupted mid-transfer resumes. It is a real ranged read (an object-store ranged GET; a filesystem seek), never a prefix discarded off the full stream: serving the tail of a multi-GB archive must not re-read its head. |
| `put_backup(community_id, server_id, WriteStream) -> BackupKey` | Store an uploaded archive verbatim under a fresh key | Upload: the **application** has already validated the archive (opens, reads to its gzip end, and every member passes the one archive member rule below) before this is called; `Storage` only stores the bytes, so the new backup is restorable through `restore_backup` like a created one. The gate reads each member header as restore does (issue #3828), so a header restore refuses, such as a GNU sparse map that cannot describe a file (issue #3802), is refused at upload too. |
| `backup_size(community_id, server_id, BackupKey) -> int` | Report a stored archive's byte count | The size recorded as `size_bytes` at create/upload. `NotFoundError` for an unknown key. |

**Archive before row.** A backup's create and its upload write the archive
first, under a `BackupKey` the application generated, and record the backup's DB
row only once it exists, with its size (issue #4086). A failure after the archive
write and before the row's COMMIT is sent, a cancellation included, deletes the
archive again through `delete_backup`, best effort: a delete that fails is logged
as a `WARNING`. So no row is recorded ahead of its archive. Once the COMMIT is
sent, a failure keeps the archive and is logged as a `WARNING`: a COMMIT can apply
and still raise, so the row may stand (DATABASE.md Section 8). What a crash, a
delete that failed, or an unconfirmed COMMIT that did not apply leaves is an
archive with no row: no listing shows it, and the row-less archive reclaim
(Section 4.3) deletes it once the grace has passed since a pass first saw it
with no row. If the server is deleted first, `DeleteServer` deletes it with the server's other non-retained
archives (Section 2.1). An archive that lands under a server after its delete is
not the one the delete's kept-archive record names, and the reclaim deletes it
once it is older than the grace too (issue #4165).

**One archive member rule.** Both backends judge a backup archive's members by
one rule, shared code in both adapters (`refuse_unrestorable_member`), wherever
they read them: in `restore_backup` and in the `check_backup_health` probe. So
restore and the probe reach the same verdict for an archive on either backend
(issue #3550). The upload gate judges an uploaded archive's members by the same
code (`archive_member.unrestorable_reason`) before it is stored, so an archive
restore would refuse is a `422 invalid_archive` at upload, not a backup that
fails later (issue #3579). The gate also refuses a member the member-name rule
refuses (Section 6.2, issue #3973), as `422 invalid_archive` naming the member
and the reason. Restore and the probe refuse a member the rule refuses too, as
`ArchiveUnreadableError` naming it and the bound it is past (issues #4278,
#3975): more than 128 directory levels or a component past 255 bytes, a tree
no hydrate takes and the Worker cannot snapshot, or a path past 847 bytes,
which no object key holds below a restore's staging prefix. A backup stored
before the rule or before the cap was lowered (issue #3979), or one written of
a working set a snapshot ingest took before it held the rule, can hold one.
Nothing migrates it. The restore answers `409 backup_unreadable` and the
integrity sweep marks it `unreadable`, as for any archive nothing can be
restored from. The answer does not say which, but for a root
`server.properties` past 4 MiB (below); the restore's and the sweep's
WARNING lines carry the store's reason. Like restore and the probe, the gate reads `\` as an ordinary
name character, so `world\..\level.dat` is one name (issue #4274). Restore
writes it under that name on both backends. On object that takes a store that
keeps `\` in a key, which SeaweedFS does only when started with
`-s3.allowBackslashInKey` (Section 7.3, issue #4500). The gate,
restore and the probe all read the archive
whole (issues #3778, #3798, `archive_member.EndCheckedReader`): the tar is
decompressed by our own gzip reader (`archive_member.GzipReader`, issue #3835),
the member walk must stop at the end-of-archive marker, only zeros may follow
it, every gzip member's header, CRC32 and ISIZE must check, only another gzip
member or zero padding may follow a gzip member, and the stream may hold at
most 10,000 gzip members. So all three refuse a header past the first that does
not read, which `tarfile` takes for the end and so would cut the member list
short, a missing or cut marker, a second tar after the first, bytes after the
gzip stream, a gzip member header whose CRC does not match or that sets a
reserved flag bit (issue #3847), and more than 10,000 gzip members, and all
three read every member of a `tar.gz` of several gzip members.
The walk is forward only: a member whose data runs on past its last 512-byte
block, such as a GNU sparse map that takes more data than the member stores,
makes `tarfile` seek back to the next header, and all three refuse that seek. A
read that stays within the block's padding seeks back to no header and is
accepted: the bytes are the member's own, and GNU tar reads them too (issue
#3828). Restore and the probe
read every member's data, a left-out reserved member's (below) included. The
gate, restore and the probe count every byte they decompress toward one
decompressed-size cap, 8 GiB: headers, extended-header data, skipped member
data, padding and the zeros past the marker as well as member data (issues
#3810, #3859, `archive_member.CappedReader`). What each member holds counts
toward the same cap on its own, which for a sparse member includes the holes
restore writes but nothing decompresses. Both backup writers count the same
stream as they write it and write no backup past the cap (the
`create_backup_from_current` row above).
**Any backup the platform wrote can be uploaded again** (issue #3932), with
two exceptions below. The writers count the members they write toward the
backup upload gate's entry cap, 1,000,000 members, files and directories, and
write no backup of more (the same row). The cap is the gate's alone: restore
and the probe have none, so it bounds how many files an uploaded backup makes
restore write and each sweep walk. The gate holds an upload to the character
limit restore and the probe hold a backup to (below). Its body limit is what
the writers can write: 8 GiB plus 8 MiB compressed, past which an upload is
`413 too_large`. The writers hold the tar to 8 GiB, and gzip writes a tar of
incompressible data, as world region files are, 0.0305% longer than it is
(2.5 MiB at 8 GiB), so the limit allows a 1,024th more. The gate reads the
upload where the request spooled it, a chunk at a time, and so does the store
write (issue #3365): what an upload holds in memory does not grow with its size,
but for a path a member (below, issue #3989).
One exception is the member-name rule (Section 6.2), which the gate holds
every member to: the snapshot ingest holds a working set's names to it too
(issues #4607, #3975), but a working set stored before then can hold a name
past it, and so can a backup of it, which restore refuses as well.
All three hold the walk to header limits (`EndCheckedReader`'s
`header_limits`): they refuse more than 1 MiB of headers before a member,
extended headers included, since `tarfile` holds those whole, and members that
hold more than 32 PAX records each, global ones included, since `tarfile` gives
each member a copy of the global records. GNU tar writes one PAX record a
user xattr, so a member with more than about 30 xattrs is refused; real server
data carries a handful at most. The members may also hold only so many
characters of names, link names and PAX records in all, and the gate's
refusal's detail names the limit. A backup the platform writes holds a member
for every file of the working set (with 64-character names, about 96,000 files
from the fs writer already pass 8 Mi, and 131,072 from the object writer), so
restore and the probe allow 8 Mi plus 16 Ki a member (issue #3859), and so does
the gate (issue #3932). The files upload's extract and the server import allow
8 Mi, which their entry cap, 10,000, keeps out of a real archive's reach.
A member the backup writers write holds its name twice, as the
name and as its PAX `path` record, and a few short records (`mtime`; `size`,
`uid`, `gid`, `uname` or `gname` when out of the ustar fields' range): under
9 Ki characters for a 4095-byte name, Linux's `PATH_MAX`, which bounds every
name the fs writer reads from disk and the Worker packs. So every backup the
fs writer writes passes, whatever its member count, and so does every archive
the gate admits. The object writer's names are the snapshot's object keys, so
its backups pass alike only while every key is at most 4095 bytes. The
member-name rule holds every name the files API creates, every member the
backup upload admits and every member a snapshot ingest takes to that
(Section 6.2, issue #3975). No
walk keeps a member it has walked past (issue #3931): `tarfile` keeps every
member it reads, its PAX records included, unless the `TarFile` is opened
with `stream=True`, as every walk's now is, and the fs snapshot ingest
extracts each member as it reaches it rather than through `extractall`, which
kept every directory member to set its modification time once its entries were
in. (The fs ingest, `_extract_tar_into`, sets each member's modification time
as it extracts it, and each entry it creates in a directory after that moves
the directory's: a directory listed before its entries, as the Worker packs
one, ends at the time its last entry was extracted, and an empty one, or one
listed after its entries, keeps its member's.) So the members a walk reads
no longer grow its
memory: a walk of 1,000 members holding all the characters the limit allows, 8 Mi
plus 16 Ki a member, peaked at 24 MiB with ASCII values and at 95 MiB with UCS-4
ones, and peaks at 0.1 MiB and 0.9 MiB. What does grow with the member count is
the one thing the gate and the object backend's restore, probe and snapshot
ingest keep of each member, its path, to find a path named both as a file and as
a directory (below, issues #3989, #4615): measured, 847 MiB a walk for
1,000,000 members at the 847-byte path cap, and 97 MiB for 1,000,000 of 60
bytes. They are sorted once the walk has passed the last member, which holds
the GIL: the event loop ran up to 1.2 s late, once, for 1,000,000 of 847 bytes,
and 0.3 s for 60 bytes. The gate holds an upload to that many members. Restore
and the probe have no entry cap, so a backup of more, written before the
writers' cap or stored past the platform, can cost up to about 5 GiB within the
8 GiB cap: a 256-byte path in each 512-byte ustar header. That is for a tar
with no global PAX record, as both backup writers write. One global PAX `path`
record gives every header after it that path, so a backup stored past the
platform with one of 847 bytes can cost up to about 14 GiB: 895 bytes held a
512-byte header (measured over 200,000 members; the total is computed). The
snapshot ingest has no entry cap either, and neither has the Worker's pack, so the cost
grows with a working set's file count. Held to the member-name rule's path cap
(issue #3975), a tar the Worker packs, which holds no global PAX record, costs
at most about 29 GiB within the data plane's 50 GiB body cap: a 255-byte
directory path in each 512-byte ustar header, 297 bytes held a member
(measured); a longer path needs an extended header of its own and holds less a
body byte, 0.43 at 847 bytes against 0.58. A sender that is not the Worker can
give every header after one global PAX `path` record that record's 847-byte
path: 889 bytes held a 512-byte header (measured over 200,000 members), 1.74 a
body byte, about 87 GiB at the cap (computed). The fs restore,
probe and ingest keep nothing: the filesystem holds what they extracted.
Past any of these limits restore and the
probe raise `ArchiveUnreadableError`. They take a member no deeper than the
member-name rule's 128 directory levels (above, issue #3975). The fs adapter
creates a member's directories, and packs a working set for hydrate, backup
create and prune, one level at a time (issue #3859), so a deeper working set
stored before the rule still packs. `tarfile.add` and `Path.mkdir` recursed
once a level and raised `RecursionError` for a tree about 1,000 levels deep.
The fs files API's writes still create directories that way, but the
member-name rule bounds them at 128 levels (Section 6.2), and the snapshot
ingest refuses a member past those levels before it creates any of its
directories (issue #4607). A GNU sparse member's map is bounded too (issue
#3869): `tarfile` builds it a region at a time, so a map of more than 10,000 regions is refused
as a header that does not read, and so are members whose maps have more than
1,000,000 in all, as a header limit. GNU tar 1.35 writes 2 to 17 regions for
disk images and a region file with freed sectors, and one a write for a file
written in places. `--hole-detection=raw` maps every zero block, so there the
count grows with the file: 886 for that 8.8 MiB region file, a member's bound
11 times that. Before, one member's map could have about 260,000 regions
within the 1 MiB budget, at 0.3 s of CPU and 48 MiB to read and drain, again
for each such member. Now the regions a walk counts take it at most 5.7 s of
CPU, in format 0.0, and a member over the bound still costs what reading its
map costs, once: up to 0.2 s and 28 MiB, since `tarfile` builds the map before
it can be counted. The map slots `tarfile` parses and drops, an old-GNU slot of
zeros or a format 0.0 offset with no length, are not counted: they cost no more
than other header bytes do. The
snapshot ingest reads a snapshot through the same reader stack and holds it to
the same limits as restore (issue #3931, Section 8): its cap is the spool's
own length, since the data plane bounds the body at 50 GiB. All three, and the
ingest, refuse a chain of extended headers too long for `tarfile`, which reads
them recursively: a few hundred before one member (`ArchiveUnreadableError` at
restore and the probe, issue #3859, and `422 invalid_archive` at the ingest,
issue #3931). Our header read reports `tarfile`'s `RecursionError` there as an
archive that does not read. The gate runs off the event loop thread
(issue #3801), on a pool of two threads that it shares with the files upload's
extract and the server import (issues #3843, #3912), so a slow archive cannot
hold the default executor that the fs backend and the sweep run on. Every
read of a plugin jar's manifest (the plugin upload, the catalog install and
update, and the restore's plugin reconcile, issue #3936) and the resource-pack
upload's validation run on that pool too. The plugin upload and the
resource-pack upload admit at most four uploads at a time between them, apart
from the archive uploads, and refuse one past that as `503 upload_busy` (issue
#3917). The catalog's and the reconcile's reads are not admitted, so an admitted
upload can wait behind them. The
four archive upload routes, the creation from an uploaded modpack the fourth,
and the creation from a modpack picked on Modrinth (issue #4987) admit at most
four archive uploads at a time between them, twice as many as the pool has threads. One past that is `503 upload_busy`, refused before
its archive is read. A validating thread still holds the GIL, so the
event loop runs late while it decompresses: with one such thread, a 1 ms loop
tick was measured late by up to 29 ms at the 99th percentile and 100 ms at
most (several threads were not measured). Once an upload's body is read, a
client that disconnects does not cancel it: the validation runs to its end,
keeping its pool thread and its admission slot, and the backup is stored.
Empty gzip members and zero padding after the gzip stream add no decompressed
bytes, so no decompressed-size cap sees them; the gzip reader bounds what they
cost in the gate, restore and the probe instead (issue #3835): at most 10,000
gzip members, and zero padding skipped in bulk rather than one byte at a time.
Each member is
first read without the conventional
tar root prefix that `tar -C dir -cf - .` writes (issue #3574): the root's own `.` /
`./` directory entry is skipped, and exactly one leading `./` is stripped from
every other member, so `./world/level.dat` is judged, restored and checked
against the reserved names below as `world/level.dat`. A member is restorable
only when it is then:

- a regular file or a directory — a hard link, symlink, device, FIFO or other
  special member is refused;
- at a relative name with no `..` component — an absolute name (leading `/`)
  is refused, and so is any `..`, even one that stays inside the tree;
- at a canonical name, with no empty or `.` segment — `world//level.dat`,
  `world/./level.dat` and `././level.dat` (a second `./` once the root prefix
  is gone) are refused (issue #3574). The one trailing `/` tar writes on a
  directory member is fine;
- at a name with no NUL — no file system holds one in a name, so no backup the
  platform writes has one. Only a PAX record can carry one, `path` or
  `GNU.sparse.name`, and the rule refuses either. The reason is
  `has a NUL character` (issue #4387). Other control characters
  stay: a running server can create a name with one; and
- for the root `server.properties` file, at most 4 MiB
  (`archive_member.MAX_SERVER_PROPERTIES_BYTES`, issue #5065), the most the
  Worker reads at start and the cap the import and the files API hold the file
  to. A restore of a larger one would leave a server that cannot start. The
  size is the member's, the one its header gives. The platform keys a restore
  re-applies after the publish, and the server's next start, can grow a
  smaller one past 4 MiB, which the servers restore refuses before the publish
  (below, issue #5115).
  Every root `server.properties` member is judged, so of several the one a
  restore keeps, the last, is judged too. A same-named file deeper in the
  tree is ordinary user data.

An archive holding a refused member reads fine, but nothing can be restored
from it, so restore and the probe both raise `ArchiveUnreadableError` whatever
`force` says, with `current/` untouched. The servers seam answers restore with
`409 backup_unreadable`, and the sweep records `UNREADABLE` (Section 7.3). The
platform's own producers never emit such a member: the Worker's pack and the fs
writer name members after real directory entries. The one exception is a root
`server.properties` past 4 MiB, which a backup holds when its working set did.
So its refusal alone is `ArchivePropertiesTooLargeError`, an
`ArchiveUnreadableError` whose restore answer carries a `detail` saying the
file is past 4 MiB (issue #5065). The restore records the backup `UNREADABLE`
as for any other, so a later attempt is refused from that verdict without a
read, and with no `detail`.

A root `server.properties` the rule takes can still leave a server that cannot
start: after the publish, the servers restore re-applies this server's port,
RCON keys and resource pack to it (issue #2621), and the server's next start
writes its port and RCON lines, and the resource-pack lines of a server with a
pack, before and after the file's other lines, with a fresh 43-character RCON
password (issues #4769, #5050, #6177, #6314). Either can take a
file near 4 MiB past it. So `restore_backup` hands
the staged file to the caller's `check_properties` before it publishes, and
`RestoreBackup` measures the file those keys would give, as published and
after that start. One past 4 MiB is `RestoredPropertiesTooLargeError`,
answered `409 backup_unreadable` with a `detail` saying so, with `current/`
untouched (issue #5115). The backup is not recorded `UNREADABLE`: the verdict
depends on the server's keys as well as the archive, so neither the probe nor
the upload gate, which read the archive alone, judges it.

An object snapshot can still
hold two kinds of legacy key, and the backup and `final.tar.gz` writers leave
both out (issue #3574):

- the `//.dir` key from a past root `make_dir` bug (issue #1944), whose member
  would be the absolute `/.dir`. Hydrate and the directory listing hide it too.
- a **legacy non-canonical key** — one with an empty or `.` segment, such as
  `world//level.dat`, which snapshot ingest and restore accepted before issue
  #3574. Each one left out is logged as a WARNING naming the key. The directory
  listing skips the empty- or `.`-named entry such a key would make, with the
  same WARNING, so a walk over it (the directory download, the server export)
  ends instead of listing the same level forever. Hydrate still hands it to the
  Worker, whose unpack cleans the path, so the Worker's next snapshot stores it
  at its canonical name.

The fs extraction also keeps `tarfile.data_filter`'s other protections (mode
sanitising and the like) on top of the rule. Snapshot ingest reads members the
same way — root prefix stripped, root entry skipped — and takes only canonical
names, on both backends, so no new non-canonical key is ever stored.

On fs, a member whose name the filesystem cannot hold under the restore's
staging directory, a component past `NAME_MAX` (255 bytes) or a path past
`PATH_MAX` once joined to it, is refused the same way: restore and the probe
raise `ArchiveUnreadableError` naming the member and saying its name is too
long for this filesystem, rather than a raw `OSError` (`ENAMETOOLONG`, issue
#3931). Restore applies the member-name rule first (above, issue #3975), so
a component past 255 bytes is refused as past the rule on both backends, and
only a path joined to a storage root longer than Section 6.2 allows still
reaches `PATH_MAX`.

**A path is a file or a directory, never both** (issue #3989). An archive that
names one path both ways, a file member and another member at its path or
below it, in either order (file `a` then directory `a` or file `a/b`, or
either of those then file `a`), holds nothing a restore can publish. Restore
and the probe raise `ArchiveUnreadableError` naming the path, whatever `force`
says, with `current/` untouched, and the gate refuses it as
`422 invalid_archive`. So does the snapshot ingest, on both backends, with
nothing published (Section 8, issue #4615). On fs the later member's extraction
fails (`EEXIST`, `ENOTDIR` or `EISDIR`), and that is reported so, not as a raw
`OSError` naming the staging directory. The object store would keep both keys,
or the later one alone, so the object walks and the gate keep each member's path
and look once they have passed the last (`archive_member.MemberPaths`, its cost
above). Two members of one kind at one path are not refused: the later restores
over the earlier, on both backends. No backup the platform writes names a path
both ways, but for an object backup of a store that holds a file and a key below
it: the files API could make one before issues #4318 and #4324 (Section 3.4),
and the object snapshot ingest published one from a tar that names a path both
ways, which the Worker's pack never writes, before issue #4615. Such a backup
restored before, both keys and all, and is now unreadable: the next sweep
records it `UNREADABLE`, and the gate refuses it too.

**Backups stored before the read to the end.** Until PR #3800 (issue #3778)
the upload gate read an archive with `tarfile`, which stops at the
end-of-archive marker, so it admitted an archive with no marker, with non-zero
bytes in the rest of the last record, with bytes after the gzip stream, or with
a second `tar.gz` appended. Restore and the probe now refuse all four (issue
#3798): restore raises `ArchiveUnreadableError` whatever `force` says, and the
next health sweep records the backup `UNREADABLE`. The same goes for the damaged
archives the gate admitted: one whose gzip CRC32 or ISIZE does not match, whose
gzip trailer is cut or whose header past the first does not read, all admitted
before PR #3800, and one with a sparse member whose data runs past its last
512-byte block, admitted until issue #3798. This is intended: such an archive
cannot be shown to hold every member it claims, and no producer the platform
runs writes one. Until issue #3835 the gate read gzip with `gzip.GzipFile`, so
it also admitted any number of gzip members, a gzip member header whose CRC
does not match and one that sets a reserved flag bit. Restore and the probe
now refuse all three the same way. No producer the platform runs or tests
writes any of them. A writer that puts at most 64 KiB of tar in each gzip
member, as BGZF does, passes 10,000 members at about 620 MiB of tar. Both
backup writers use `tarfile` over one gzip stream, the Worker's pack closes its
tar writer on every path, and GNU tar, pigz, Go `archive/tar` and Python
`tarfile` archives read whole.

**Backups stored before restore counted every byte.** Until issue #3859
restore and the probe counted member data and the zeros past the marker only,
held no header limits, and took a chain of extended headers as a raw error. So
a stored backup now reads as `ArchiveTooLargeError` (`UNREADABLE` at the next
sweep) if its decompressed stream passes 8 GiB though its member data does
not, and as `ArchiveUnreadableError` if it holds more than 1 MiB of headers
before a member, a member with more than 32 PAX records (global ones included,
such as GNU tar's `--xattrs` on a file with about 30 xattrs or more), members
holding more than 8 Mi characters plus 16 Ki a member, or a chain of extended
headers `tarfile` cannot read. The gate admitted all of them until PR #3840
(issue #3810): it counted drained member data and the zeros past the marker
only, so an upload stored before then can be the first too, as can a backup
the platform wrote of a working set near 8 GiB. No backup the platform writes
now is any of them while every object key is at most 4095 bytes: the writers
stay under the cap, and within the header limits for names of that length.
The member-name rule holds the names the files API creates, the members an
upload admits and the members a snapshot ingest takes to 847 bytes (Section
6.2, issue #3975). A key stored before it can still make a backup the object
writer packs pass the character limit and read as `ArchiveUnreadableError`.

**Backups stored before the gate read headers as restore does.** Until issue
#3828 the gate read member headers with plain `tarfile`, so it admitted a GNU
sparse map restore refuses (issue #3802). Restore and the probe now also refuse
a member with a size past `2**63 - 1` bytes (until then `ArchiveTooLargeError`),
a PAX `size` record that disagrees with its GNU sparse real size (restored at
the size `tarfile` read last), or a name other than its `GNU.sparse.name`
(restored under GNU tar's `GNUSparseFile.<pid>/` name). Each reads as
`ArchiveUnreadableError`, and the next health sweep records the backup
`UNREADABLE`. No producer the platform
runs writes a sparse member, and GNU tar writes a renamed one only in sparse
format 0.1, for a long name.

**Backups stored before sparse maps were bounded.** Until issue #3869 every
walk took a GNU sparse map of any length. A stored backup with a member whose
map has more than 10,000 regions, or whose members' maps have more than
1,000,000 in all, now reads as `ArchiveUnreadableError`, and the next health
sweep records it `UNREADABLE`. No producer the platform runs writes a sparse
member.

**Backup size impact of plugin/mod JARs.** Backups archive the
entire authoritative `current/` working set, which includes all plugin and mod
JARs deployed into the server's content directory (`mods/`, `plugins/`). A
server with 500 MiB of mods will produce backups of at least that size (plus
the world data), effectively doubling the per-server storage footprint when a
backup is retained. Operators should account for this when sizing storage and
setting backup retention policies for mod-heavy servers.

### 3.4 File read / edit on the authoritative copy

Serve file management for **stopped** servers (FR-FILE-1, FR-FILE-2). For a
running server, file ops route over the control plane to the Worker's live
working set and do **not** touch `Storage` (ARCHITECTURE.md Section 7.2); those
paths are not part of this Port.

| Operation | Purpose | Notes |
|---|---|---|
| `read_file(community_id, server_id, rel_path, max_bytes=None) -> bytes` | Read one file from `current/` (whole bytes) | `rel_path` is validated against traversal (Section 6). Whole-bytes by design: the small-edit / preview read, and the base64-payload `GET ?path=` route where the bytes *are* the JSON body. A large single-file **download** uses `open_file_stream`. With `max_bytes`, a larger file is `FileTooLargeToReadError`, judged from its size (an fs `fstat` of the opened file, an object `HEAD`) before any of it is read. An object read also counts the bytes its `GET` delivers and refuses past the cap, since a write can replace the object between the two. The `GET ?path=` route passes the 4 MiB edit cap (#5044). |
| `open_file_stream(community_id, server_id, rel_path) -> ReadStream` | Open a chunked read stream over one file in `current/` | The per-file analogue of `open_hydrate_source`: a large single-file download streams without buffering the whole file in RAM. Same lease contract — the live snapshot is resolved and the active-reader lease taken on the FIRST iteration, released on finish/early-close/error (Section 4.3). `NotFoundError` for a missing file or unpublished snapshot. |
| `list_dir(community_id, server_id, rel_path) -> [entry]` | Browse a directory in `current/` | Same path validation. |
| `open_search_view(community_id, server_id) -> view` | `list_dir` and `read_file` for a file search | Answers as those two do. The object backend holds one client, one lease and one listing of the snapshot for the whole search (issue #5790). |
| `write_file(community_id, server_id, rel_path, bytes \| BinaryIO, origin=None, keep_version=True)` | Edit one file in `current/`, retaining the prior version | Captures the prior content into `versions/` (Section 5) before overwriting, recording `origin` beside it when one is given; on object, not when the store answers that copy with a fault of its own (Section 5). The capture replaces the version of the file's last edit when that edit failed before it changed anything (Section 5). `keep_version=False` captures nothing, for a managed plugin jar. The per-file write is atomic (Section 4.4). A binary file is read once, from where it stands to its end, a chunk at a time: fs copies it into the file it stages under `incoming/`, and object uploads it in 8 MiB parts, each read off the event loop. The plugin install hands over its upload's spool so (issue #3365). Bumps the generation + stamps the `api-edit` sentinel (Section 4.4). |
| `delete_file(community_id, server_id, rel_path, origin=None, keep_version=True)` | Delete one file from `current/`, retaining the prior content | Captures the content into `versions/` (Section 5) **before** removing, so a delete is reversible by rollback exactly like an edit, recording `origin` beside it when one is given, and replacing a failed last edit's version as `write_file` does. On object, a copy the store answers with a fault of its own captures nothing, as for `write_file`. `keep_version=False` captures nothing, for a managed plugin jar. Missing path → `NotFoundError`. Bumps the generation + stamps the `api-edit` sentinel (Section 4.4). |
| `delete_dir(community_id, server_id, rel_path)` | Recursively delete a directory subtree from `current/` | **No** per-file version capture: file versioning (Section 5) is the fine-grained single-file mechanism, whereas whole-subtree recovery is what backups (Section 3.3) exist for; capturing a version per member of a large subtree would be a storage-amplification bomb. Missing dir → `NotFoundError`. Bumps the generation + stamps the `api-edit` sentinel (Section 4.4). **Not crash-atomic across the subtree:** fs uses `rmtree` (per-member unlinks); object uses a per-object delete loop. A crash mid-op leaves a partially deleted subtree at the advanced generation (Section 4.4 accepted gap). |
| `rename_file(community_id, server_id, from_path, to_path)` | Rename/move a single file within `current/` | **No** version capture on either side: a rename does not change the content, so retaining versions would waste storage; the caller's content-addressed cache (plugin JARs) or backups cover recovery. Missing source → `NotFoundError`. A file already at the destination is replaced; a directory there → `PathOccupiedError`. Bumps the generation + stamps the `api-edit` sentinel (Section 4.4). Atomic on fs (`rename(2)`); on object backends it is a copy+delete pair — not crash-atomic (Section 4.4). |
| `rename_dir(community_id, server_id, from_path, to_path)` | Rename/move a directory within `current/` | **No** per-file version capture (same reasoning as `delete_dir`). Missing source dir → `NotFoundError`. Never replaces: any entry already at the destination — a file, or a directory, empty or not — → `PathOccupiedError`, with nothing moved (issue #3030). Bumps the generation + stamps the `api-edit` sentinel (Section 4.4). Atomic on fs (`rename(2)`); on object backends it is a per-object copy+delete loop — not crash-atomic (Section 4.4). |
| `make_dir(community_id, server_id, rel_path)` | Create an (empty) directory in `current/` | Backend-dependent (see note). Idempotent. **Requires a published snapshot** — a never-snapshotted server has no live `current/` to create the directory under, so `make_dir` raises `NotFoundError` on both adapters. Bumps the generation + stamps the `api-edit` sentinel (Section 4.4), uniformly with the other edits. On object backends it also writes a zero-byte `.dir` marker object under the prefix so the otherwise-empty directory is visible in listings (see note). |

**Empty-directory representation (`make_dir`).** fs / remote-fs materialize a real
empty directory, which rides the hydrate tar as a directory member (the tar is
built recursively, so empty dirs survive a snapshot round-trip). **Object storage
has no real directories** — a directory exists only as the shared key-prefix of
its files (Section 7.3), so an *empty* directory has no key to make it visible. To
give it one, `make_dir` writes a zero-byte `.dir` marker object under the directory
prefix, so the otherwise-empty directory shows up in listings. `list_dir`
filters the `.dir` marker out of its entries (`_entries_at_level`). The marker is
a real object, though: it rides the hydrate tar to the Worker (a literal
`foo/.dir` file appears in the live working directory), so the API's file
listing leaves a `.dir` file out, running and at rest, on either backend
(issues #5253, #5258). On fs such a file is no marker but one that a restored
object-store backup, an import or the server's own code left; the listing
leaves it out too, so it lists neither stopped nor running, as on object. A
read or download by its path still returns it, and on fs a search by name
still finds it and a folder's zip still holds it. On fs the web UI deletes it
from the viewer, which that search hit opens, or with its folder. The marker
is re-packed into the next snapshot, and is carried into
`create_backup_from_current`/restore — so on object backends the
empty directory persists as a `.dir` marker throughout the working-set lifecycle
rather than as a true directory entry. On both backends `make_dir` bumps the
generation marker (Section 4.4), so the store generation stays in lockstep across
adapters.

**A directory emptied by `delete_file` (issue #3096).** An empty directory is not
guaranteed to exist. After `delete_file` removes a directory's last member,
whether the directory remains depends on the backend. fs keeps it: `list_dir` on
it answers `[]` and `delete_dir` succeeds. The object backend drops it, because
no key is left under its prefix: its parent no longer lists it, and `list_dir`
and `delete_dir` on it raise `NotFoundError`. A caller therefore treats a later
`NotFoundError` from `list_dir` or `delete_dir` on that directory as "already
gone", not as a failure. The same holds when the last member leaves by
`rename_file` or by `delete_dir` of a subdirectory. On the object backend the
answer also depends on how the directory came to be. A directory made by
`make_dir` keeps its `.dir` marker, so it survives being emptied and lists as
`[]`. A directory that arrived in a snapshot, or that `write_file` created as a
file's parent, has no marker and is gone with its last member. A snapshot also
drops empty directories on the object backend: only the tar's file members
become keys, so an empty directory in the Worker's working directory is gone
after the next snapshot, where fs keeps it.

**A name is a file or a directory, never both.** `write_file`, `make_dir` and
the destination of either rename raise `PathOccupiedError` when a file stands
where the mutation needs a directory: at the `make_dir` or `rename_dir`
destination itself, or at any parent. `current/` is left as it was. fs gets
this from the kernel (`EEXIST`, `ENOTDIR`), except a file at the `make_dir`
or `rename_dir` target, which it probes. The object backend checks for itself,
with one `HEAD` per directory component under the per-server lock, before it
writes. Without the check, a key below a file's key would list the name as
both (issues #4318, #4324). `rollback_file` writes through `write_file`, so it
raises the same. The servers seam answers `409 destination_exists`.

**The names a door may create.** Above this Port, every door that creates a
name refuses one the member-name rule refuses (Section 6.2, issue #3973): more
than 128 directory levels, a component past 255 bytes or a path past 847
bytes, a directory make-dir creates past 842, on both backends alike. The files-API doors also refuse the characters
an uploaded file's name may not carry. `RelPath` itself stays permissive, so
the reads, deletes and a rename away reach a name created before the rule.

**The Worker's generation-marker name is reserved at the root.** The Worker
stamps `.mcsd_generation` in the working-set root on every hydrate and treats
every root entry whose name starts with `.mcsd_generation` as its own: a
snapshot leaves such entries out, and a hydrate does not unpack them. So no
operator entry may be created there, and the application refuses one above this
Port on every door that writes into `current/`: the files-API write (running too,
where it would overwrite the live marker), make-dir, upload and its archive
members, a rename's destination, a rollback (a version retained before the
guard included), a server import (directory-only members too) and a backup
upload — each a
`422` `reserved_name` (issue #3433). Only the root name is reserved; a
same-named entry deeper in the tree is ordinary user data. Reads, deletes and a
rename *away* stay open, so an entry planted before the guard can be cleared
while the server is stopped. Before the Worker skipped these members on
unpack, such an entry as a directory took the marker's name and made every
hydrate, and so every start, fail on the marker write.

Restoring a backup **already stored** — one created or uploaded before the name
was reserved — is not refused for such an entry: refusing would leave that backup
unrestorable. Instead `restore_backup` leaves out every archive member that
lands at, or under, a root name starting `.mcsd_generation` before publication,
on both backends, and logs one `WARNING` naming the backup and how many members
it dropped. The member rule (Section 3.3) is applied first, so an absolute or
`..` spelling such as `/.mcsd_generation/x`, `world/../.mcsd_generation/x` or
`.mcsd_generation/../server.properties` is refused as an unrestorable archive,
not dropped. A `./.mcsd_generation-cache` member is the same member as
`.mcsd_generation-cache` once the tar root prefix is stripped, so it is dropped.
The backup health check judges members the same way, so it judges
exactly what a restore would publish. A nested same-named member is restored as usual. The dropped entries are
inert anyway — the Worker would skip them on unpack — so dropping them only keeps
them out of `current/`.

A server export leaves such root entries out of its archive the same way, with
a `WARNING` for each member it leaves out, since a server import refuses an
archive that holds one (issue #4539).

**The object store's directory-marker name is reserved at every level.** On
the object backend a directory `make_dir` creates is a zero-byte `<dir>/.dir`
marker (the `make_dir` note above), which `list_dir` hides and every later `make_dir`
of that directory writes again. So a user file named `.dir` is hidden from the
listing and emptied by the next `make_dir` of its directory, and a directory
named `.dir` shares its name with the marker key its parent's `make_dir`
writes. The files-API doors therefore refuse a destination with any component
named exactly `.dir`, at any depth and on both backends, with `422`
`reserved_name` (issue #4538): the write (running too), make-dir, upload and
its archive members, a rename's destination and a rollback. Reads, deletes and
a rename *away* stay open, so a `.dir` entry made before the guard stays
reachable. Only those doors refuse it. A backup of the object store holds the
markers as `.dir` members, so a backup upload and a restore cannot refuse the
name, and a server import and a snapshot of the running server's files do not
either. A `.dir` file that arrives by one of those still collides with the
marker on the object backend. So that such a backup still extracts through the
files-API upload, an extract reads an empty member whose last component is
`.dir` as the marker it is: it makes the folder, judged as a make-dir of it is,
on both backends, and writes no file. A `.dir` member with content is refused.

### 3.5 File version retention / rollback

Serve versioned edits (FR-FILE-3). See Section 5 for the retention scheme.

| Operation | Purpose | Notes |
|---|---|---|
| `list_file_versions(community_id, server_id, rel_path) -> [FileVersion]` | List retained prior versions of a file | Ordered newest-first. Each is its `VersionId`, its size in bytes and its origin, or none when no origin reads (Section 5). Versions are storage-only — the ids are enumerated from the backend, not from a DB index (Section 5). |
| `retain_file_version(community_id, server_id, rel_path) -> VersionId \| None` | Retain a file's current content as a version unless it equals the newest | The capture a running server's edit makes first (Section 5). Returns the captured version's id, or none when it captured none. Records no origin. Never changes `current/`. |
| `record_file_version_origin(community_id, server_id, rel_path, VersionId, VersionOrigin)` | Record who changed a file away from a version `retain_file_version` captured | Written once the Worker has accepted the running edit the capture was for, so a refused edit names no user. A version no longer in the file's ring, or never in it, gets none, so no sidecar outlives its version (Section 5). |
| `read_file_version(community_id, server_id, rel_path, VersionId, max_bytes=None) -> bytes` | Read a specific retained version | For preview/diff before rollback. With `max_bytes`, a larger version is `FileTooLargeToReadError`, as `read_file` refuses a file; the preview route passes the 4 MiB edit cap (#5044). |
| `rollback_file(community_id, server_id, rel_path, VersionId, origin=None)` | Restore a file to a retained version | Implemented as a `write_file` of the old content with `origin`, so the pre-rollback content is itself retained (rollback is reversible) and the generation bump + `api-edit` sentinel ride that delegated write. |

---

## 4. Atomic publish

**Requirement (FR-DATA-6).** A snapshot or backup restore must never overwrite
the authoritative copy with a partial transfer. The authoritative `current/`
must, at every instant and after any crash, reflect either the *prior*
complete state or a *new* complete state — never a half-written mix.

### 4.1 The staging-then-publish protocol

Every operation that replaces `current/` (snapshot commit, backup restore)
follows the same two-phase shape:

1. **Stage.** Write the entire new working set into an isolated, non-authoritative
   location (`incoming/<transfer-id>/` for snapshots; `incoming/restore-<backup-id>/`
   for restores). `current/` is untouched throughout.
2. **Publish.** Once the staged copy is **proven complete**, move it into
   `snapshots/<snapshot-id>/` and make it authoritative by a single atomic
   pointer switch (Section 4.2). The pointer switch is the only step that changes
   what `current` resolves to. Only after it succeeds is the prior snapshot
   reclaimed.

A transfer is "proven complete" by the snapshot endpoint, not by `Storage`: it
refuses a body with no `Content-Length`, counts the bytes it streams into
staging, and aborts the staging, unpublished, when the count does not match
(Section 8). There is no manifest. `Storage.commit_snapshot` cannot tell a
complete transfer from a partial one: for completeness it checks only that the
staging area exists and is not empty (below).

An empty staging area is not a publishable transfer: a worker packing an empty
working set is a bug signal, never a valid snapshot. `Storage.commit_snapshot`
refuses it with `IncompleteTransferError`, which the snapshot endpoint surfaces
as `400 empty_snapshot` (Section 8). One exception: a concurrent delete's prune
removes `incoming/` along with the working set, so a staging area found missing
while the store shows the prune signature (generation moved past the guard's base,
no live `current`) is refused as `PrunedStoreError` instead, the same
`409 deleted_during_upload` as the commit re-check. The same holds when the
prune removes the spool, staging directory or staged objects while a lock-free
step still reads them: the fs write's staging check, spool creation and spool
reopen, and the commit's empty check (including a staging the prune has emptied
but not yet removed), integrity gate, fsync or object copy. A missing file or
object without the prune signature stays the error it was, and an empty upload
without it stays `empty_snapshot`. A failed object copy first removes the objects
it already copied into its fresh, never-pointed-at snapshot prefix, so a prune
that ran between two copies leaves nothing behind; if that removal fails too, the
error is logged, the original error still propagates, and the sweep reclaims the
prefix.

### 4.2 What "single atomic step" means per backend family

The publish step's atomicity is realized differently per adapter family, but the
*observable guarantee* is identical (Section 7 tabulates it per adapter):

- **fs / remote-fs:** publish is a **`current` symlink flip**, mirroring the
  object backend's pointer design. The staged copy is first moved into
  `snapshots/<snapshot-id>/` (a fresh, never-before-published name, so this move
  never overwrites anything authoritative). Then a new symlink is created at a
  temporary name pointing at that snapshot and **atomically renamed over
  `current`** (`rename(2)` of one symlink onto another, within the server
  directory). Same-directory rename is atomic on POSIX filesystems, so `current`
  resolves to either the old snapshot or the new one at every instant — it is
  never absent and never partial. The prior snapshot is deleted only after
  the flip returns.

  This is chosen over `renameat2(RENAME_EXCHANGE)` (Linux-only; commonly
  unsupported over NFS/SMB) and over deleting `current/` then renaming the new
  copy into place (which leaves a window where `current` does not exist —
  exactly what FR-DATA-6 forbids). A symlink flip needs only atomic same-directory
  rename, which is the guarantee the remote-fs adapter requires of its mount in
  any case (Section 7.2), so it is the portable option across all path-based
  backends.
- **object:** there is no atomic multi-object rename, so the published state is
  named by a **single pointer object** (a small `current.json`-style manifest
  listing the object keys that make up the live working set). Publish writes all
  data objects under a fresh, unique prefix, then **atomically overwrites the one
  pointer object** to reference the new prefix. The pointer flip is a single
  object PUT, which object stores serve atomically (last-writer-wins,
  read-after-write). The prior prefix's objects are garbage-collected after the
  flip (Section 7.3).

For the fs / remote-fs backends, the staged tree's file data is fsynced
(`_fsync_tree`) before the pointer flip, and a staged directory the fsync cannot
list fails the publish, as a failed fsync does (#4362). The exception is a
staged directory that vanished: only a concurrent prune removes a leased
staging, and the checks under the server lock refuse that publish by name (the
commit's re-check, the restore's fence). The `snapshots/` directory is fsynced
after the staging-to-snapshots move so the rename entry is durable.
After the symlink rename the parent directory (`server_root`) is fsynced so the
flip itself survives power loss (symmetric with the Section 4.4 single-file
fsync note); a flip that is lost despite being complete is otherwise bounded by
the FR-DATA-5 RPO.

### 4.3 Crash safety

| Crash point | fs / remote-fs | object |
|---|---|---|
| During **stage** (writing `incoming/`) | `current` still points at the old snapshot; orphan staging dir is cleaned by `abort_snapshot` or a startup sweep | pointer still references old prefix; orphan data objects under the un-referenced prefix are GC'd |
| After stage, before the staged copy is **moved into `snapshots/`** | `current` unchanged (old snapshot); the staged dir in `incoming/` is an orphan, cleaned on recovery | pointer still references old prefix; new prefix is orphaned and GC'd |
| After move into `snapshots/`, before the **symlink flip** | `current` still points at the old snapshot; the freshly moved `snapshots/<snapshot-id>/` is not yet referenced, so it is an orphan, cleaned by the startup sweep (it is unreferenced because no symlink targets it, and the crash took the publish's registration with it, below) | (no analogue — object stage writes directly under the new prefix) |
| During the **symlink flip** | same-directory rename is atomic — `current` resolves to either the old or the new snapshot; it is never absent and never a partial pointer | the pointer PUT is atomic — it either references the old or the new prefix |
| After the flip, before prior-snapshot reclaim | `current` points at the new snapshot; the prior `snapshots/<snapshot-id>/` is an orphan (unreferenced by `current`), cleaned on recovery | pointer references the new prefix; old prefix is an orphan, GC'd |

The invariant in every row: **`current` (or the object pointer) always resolves
to one complete snapshot — never absent, never partial.** Recovery is
idempotent: the startup sweep reclaims any `snapshots/<snapshot-id>/` not
targeted by `current` and any leftover `incoming/` staging dir or staged file
of a single-file write (Section 4.4), and re-running
`abort_snapshot` or the sweep is always safe. The sweep runs at API startup and
then on a periodic loop (`storage_sweep.interval_seconds`, daily by default;
CONFIGURATION.md Section 5.15).

**A pointer the sweep cannot read** (issue #6049). On the object backend, a
pointer that the store answers with a fault (a 5xx), or whose body is not a
pointer (not JSON, not a JSON object, or a `snapshot` that is missing or not a
string), names no live snapshot. The sweep then cannot tell that server's orphans
from its live snapshot, so it logs an ERROR naming the server, keeps every
snapshot of it, and goes on with the next server. One damaged pointer therefore
does not stop the API from starting. The server's `incoming/` leftovers, which
the listing returns before its snapshots, are still reclaimed. A store that
gives no answer at all (a refused connection or a timeout) still ends the pass:
at startup the API then does not start, and the sweep loop logs the failed pass
and runs again at its next interval.

**The snapshot a publish is still filling** (#3893). Until its flip, a publish's
new `snapshots/<snapshot-id>/` is named by no pointer, so it looks like an
orphan. On the object backend that lasts for the whole server-side copy, minutes
for a big world, and then for the wait for the per-server lock and the gates
before the flip; on fs, for the move into `snapshots/` plus one directory fsync.
A sweep that reclaimed it then would let the publish flip onto a partial or
missing snapshot and report success. So every whole-working-set publish (a
snapshot commit, a backup restore, and the first file write to a server that has
never published) registers the new snapshot in memory before its first write
into it, and releases it only after the flip or once the publish has failed. The
registration holds for as long as the publish runs, however long that is.

The sweep decides about each candidate snapshot when it is about to delete it, not
from its listing, and it reads the registration before the pointer. A publish
releases its registration only after its flip, so a candidate found unregistered
has either been flipped already, which the pointer read then shows, or been
abandoned. A pass that overlaps a publish therefore never reclaims the snapshot
being filled, whatever the sweep cadence. A hydrate reader's lease is read the
other way round, after the pointer: it is taken on the live snapshot and outlives
the flip that supersedes it.

The registration is in process, like the `incoming/` staging pin, the hydrate
reader leases and the per-server lock (Section 2), so it assumes the single API
instance Section 1 targets: **one API process per store**. A sweep in a second
process would not see it. The API enforces the rule (issue #3903): at startup,
before it touches the store, it takes an advisory lock in its database and holds
it until it exits, and a second API process on that database refuses to start.
The owner marker ties the store to that database, so this is one API per store,
except for a database cloned from a dump and pointed at the same store, which
the marker cannot tell apart and which is forbidden below. A lock lost with its
session is checked every 10 s, so a second process can start in that window
([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 4, "One API process per
database"). The operator commands take no lock and run alongside the API. A crash takes the process's registrations with it, together with the
publishes they belonged to, so the snapshot an interrupted publish was filling is
an ordinary orphan. The startup sweep reclaims it before the restarted API serves,
when no publish can be in flight.

The post-flip reclaim is best-effort on every backend (#3269). On fs, a fault
reclaiming the prior snapshot is logged and the tree is left to the sweep. On
the object backend, a failure deleting the staging or prior prefix, a store
outage or a refusal such as a 403, is handled the same way (#4817). The object
restore's local archive spool is removed last, and a failure to remove it is
logged too. Either way the publish or restore still returns its result, because
its content is already live.

For the fs / remote-fs backends, the staged tree's file data is fsynced
(`_fsync_tree`) before the flip and the prior snapshot is reclaimed only
after the flip, so `current` never resolves to a tree whose data blocks are
unflushed while the prior copy is already deleted.

The sweep also reclaims the **spool temp files** a crash leaves at a backup
write site — the fs adapter's `.backup.*.tmp` (create / upload) siblings — and,
on the object backend, the **in-progress multipart upload parts** a crash
mid-`put_backup` (or mid-snapshot-member upload) leaves behind. Multipart parts
never list as objects, so the prefix scan cannot
see them; the object sweep lists them via `ListMultipartUploads` and aborts them
via `AbortMultipartUpload`. It lists them under **every top-level prefix the API
uploads to**, not only the ones the `Storage` adapter keys under, because the
resource-pack and plugin-cache stores upload via multipart into the same bucket
(issue #3277). Those prefixes are `communities/` (snapshot members, restore
members, backups, the post-delete `final.tar.gz`), `jars/` (`put_jar`),
`plugin-cache/` and `resource-packs/`. The object adapter's `KeyNamespace` names
them once: every store builds its keys from it and the sweep walks all of it, so
a prefix added there is swept with no further change. Both reclaim paths apply
an **mtime / `Initiated` age threshold** (1 h): a spool or upload younger than
the threshold may belong to a live write still in flight, so it is left alone —
mirroring the `incoming/` lease-guard discipline and keeping the periodic
passes as safe as the startup one (the long-upload caveat is in Section 9.5).

`Initiated` is **optional** in the S3 `ListMultipartUploads` response. An older
SeaweedFS omits it (Section 7.3, **Supported SeaweedFS version**); 4.54 returns
it, for an upload with no parts too (checked 2026-11-28). When it is absent the
adapter age-gates the upload by
its parts instead: `ListParts` returns a per-part `LastModified` (SeaweedFS does
supply this), and the newest part's timestamp stands in for `Initiated` — so a
genuine crash-orphan with parts is still reclaimed on SeaweedFS, not only on real
S3/MinIO. An upload with **zero parts** and no `Initiated` (a crash between
`CreateMultipartUpload` and the first `UploadPart`) has no timestamp to read and
is conservatively treated as just-started, so the sweep never aborts it; that
residual micro-gap holds no part bytes and is left to the operator-side
`weed shell s3.clean.uploads` (Section 7.3 / DEPLOYMENT.md). If the object store
does not support `ListMultipartUploads` at all (build-dependent), the sweep logs
a WARN and continues the rest of the sweep — orphan-part hygiene degrades rather
than failing recovery.

The fs prune's `.final.*.tmp` siblings are not the sweep's: every prune removes
them when it starts, regardless of age. Only a prune writes them, and it holds
the in-process server lock for its whole run, so none can belong to a live
prune.

**Resource-pack orphans** (issue #3277). A stored resource pack whose
`resource_packs` row is gone is never served, since the row is the source of
truth, but the multipart sweep cannot see it either: it is a complete object.
Two use cases can leave one behind. Each orders its two writes so that a
failure between them leaves an unserved blob rather than a row whose blob is
gone:

- `DeleteResourcePack` commits the row's delete before it removes the blob
  (#1962). A store outage on the blob delete is logged, the route answers 204,
  and a repeated DELETE finds no row and never reaches the store.
- `UploadResourcePack` stores the blob before it commits the row (#2458). A
  failed commit leaves the blob with no row, and so does an upload the store
  completed but whose response was lost.

A **resource-pack GC** reclaims them. It is a servers-side use case, not part
of `sweep`, because it reads the pack rows and the `Storage` adapter has no
database. It mirrors the plugin-cache GC:

1. List every blob under `resource-packs/`, with the pack id its key names and
   its store time. A key not shaped `<pack-id>/<filename>` names no pack and is
   left alone.
2. Read the pack rows. The read follows the listing, so a row committed by then
   is seen. A blob whose pack has a row is live.
3. Spare any blob younger than a **1 h safety window**. An upload in flight has
   stored its blob and not yet committed its row, which is exactly an orphan's
   state, told apart only by age. The window covers the whole upload as well as
   the commit, since a store may stamp a multipart object with the time the
   upload began. That rests on throughput, not on a bound: a pack goes up as one
   part, and below about 75 KB/s a 256 MiB pack takes longer than an hour. Such
   an upload is left to the re-read in step 4 and its residual race.
4. Re-read that pack's row immediately before deleting its blobs, and keep them
   if the row is there. This catches a row committed after the read in step 2
   (the plugin-cache GC's #1404 pattern). It narrows the race to the gap between
   the re-read and the delete without closing it. Losing that race would take an
   upload whose commit lands more than the safety window after its blob was
   stored.

It logs every pack it reclaims and skips a pack whose delete fails, as the
JAR-pool GC does (Section 3.2, "Record and failures").

It runs as an API lifespan task on the storage sweep's cadence
(`storage_sweep.interval_seconds`, CONFIGURATION.md Section 5.15). Its first
pass runs after a random delay, uniform between 0 and
min(`storage_sweep.interval_seconds`, 600) seconds from startup (CONFIGURATION.md
Section 5.7). It is gated on the resource pack store
existing, not on the control plane. On fs / remote-fs there is no resource pack
store, so no blob to reclaim, and the GC does not run.

**Row-less backup archives** (issue #4106). A backup writes its archive before
it records its row (Section 3.3), so a crash between the two, a discard whose
delete failed, or an unconfirmed COMMIT that did not apply leaves an archive no
row names. It is never listed, restored or downloaded, and nothing else removes
it while its server lives. The **row-less archive reclaim** does. Like the
resource-pack GC, it is a servers-side use case, not part of `sweep`, because it
reads the backup rows. For each server row:

1. List the server's archives with their store times (`list_backup_entries`). A
   listing that fails ends that server's pass with a WARNING, and the pass goes
   on with the next server.
2. Lock the server's row and read it, then its backup rows. A server whose row
   is gone was deleted since the servers were listed, and is left alone. The
   read follows the listing, so a row committed by then is seen. An archive a
   row names is live and never deleted. A read that fails ends the whole pass
   with a WARNING, since every later server reads the same database. So does a
   failed read of the servers.
3. In the same transaction, record when each archive no row names was first
   seen so, in `rowless_backup_archive` (DATABASE.md Section 8, issue #4171).
   An archive already recorded keeps its time, and the others are recorded
   now. The server's records of every other archive are removed: one a row
   names again, whose grace starts over if it loses the row again, and one
   that is gone, whoever deleted it. A write that fails ends the whole pass
   with a WARNING, as in step 2. Then spare each archive until the grace,
   `storage_sweep.rowless_archive_grace_seconds` (7 days by default,
   CONFIGURATION.md Section 5.15), has passed since it was first seen. The
   record survives a restart, so an archive as old as its backup that loses its
   row, to a false NotFound of the dangling-row repair (Section 7.3) or to a
   database restored to an earlier point, still gets the whole grace. Both
   writers, a create and an upload, hold the server's lifecycle lock from the
   archive write to the row commit, and the reclaim takes the same lock, so a
   writer that holds its lock is never raced.
   The grace covers a writer that lost its lock (DATABASE.md Section 7) and goes
   on writing. So it must be longer than any backup takes to write.
4. For a server with an archive left, take its lifecycle lock and read the
   server's row and its backup rows again under it. A server whose row is gone
   was deleted during the pass and is left alone: `DeleteServer` commits under
   the same lock. Otherwise delete each archive the rows still do not name, each
   after a check that the lock is still held. A server whose lock stays busy past
   the wait budget is skipped until the next pass. A delete that fails, or a lock
   found lost before a delete, ends that server's pass with a WARNING, and the
   pass goes on with the next server. A re-read that fails ends the whole pass
   with a WARNING, as in step 2. A database failure in the lock's own acquire
   is not caught: it propagates to the caller, which logs it at ERROR.

Then the servers whose row is gone (issue #4165). `DeleteServer` keeps one of
their archives on purpose, and its kept-archive record names it (Section 2.1).
An archive that lands there after the delete, from a backup that lost its lock,
has no row and is not the kept one.

5. List every server the store holds, with its record (`list_stored_servers`).
   The servers' rows were read before this listing, so a server with no row then
   had its delete committed, and the record read here is the last one that
   delete wrote. A listing that fails ends this part of the pass with a WARNING.
6. Skip each server that has a row. Skip, with an INFO line, each server with no
   row and no record that reads: one deleted before the record existed.
7. For each other server, list its archives and delete each one the record does
   not name, once its store time is older than the grace. `DeleteServer`
   deletes every other archive before it commits, so such an archive was
   written after the delete, by a backup that lost its lock: it never had a row
   to lose, and its store time is its whole age. The grace covers that writer
   going on writing, and a store that stamps a multipart object with the time
   its upload began. The age is taken
   from a clock read before the servers' rows, so an archive past the grace was
   written before them, and never belongs to a server created since. No
   lifecycle lock is taken: the writers that hold it read the row first, and
   `DeleteServer` writes nothing after its commit. A listing or a delete that fails ends that server's
   pass with a WARNING, and the pass goes on with the next server.
   `final.tar.gz` and the record are not archives, and are never deleted.

Each reclaimed archive is logged at INFO with its server, its ref and its age:
for a live server's, the time since it was first seen with no row.
The pass asks the owner marker first, as every GC does (below), and a refusal
stops it before it lists anything. It runs once at API startup, after the
startup sweep, and after each pass of the storage sweep loop
(`storage_sweep.interval_seconds`). A failure at startup is logged and the API
still starts.

**Store ownership** (issue #3870). A store (a bucket, or an fs root) must belong
to exactly one database. The JAR-pool, plugin-cache and resource-pack GCs and the
row-less archive reclaim delete what no row of *this* database names, and the
sweep deletes staging and multipart
uploads that no lease in *this* process holds. Pointed at a store that another
database also uses, they would delete that database's live objects. Examples are
a probe or dev stack that copied the live object-store settings, and two
deployments sharing one bucket. For a resource pack, the deleted object is the
only copy of a user upload.

So the store records which database owns it. Each database holds an
installation id, minted once by migration and never changed (DATABASE.md
Section 1.1). The **owner marker** is `mcsd-owner.json`: an object at the bucket
root on the object backend, or a file at `<root>/` on fs and remote-fs. It holds
`{"installation_id": ..., "created_at": ...}` and sits outside every namespace
a GC or sweep lists. At startup, before the startup sweep, the API claims its
store:

- **No marker, and this database has had a marked store:** the API does not
  claim the store, empty or not. The database records the first time its store
  carried its marker (`installation.store_marked_at`, DATABASE.md Section 1.1):
  when this claim finds or writes a marker naming its installation, or when the
  claim command writes one. A store without a marker is then not the store the
  database had, and may stand in for one that is away: an fs root whose mount is
  absent, or a wrong path or bucket. Such a store is empty, or holds what was
  uploaded while the store was away, under ids that are rows of this database, so
  the sample below would claim it, and every check against the store that is
  missing would then pass. The API logs one ERROR that names the store, says to
  bring the store back and restart, and names the claim command below. Every
  destructive pass and every server delete refuses as unclaimed. Only the claim
  command claims the store.
- **No marker, and this database has never had a marked store** (a fresh
  database, or one upgraded from a version before the record, before its first
  start that finds its own marker): the API writes one naming its installation
  only on evidence
  that the store is this database's (issue #3886). Claiming another database's
  store would make every one of its objects an orphan. The evidence comes from a
  sample of the namespaces a GC or sweep lists, and the store is claimed if:
  - **the store is empty.** No namespace holds an object, so a fresh deployment
    claims its new store. An in-progress multipart upload is not an object: a
    store holding only uploads in flight counts as empty, and once it is claimed,
    the sweep aborts them when they are an hour old.
  - **the ids in its keys are rows of this database.** A key under
    `communities/<id>/` names a community, and one under `resource-packs/<id>/`
    a resource pack. The API samples up to three distinct ids of each, the lowest
    first, and claims the store only if every one is a `community` or
    `resource_packs` row. A key whose segment is not an id refuses too. An
    existing deployment therefore claims its store at the first start after the
    upgrade, and a probe database with communities of its own does not claim the
    live store.
  - **it holds only content-addressed objects, and this database names stored
    objects.** `jars/` and `plugin-cache/` name content, not rows, so there is no
    id to match. The API then claims the store if this database has a `server` or
    a `resource_packs` row; every other row that names a stored object (a backup,
    a plugin, a pooled JAR) hangs off a server. A fresh database does not claim
    it.

  Each namespace is classified as one of these two kinds. A namespace added to
  the object store's `KeyNamespace` refuses the claim, when it holds an object,
  until it is classified.

  On the object store, the sample is one listing per id, and one per content
  namespace only when no id was found. Each listing reads the store's default
  page size until it finds a key, and follows a page that is truncated but holds
  none. It lists keys, not common prefixes: SeaweedFS keeps the directories of
  deleted keys and reports an emptied one as a common prefix. A one-key listing
  is not enough on an older SeaweedFS, which misses keys behind emptied
  directories (Section 7.3, **Supported SeaweedFS version**). On fs, the sample is up to three entries each of `communities/` and
  `jars/`; there are no resource packs on fs, and a directory left empty by
  deletes counts, which errs on the side of refusing.

  The write is conditional, so when two APIs start together on an unmarked store,
  exactly one claims it. On the object store it is a PUT with `If-None-Match: *`,
  which SeaweedFS honors. On fs, a fully written temporary file is hard-linked
  into place. A store that rejects the conditional PUT gets a plain PUT; the
  marker is then read back, and the read before each pass catches a lost race.

  Without that evidence the API does not claim the store. It logs one ERROR that
  names the store, the ids or the rule that failed and the claim command below,
  and every destructive pass refuses as unclaimed.
- **A marker naming this installation:** the store is this database's. The
  database records that it has had a marked store, if it had not yet.
- **A marker naming another installation, or none it can read:** the store is
  not this database's. The API logs an ERROR at startup and keeps the marker.

The database's record is read only at startup and only when the store has no
marker, and the sample and the database's answers are taken only when the record
is not set. The claim reads and writes the database and the store, so the API
fails to start if either is unreachable.

**The claim command.** An operator claims a store the API left unclaimed with

```sh
docker compose exec api python -m mc_server_dashboard_api.store_claim_cli
```

(`cd api && uv run python -m mc_server_dashboard_api.store_claim_cli` outside
compose; it reads the same `MCD_API_*` settings as the API). It writes the marker
naming this database's installation, whatever the store holds, so run it only
for the database that owns the store: the API's GCs then reclaim every object in
it that no row of this database names. Once it has claimed the store, it records
that this database has had a marked store. It refuses when a marker already exists,
whichever installation it names, and it deletes nothing. On a store without
conditional writes it reads the marker back and reports it when another
claimant's write landed last. It exits 0 when it claimed the store, 1 when it
refused, and 2, with one line, when the configuration, the database or the store
failed. Restart the API afterwards: an API that left the store unclaimed at
startup claims it only at its next start. A legitimate deployment needs the
command once when the sample does not show its store to be its own: its store
still holds the objects of a deleted community (the `final.tar.gz` of its
servers), or a resource pack that has no row. A pack has no row when its upload
completed while the response was lost, or when it was deleted and the
resource-pack GC has not reclaimed it yet; that GC does not run while the store
is unclaimed. The third case is a database with no server and no resource pack
while the store still holds pooled JARs. A database that has had a marked store
needs it whenever its store has no marker: after a deliberate move to another
store or backend, or when the store was lost for good. When the API refused a
store for that reason, check first that the configured store is the right one,
with its mount present and the right path or bucket. Run on a stand-in for a
store that is away, the command makes the stand-in the store every check passes
on, and server deletes and the dangling-row repair then take the missing store's
files for gone.

Before **every** pass, each destructive GC and sweep reads the marker again. It
runs only if the marker names this installation. This covers the storage sweep
(at startup and on its loop, both backends), the JAR-pool GC (its loop, and
`POST /versions/jar-pool/gc`, which answers `409 store_not_owned` with the
reason as `detail`), the plugin-cache GC, the resource-pack GC and the row-less
archive reclaim (at startup and on the sweep loop). A refused pass
deletes nothing and logs an ERROR on every pass, naming the marker and both
installation ids. Everything
else continues: serving, uploads, publishes, backups, and restores that find
their archive. A server delete, and a restore that finds no archive, refuse with
503 (Section 7.3). Readiness (`/readyz`) is
not affected either, because the data path still works; a refused pass only
stops reclaiming space and orphaned staging, which the ERROR reports. A marker
removed while the API runs is written again only by the claim command: the API
claimed the store at startup, so its database has had a marked store, and a
restart does not claim it. The passes refuse until a marker names this
installation again; an API that claimed the store at startup then resumes at its
next pass. An API that left the store unclaimed at startup keeps refusing until
it restarts. The backup retention prune does not diff the store against the
database and is not gated: it removes the archives of rows this database holds,
by their ids.

The API reads its installation id once, at startup, and compares every pass
against that. **Stop the API before replacing its database**: an API left running
while its database is swapped for another (a restore, a clone, another
installation's) keeps the old id, still matches the marker, and runs its GCs
against the new rows.

Cases the marker does not cover:

- **A database restored to an earlier point** keeps its installation id, so its
  GCs run. Objects the store gained after the restore point have no row in the
  restored database, backup archives included. The JAR-pool, plugin-cache and
  resource-pack GCs spare only the newest of them, those stored less than 1 h
  before the pass. The re-read before each delete only catches a row committed
  meanwhile, so a pass reclaims every such object stored longer before it runs
  than its window. The row-less archive reclaim keeps each backup archive of a
  live server for its grace (7 days by default) from the first pass after the
  restore, which is the first to see it with no row (issue #4171). Restore the
  store from the same point, or copy out what it gained since, before the
  restored database's API starts.
- **A database cloned from a dump** keeps the installation id too, so two
  databases now carry the same one. An API on the clone (a probe or staging
  stack seeded from a live dump) matches the live store's marker, and its GCs
  run against the live objects with rows that are stale or diverging. A clone
  must therefore never be pointed at the live store. A dump taken before
  `0045_installation` is the opposite case: upgrading it mints a new id, which
  the existing marker does not name, so its passes refuse until the reset below.
- **The claim of an unmarked store rests on a sample**, for a database that has
  never had a marked store: a fresh one, or one upgraded from a version before
  the marker or before the record, at its first start. The API sees up to three
  communities and three resource packs
  (issue #3886), not every object. A stack with a database of its own claims
  another database's unmarked store when every id the claim samples is one of
  its own: its uploads to that store sort lowest and fill the sample, or the
  store holds only JARs and plugin blobs and its database has a server or a
  resource pack. A clone carries the live ids, so it matches them, unless it also
  carries the live database's record of a marked store, which stops its start
  from claiming any unmarked store. The API that
  claims becomes the owner: its startup sweep runs at once, and its GCs run on
  their intervals against every object its database does not name, which on a
  live store is the live data. The live API's passes refuse, but that does not
  protect the live objects. A probe stack must therefore never point at a live
  store.
- **The owner is not the only writer.** The marker stops a foreign API's GCs, not
  its writes, and not the owner's GCs: the owner reclaims a foreign API's uploads
  as orphans.
- **The store is away at the first start after the upgrade that brought the
  record.** The record is written at the first start that finds the
  installation's own marker. An upgraded database whose store is away at that
  start, as behind an absent mount, has no record yet, so its API claims an empty
  stand-in, or one holding only uploads of its own communities, and every check
  then passes against the stand-in.

To hand a store to another database, or to settle a refusal: stop every other
API that uses the store, but keep the API whose database should own it running,
since `docker compose exec` runs the claim command in its container. Start it if
it is stopped: it serves while it refuses the store. Delete `mcsd-owner.json`,
run the claim command above, and restart that API. Its next passes reclaim
everything in the store that its database does not name. A start alone, without
the claim command, claims the store only for a database that has never had a
marked store, and only if the sample shows the store to be its own. A downgrade of
migration `0045_installation` followed by an upgrade mints a new installation
id, which the marker no longer names, and so does upgrading a dump taken before
it; the passes then refuse until this reset.

### 4.4 Single-file writes

`write_file` (Section 3.4) also publishes atomically, at file granularity. On
fs / remote-fs it writes a file staged under the server's `incoming/`, fsyncs
it, atomically renames it over the target, then fsyncs the target's directory.
On object, for a server with a live prefix, it uploads the new object over the
target's key under that prefix, in one PUT or, for a longer file, a multipart
upload, either of which the store completes whole at once; that upload publishes
it, and the pointer is then written back unchanged. A server that has never
published gets a first prefix holding only that file, published by the pointer
flip (Section 4.2). This keeps a concurrent `read_file` from ever seeing a
torn file, and a listing from ever showing the write's bytes under a name other
than the target's. Capturing the prior version into `versions/` (Section 5) happens **before** the overwrite,
so a crash mid-write leaves both the old `current/` content and the retained
version consistent.

**A write's staged bytes stay out of the working set** (issue #3989). On fs
the new content is written to `incoming/write-<id>` under the server's root,
outside `current/`. Before it stages anything, the write creates in
`current/` the target's parent directories that do not exist yet; after
that, only the rename puts a name in the working set: the target's. So a
listing, an export, a folder download or a backup taken during a write sees
those new parent directories, empty, and the target's old content or its new
one, and never a staged file. A hydrate takes its lease under the per-server
lock, which the write holds (issue #1954), so it waits for the write to end
and holds what the write left. A write that fails removes its staged file. A
process that dies between the file's creation and the rename leaves it in
`incoming/`, and the sweep reclaims it like any staging leftover (Section
4.3): at the next startup before the API serves, and on each periodic pass.
The parent directories that a failed or killed write created stay in
`current/`, empty. The Files API deletes each of them except the server
type's content directory itself (`plugins/` on Paper, `mods/` on Fabric,
Forge and NeoForge; vanilla has none): it refuses to delete or rename that directory
(`409 content_dir_protected`). Nothing needs to remove it: the server's
plugins or mods go there. A live write's staged file is pinned by the same
in-process lease as a transfer's staging directory, so a pass that overlaps
the write leaves it alone. `incoming/` and the live snapshot are on one
filesystem, since every snapshot is renamed out of `incoming/` (Section
4.2), so the rename never crosses a mount. `incoming/` is not fsynced after
the rename: a staged name that a host crash brings back is reclaimed like
any other. A store written before this change can still hold a `.` + 8
characters + `.tmp` file in `current/` that an earlier crash left, or that a
hydrate or an import carried. It is an ordinary file, and the Files API
deletes it.

Like a `commit_snapshot` or `restore_backup`, an authoritative file edit replaces
the published world, so **every authoritative `current/` mutation bumps the
working-set generation** (`write_file`, `delete_file`, `delete_dir`, `make_dir`,
`rename_file`, `rename_dir`,
`rollback_file`) and stamps the **`api-edit` sentinel** as the publisher
(Section 3.1). Otherwise a same-Worker scratch with `held == store` would skip the
post-edit hydrate on the next start and boot the PRE-edit world, and a
snapshot from that scratch — the same Worker, `base == current` — would
pass the publish-time guard (Section 8) and clobber the edit. The bump has the
commit refuse an upload already in flight, and the sentinel makes a later one
a different-publisher publish whose base now lags, so the guard refuses it. The
guard still lets that publish through from the server's assigned Worker (the
#1703 exemption, Section 8), so the application makes no such edit while a stop
holds the server for its final snapshot: every authoritative edit and restore
is refused until the release (`409 server_assigned`, issue #3998), however long
a refused final snapshot holds it (issue #3697). The bump
is uniform across all seven ops for a simple invariant: even `make_dir` (which only
creates an empty directory — a real one on `fs`, a zero-byte `.dir` marker on
object backends) bumps, so the staleness reasoning never special-cases
which edit "really" changed the world.

**The bump comes first** (issue #3279). Every edit writes the marker once its
refusals have passed and before it changes `current/`. So a failure after the
bump may leave the edit applied, in part or in whole, and then at the advanced
generation, which the Worker that held the old one hydrates. A failure before
the mutation leaves only the generation advanced: holders hydrate the same
world again. A caller above the Port must not read a failed edit as "nothing
happened" (the servers `FileStore` port). The bump matters most to a caller
that writes only when the file does not already say what it needs, such as a
start's owed player files or a game-port change: its repeat writes nothing, so
only the failed attempt's bump tells the Worker. Every file route answers an
outage `503 storage_unavailable`, because a repeat converges (#3317). A
repeated write, upload, make-dir or rollback finishes the edit; the version a
rollback restores is still there, as a failed edit prunes no version (Section
5, issue #4475), unless it is a failed edit's version that the file already
equals (Section 5). A repeated delete or rename finishes it too, or answers what
stands: a `404` once the source is gone, a `409 destination_exists` while both
names stand. A plugin change reads
the working set back: one whose jar's change landed keeps its row and answers
as on success (#4231), and one that did not is taken back. A plugin removal
deletes its jar before its row and reads the delete back the same way, and a
delete that landed finishes the removal. Otherwise a plugin route answers an
outage `503 storage_unavailable` (#3317). The exception is an enable, a disable
or a side change whose check of the name the jar goes to meets the outage: it
checks that name again, and an entry in the jar's way answers
`409 destination_exists` (#4699). A plugin change other than a removal also
reads the working set back when the store answers a 403 `AccessDenied` or
another 4xx, as a rename can stop after its copy there too, and answers that
error as a `500` when its change did not land (#4817).
A refusal does not bump. The object backend makes its checks before the bump.
On fs, a directory at a `rename_file` destination, any entry at a `rename_dir`
destination and a file in the way of `make_dir` are probed before it rather than
left to the kernel's answer at the mutation. The parent
directories a write or a rename creates on fs come before the bump, so a failed
bump can leave them, empty, at the old generation.

A single-file `write_file` and a whole-working-set publish/restore are never
issued concurrently for the same server: they are serialized at the application
layer per the state-branching policy (REQUIREMENTS.md Section 6.9, Section 9
decision 3: Storage file edits happen only on a stopped server that no Worker
holds any more, while publish happens for a running server's snapshot, for a
stop's final snapshot before that release, or during restore, which requires the
same). The Storage adapter arbitrates them as well: both take the per-server
lock, and a commit given `expected_base`, as the data plane always gives it, is
refused with `StaleGenerationError` when an edit's bump landed during the
upload (Section 2, generation marker; Section 3.1).

**Accepted gap: multi-member edits are not crash-atomic.**
Single-file mutations (`write_file`, `delete_file`) are atomic at file
granularity (a staged rename on fs, single-object PUT on object), but
multi-member edits span several non-atomic steps after the generation bump:

- **fs `delete_dir`:** `shutil.rmtree` — per-member unlinks.
- **fs `rename_dir` / `rename_file`:** a single `rename(2)` — **atomic**.
- **object `delete_dir`:** a per-object `delete_object` loop.
- **object `rename_dir` / `rename_file`:** per-object `copy_object` +
  `delete_object` loops.
- **object `delete_file`:** the version-capture step is a single-object PUT
  (atomic), but the content `delete_object` is a separate step.

A crash mid-loop leaves `current/` partially mutated at the advanced generation.
Because the missing-region gate (Section 4.5) runs only at publish time, a
partially-deleted world hydrates silently on the next start — the gate does not
re-check `current/` on hydrate.

**Why not stage-then-flip:** routing these edits through the staging-then-publish
path (Section 4.1) would turn every directory delete/rename into a
full-working-set republish (copy the entire `current/` minus the deleted subtree
into a fresh snapshot, then flip the pointer), adding multi-minute latency on
large worlds for a narrow window (requires a crash during a manual at-rest file
op on a stopped server).

**Recovery:** the operator sees the request fail. Re-running the same edit
converges (the generation bumps again, then the remaining members are
deleted/renamed),
or a backup restore (Section 3.3) replaces the torn `current/` wholesale. A
torn object `rename_dir` is the exception to the re-run: its destination
already holds keys, so the re-run is refused (issue #3030), and what is left
of it is finished by hand or by the restore.

### 4.5 Recovering from a refused `working_set_incomplete` publish

When the missing-region gate refuses a snapshot publish, the Worker's `POST
…/snapshot` returns `422 working_set_incomplete` and **`current/` keeps the prior
good snapshot** — the corruption is contained, and the store loses nothing. The 422 body (and
the matching API log line) carries `affected_count`, a bounded `directories` list
of `{directory, missing[]}` naming the lost `.mca` files per region dir, and
`truncated` (true when the list was capped — treat it as a sample, not the
exhaustive set). Each path and name is escaped as the Files tab lists it
(Section 7.3, issue #4586): a byte that is not UTF-8 as DEL and two hex digits,
a DEL as DEL `7f`, so a name that is not UTF-8 is still named. The refusal
repeats on every republish until the mismatch is resolved, because the staged
set is still missing regions the prior `current/` has.

Only the Worker reads that answer, so the data plane also records the refusal
on the server, with the same body (`working_set_condition` and
`working_set_missing_regions`, [`DATABASE.md`](DATABASE.md) Section 7; issue
#900). The server read and the status frames carry it as `working_set_condition:
{reason, affected_count, directories: [{directory, missing}], truncated}`, and
the server's page shows it, with the names and the recovery below, to every
reader ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.4). The same refusal
again writes nothing. The next publish that commits clears it; a restore or an
at-rest edit does not, so after the recovery the page shows the refusal until
the next snapshot publishes.

Two publishes of one server can overlap, and the one decided first can reach
its write last. The server then keeps the condition of the publish the store
decided later under the per-server lock, judged by the generation each was
decided at (issue #4639). A commit is later than a refusal judged at a lower
generation than the one it made, and earlier than a refusal judged at that
generation. Of two refusals at one generation, the later write wins, whichever
was decided first. The data plane's `422 working_set_corrupt` (Section 8) is
decided before the lock, so it is placed by the store generation the publish
read before its upload: a commit that moved the store past that generation
supersedes it, even when the check finished after that commit. Had that body
been clean, it would have been refused as stale. The API keeps this order in
process, as it does the lock (Section 4.3). The Worker's own refusal before it
packs (Section 8) is recorded outside this order.

The gate fires when a staged set dropped **some-but-not-all** region files of a
dimension that still exists — Minecraft would silently regenerate the missing
chunks as fresh empty terrain, so the gate fail-closes rather than publish a
silently-holed world. Only a snapshot publish is gated: a backup restore is an
operator-chosen rollback to a complete set, which legitimately holds fewer
regions than the world it replaces, so it skips the gate on both backends
(Section 3.3 `restore_backup` row). There are two legitimate causes and one
corruption cause:

- **Intentional world shrink (delete a whole dimension).** Deleting *all* region
  files of a dir is a full-dimension delete and is **allowed** — only a partial
  loss is refused. So the documented override for an intentional shrink is to
  delete the *whole* dimension dir, not a subset of its regions.
- **Intentional removal of specific regions.** If the operator genuinely wants
  `current/` to drop those regions, delete the listed names from
  `current/` itself via the at-rest file API (`delete_file` /
  `DELETE …?path=…`, Section 3.4) with the server **stopped**. On the next
  start the Worker re-hydrates from the reconciled `current/` (the generation
  bump from any authoritative edit — `api-edit` sentinel — makes `held < store`,
  forcing a fresh hydrate) and subsequent snapshots publish cleanly against the
  trimmed world. That hydrate replaces the play the Worker held since the last
  good snapshot (below).
- **Corruption (a crash truncated/dropped regions during save).** This is the
  signature the gate exists to catch. Recover the lost regions — restore a backup
  (Section 3.3, which bypasses this gate by design — a backup is a complete set)
  or let the Worker repack a healthy scratch — rather than deleting them from
  `current/`.

The recovery procedure is therefore: **stop the server → reconcile `current/`
(delete the listed names at-rest for an intended removal, or restore a backup for
corruption) → the next start re-hydrates the reconciled `current/`** (a
`restore_backup` — and any authoritative file-API edit — bumps the working-set
generation, so the Worker always sees `held < store` on the next start and
re-hydrates rather than reusing a stale scratch; see Section 3.3 `restore_backup`
row). Subsequent snapshots then publish cleanly against the reconciled world.

**Either way, the play since the last good snapshot is lost** unless you copy
it first. It exists only in the Worker's scratch, `<worker.scratch_dir>/<id>`,
which the stop's refused final snapshot left in place. The edit or the restore
moves the store past it, so the next start runs the store's copy. On that
Worker its hydrate sets the scratch aside at `.displaced-<id>`, only while that
slot is free, and the first snapshot that publishes from that Worker afterwards
deletes it (Section 4.6). The server's page says so: "The next start then loads
the saved copy, so changes since the last successful snapshot are lost." To
keep the play, copy `<worker.scratch_dir>/<id>` off the Worker before the next
start. Section 4.6, operator recovery procedure, step 3, brings a copied working
set back as a backup.

### 4.6 Worker `.displaced-<id>` trees: lifecycle, operator recovery, and cleanup

#### What creates a `.displaced-<id>` tree

When a server's final stop snapshot **definitively fails** — refused by the
integrity gate (Section 8), refused by the missing-region gate (Section 4.5), or
otherwise non-transiently rejected — the Worker retains its scratch dir so the
only copy of the world survives. Not every next start touches it. A start
assigned to that Worker skips the hydrate and runs those files in place while
the store has not moved past the generation the Worker holds, or has moved past
it only by that Worker's own publish whose answer was lost, while the Worker has
not registered again since ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1),
and an unpinned start prefers that Worker when the server's
`final_snapshot_failure` names it and a start there would skip the hydrate
(REQUIREMENTS.md FR-WRK-3, issue #6268). A start placed on another Worker
hydrates there and leaves the scratch where it is. The scratch is displaced
only by a hydrate **on that Worker**, such as a
start there after a store write since the failure (an at-rest edit, a restore,
or the owed player-group files a start writes before it places), or the
reconciler's placement there of a server that should be running, which always
hydrates. That hydrate (`HydrateTrigger`) does not overwrite the scratch dir
with the authoritative snapshot; it **renames it aside**: the old scratch
`<scratch>/<id>` is moved to `<scratch>/.displaced-<id>`
before the new working set is unpacked in its place. The displaced tree is the
retained-for-recovery copy of the world as it stood before the failed final
snapshot. A set whose region check finds a corrupt region file is the exception: the
hydrate refuses it and leaves it in place (Section 4.7).

**Location on the Worker.** `<worker.scratch_dir>/.displaced-<server-id>` — a
dot-prefixed sibling of the server's normal scratch dir. Only one displaced tree
exists per server at any time; a hydrate that finds the slot already occupied **keeps
the existing tree** and discards the working set it just displaced (oldest-wins,
below).

**Which copy wins: oldest-wins.** A hydrate that displaces a live working set
while a `.displaced-<id>` is already present must choose between two trees, and
**neither is guaranteed to be in the store**: a surviving `.displaced-<id>` almost always
means that tree was never published *from this Worker* (any snapshot succeeding here calls
`sweepDisplaced`), and the live set may itself be torn or simply un-snapshotted. The
Worker retains the **first-displaced** tree and drops the newer one.

The "almost" covers a class, not a single case: a snapshot whose **sweep did not remove
the tree**. Three deliberate routes reach it, each described in full under "when it
declines", below:

- the running-id branch declines before the sweep starts, because the working directory is
  no longer provably the one that snapshot packed (issue #2291);
- the sweep renames the tree out of the slot, re-checks that same identity, finds the
  working directory replaced and **puts the tree back** (issue #3118);
- another sweep for the same id already holds that id's slot claim, so this one declines
  **without renaming** (issue #3118).

A survivor from any of the three may hold a published prefix plus the delta since that
pack — which is why oldest-wins keeps it rather than reading a successful snapshot as
proof the tree is redundant.

Note the scope: `sweepDisplaced` only walks *this* Worker's scratch dir, so a snapshot
that succeeded for the same server on **another** Worker (an A→B→A re-placement) does not
reclaim this tree. A retained tree can therefore be arbitrarily old even while the server
snapshotted successfully elsewhere — what remains true is that a success on B publishes
B's working set, never this tree.

A torn `<scratch>/<id>` does not reach this choice: a hydrate refuses a set that
carries a torn verdict, or that its own region check finds torn, before it displaces
anything, so the set stays where it is for an operator (Section 4.7). The cost of
oldest-wins is real when the newer tree is fine: the discarded set is the store
copy **plus everything Minecraft wrote since**, none of which was published either, so it
can be strictly newer than the tree retained. (Concretely: a server whose snapshots keep
being refused by the integrity gate runs for days, an operator's `restore_backup` bumps
the store generation so the skip gate stops skipping, and the resulting hydrate discards
those days.) Because that loss is otherwise invisible, the Worker emits a `WARN` naming
**both** paths at the moment it decides:

```
WARN  hydrate: an older displaced recovery tree already exists; keeping it and discarding the working set this hydrate replaces (oldest-wins, issue #2278; see STORAGE.md Section 4.6)  server_id=<id>  retained=<scratch>/.displaced-<id>  retained_mtime=<ts>  discarded=<scratch>/<id>
```

Treat that line as an operator signal: the retained tree is the one to recover from, and
the discarded one is gone once the hydrate's swap-in succeeds — unless a concurrent sweep
emptied the slot first, in which case the hydrate keeps the set in the slot and says so in
an `INFO` line ("when it declines", below). "Occupied" means the slot
holds an actual working set — at least one entry that is not Worker-private generation
state. A regular file, a symlink, an empty directory, or a directory holding only
`.mcsd_generation` (or a crashed write's `.mcsd_generation-XXXX` temp sibling) is cleared
and the ordinary displace path runs, so world-less junk in the slot can never shadow a
real world. That is the same "holds a working set" test the held-server scan applies.

The policy is deliberately **not** health-aware — the Worker does not fsck both trees to
pick the better one, because that makes the rule unpredictable under partial failures.
The hydrate's region check of the live set (Section 4.7) only refuses a torn set; it
never weighs the two trees.

**Lifecycle.** The displaced tree is **never GC'd automatically on server delete**
— it is the last surviving copy of the world exactly when it is most needed. It is
reclaimed only when a subsequent snapshot **succeeds** for the same server id
(`sweepDisplaced`, called from both the running-id and stopped-id
snapshot-success branches — the running-id branch reclaims only while the working
directory is still the tree it packed, and either branch declines while another sweep for
the id holds that id's slot claim, "when it declines" below). **That success does
not prove the store holds the displaced world.** After the hydrate that displaced
the tree, the server runs the store's world, which is older when the failed final
snapshot held play the store never got, and its snapshot publishes that. The sweep
compares nothing, so it can delete the only copy of that play. The first snapshot
that publishes from this Worker after that start does it: a backup of the running
server, its stop's final snapshot, or a periodic one, which comes by default within
an hour (`snapshot.default_interval_seconds`, or the server's own interval).
To keep the world, copy `<scratch>/<id>` off the Worker **before** starting a server
whose final snapshot failed. Once a start has displaced it, it is at
`.displaced-<id>` only if the slot was free (oldest-wins, above), and only until
that snapshot. The sweep first **renames** the tree out of the slot, to
`<scratch>/.sweeping-<id>-<nonce>`, and only then removes it. Removing it in place would
take seconds for a world-sized tree, and a hydrate landing inside that traversal would
read the half-deleted tree as an occupied slot, keep it under oldest-wins and drop the live
set it displaced. The rename empties the slot atomically, so a hydrate finds either the whole
tree or nothing. A `.sweeping-<id>-*` directory is garbage by the time the next boot reads
it — either the sweep had decided to delete it and did not finish, or it withdrew that
decision and had nowhere to put the tree back. The cases where such a tree was still worth
something, and why none of them can be told apart at boot, are under "when it declines",
below. If the Worker crashed or the
removal failed, the tree stays under that name until the next Worker boot, which removes
every `.sweeping-*` tree — and, by the sibling pass beside it, every `.hydrate-*` tree —
before it scans the held servers. Both passes run only when that boot's **container orphan
sweep succeeded**: a boot that cannot prove no container is still running leaves the trees
alone, because an unswept orphan may still be writing into one (below). The
post-final-snapshot scratch GC removes `<scratch>/<id>` the same way, renamed to a
`.sweeping-<id>-<nonce>` name first, so a removal it does not finish leaves nothing listed
as held for a repeated final snapshot to publish (CONTROL_PLANE.md Section 4.1). That tree
is garbage too, since the final snapshot published it, and the same boot pass removes it.
A server deleted after a failed final
snapshot never snapshots again and its displaced tree therefore **persists on the
Worker indefinitely** — bounded to one working-set worth of disk per deleted
server. Note: the deleted-server scratch reclaim (`ReclaimDeletedScratches`)
intentionally does **not** reclaim `.displaced-<id>` trees — only the scratch dir
and `.hydrate-<id>-*` leftovers.

A `.hydrate-<id>-*` tree is the opposite case, and its lifecycle differs accordingly: it
is either the temp tree a hydrate unpacks the store copy into or the working set
oldest-wins elected to **drop**, never the copy worth keeping (a hydrate parks that
directly at `.displaced-<id>` for exactly this reason), so every sweep deletes one
unconditionally. Three do it per id — the next hydrate for that server, the
post-final-snapshot scratch GC and the deleted-server reclaim — and each of the last two
sweeps the leftovers **before** removing `<scratch>/<id>`, because that directory is what
keeps the id in `held_servers` and therefore what makes any later per-id pass reachable at
all. For an id that never comes back (deleted, or re-placed onto another Worker) none of
the three runs again, so the Worker also removes every `.hydrate-*` tree at boot, in the
same pass position as the `.sweeping-*` reclaim above: after the container orphan sweep,
before the held-server scan.

Both boot passes are **gated on that sweep having succeeded**. They delete world-sized
trees outright, on the premise that no container is still writing into one, and only that
sweep establishes it. So a boot whose sweep failed logs a `WARN` and defers both reclaims;
the trees wait for a boot whose sweep succeeds. A sweep that failed at an earlier boot can
leave an orphan container running with `<scratch>/<id>` bind-mounted, and nothing
re-adopts containers, so the Worker tracks no instance of it. A hydrate for that id does
not park that live tree aside while the orphan runs: it first asks the container driver,
which lists the server's containers by their server-id label, and the hydrate is refused
`UNAVAILABLE` while one of them stays listed as live or the daemon cannot list them
(ARCHITECTURE.md Section 5.2). The sweep itself stays
**non-fatal** on purpose — a transient Docker socket failure must not stop the Worker from
serving every other server — which is exactly why the reclaims check it rather than assume
it. The same signal gates one more boot step, for the same reason applied to reading rather
than deleting: the held-server scan advertises the recorded generations **unjudged** (and
writes no torn verdict) when the sweep did not succeed, because its region fsck would
otherwise read a live orphan's world mid-write, and the verdict that follows would block a
live server (CONTROL_PLANE.md Section 4.1).

**Scratch capacity.** One hydrate that displaces a live working set peaks at **three
world-sized copies of that server**: the unpacked temp tree, the retained
`.displaced-<id>` (left untouched), and the live set parked aside until the swap-in
succeeds. The retained displaced tree is one of the three, not a fourth term.
Hydrates for distinct servers can be at that peak simultaneously — the Worker runs up to
`maxConcurrentLanes` (4) command lanes concurrently — so budget `worker.scratch_dir` as
**3× the largest world × the number of overlapping hydrates** (4 in the worst case), plus
one world-sized copy per retained `.displaced-<id>` belonging to a server that is *not*
currently hydrating, plus the ordinary scratch dirs of the servers this Worker holds.
Running out of space is not data loss: the unpack, the generation-marker write and the
fsync all complete before the first rename, so an `ENOSPC` fails the hydrate with the live
working set (and any existing displaced tree) untouched and the transfer is simply
retried.

**An unreadable slot blocks hydrates for that server until it is cleared.** Because the
slot decides which world survives, a hydrate that cannot *read* `.displaced-<id>` (a
permission problem on the directory, a descriptor exhaustion, an I/O error) fails rather
than guessing: guessing "occupied" would discard the live working set, and guessing "junk"
would delete a recovery tree. The failed hydrate deletes and discards nothing — the live
set stays at `<scratch>/<id>` and the slot is left byte-identical — and it surfaces the
same way an `ENOSPC` hydrate does (`transfer_failed`). Unlike `ENOSPC`, though, it does
**not** clear on retry: every subsequent hydrate for that server hits the same slot and
fails the same way, so the server cannot start until an operator intervenes. If a server
persistently fails to hydrate with a permission/IO error, inspect
`<worker.scratch_dir>/.displaced-<id>`: recover it if it holds a world (procedure below),
then fix its permissions or remove it.

**Boot detection.** At Worker boot, after the held-server scan,
`WarnOrphanDisplacedTrees` logs a `WARN` for each `.displaced-<id>` tree whose
server id is **not** in the held-server set. It skips a `.displaced-*` directory whose
suffix is not a canonical server id (CONTROL_PLANE.md Section 5): the Worker never
creates one, so it is not a recovery tree. The tree it names is the
**first-retained** branch, which can be frozen at a displacement much older than the last
world this Worker held — read its mtime, not its existence, when judging how current it
is. A tree is "assigned" (not logged) if
the same id also has a live scratch in the held set; it will be GC'd on the next
successful snapshot. Note: a held-but-idle server that never snapshots again retains
its displaced tree silently and indefinitely — this is INTENDED (the tree is the
recovery copy; reclaiming it requires a successful snapshot). The manual-cleanup
criteria below apply equally to this case. A tree is "orphaned" (logged) if the
server was deleted or re-placed to another Worker and this Worker will never
snapshot it again:

```
WARN  displaced recovery tree for unknown/unassigned server found at boot; manual cleanup or recovery may be needed (see STORAGE.md Section 4.6)  path=<scratch>/.displaced-<id>  server_id=<id>
```

#### Operator recovery procedure

1. **Identify the displaced tree, and copy it off the Worker.** The boot WARN
   gives the full path. Or scan the Worker's `worker.scratch_dir` for directories
   matching `.displaced-*`. Copy it first: the next snapshot that publishes for the
   server from this Worker deletes it, whether or not the store holds that world
   (Lifecycle, above).
2. **Assess the world.** The displaced tree is a plain working-set directory (the
   same layout the Worker normally holds in `<scratch>/<id>`). Its `.mcsd_generation`
   marker reads `v2 <generation> <mac>` (Section 8), so the generation the tree was
   published as is the second field. A torn set is no longer displaced (Section 4.7),
   but a tree an earlier Worker version displaced because its boot region fsck judged
   it **torn** carries a marker recording generation `0`: that version rewrote it so the
   verdict reached the API, and the generation the tree was actually at survives only
   as `recorded_generation` in that boot's `held set has a corrupt region` `WARN` for
   the server id. Grep the Worker log for it before judging how old the tree is. `level.dat` and
   region dirs live under `world/` inside the displaced tree (e.g.
   `.displaced-<id>/world/level.dat`, `.displaced-<id>/world/region/`). Inspect
   those paths to confirm the world data looks intact. **Check its age.** Under
   oldest-wins this is the EARLIEST retained local branch, not the latest: later
   hydrates may have displaced and discarded newer working sets while this tree sat in the
   slot. Each such discard logged the `WARN` above, so grep the Worker log for
   `discarding the working set` on this server id to see whether newer branches existed.
   If a `swept by a concurrent snapshot` `INFO` follows that `WARN` (see "when it
   declines", below), the slot holds the set that hydrate displaced, not an older tree.
3. **Recover the world.** Repack it as a new backup. Archive the displaced tree:

   ```sh
   tar czf world.tar.gz -C <scratch>/.displaced-<id> \
     --exclude='./.mcsd_generation*' .
   ```

   A restore puts the archive's root at the server's root, so the archive holds
   the tree's contents, not its directory: with the directory in it, the world ends
   up one level too deep, and the next start generates a new one. The `--exclude`
   leaves out the Worker's marker, whose name is reserved at the root (Section
   3.4): with it, the upload is refused with `422 reserved_name`. For a working
   set copied elsewhere, give its directory to `-C`.

   Then upload `world.tar.gz` as a backup to a server (the upload-backup flow, `POST
   /api/communities/{community_id}/servers/{server_id}/backups/upload`), and restore it
   (`restore_backup`). This brings the world back into the authoritative store
   and into a new or existing server — no manual SSH to the Worker host needed
   once the tar is in hand. The upload takes an archive within the caps of
   Section 3.3, 8 GiB decompressed and 1,000,000 members, and cannot take a
   larger tree.

   Copying the tree into a server's scratch is not a way back: after a stop
   whose final snapshot published, that scratch and its marker are gone
   (CONTROL_PLANE.md Section 4.1), so the next start hydrates over the copy.

4. **Remove the displaced tree.** Once recovery is confirmed and the world is
   safely in the store (or the world is genuinely not needed), delete the
   displaced tree: `rm -rf <scratch>/.displaced-<id>`. The directory name is
   dot-prefixed so it is never touched by any Worker-internal sweep (the
   `sweepHydrateLeftovers`, snapshot-spool and boot-time `.sweeping-*` / `.hydrate-*`
   sweeps only target their own prefixes); only `sweepDisplaced` removes it, and only on
   a successful snapshot for the matching id.

#### When is manual cleanup safe?

The displaced tree is safe to delete **after** confirming at least one of:

- The world data is in the authoritative store at a generation that covers the
  events since the last published snapshot (you can inspect the store's `current/`
  or compare file timestamps).
- A backup derived from the displaced tree (or from the authoritative store at a
  sufficiently recent generation) has been made and verified.
- The world is genuinely not needed (the server was intentionally deleted and its
  data is expendable).

Do **not** delete the displaced tree speculatively: it may be the only copy of the
world. Nor count on it staying: the next snapshot that publishes for this server
from this Worker deletes it whether or not the store holds that world (Lifecycle,
above).

#### When a snapshot sweeps a displaced tree — and when it declines

Both snapshot-success branches call `sweepDisplaced`, and the checks that make them
decline deliberately differ. The identity pin below is the **running-id** branch's alone —
the stopped-id branch holds the per-id reservation instead, so no hydrate can be racing it
— while the id's slot claim further down is taken by **both**, and either branch declines
when it finds that claim already held. Those are the checks; a sweep is best-effort at
every step besides, so a tree also survives a sweep that simply failed.

A running-id periodic snapshot for server id S succeeds and calls `sweepDisplaced`
even if S had a stop→failed-final→re-place→hydrate sequence in between. The new
scratch for S is the store's world that hydrate delivered, older than the
displaced tree when the failed final snapshot held play the store never got, and
the sweep removes `.displaced-S` all the same: it can be the only copy of that
play when it goes (Lifecycle, above). The integrity checks (Section 8) gate the
publish, so a genuinely torn new scratch is refused and the displaced tree is
retained until a clean snapshot lands.

A second, narrower sequence is why the running-id branch pins the working directory's
identity before it sweeps. A running-id snapshot takes no per-server reservation, so the
success that triggers `sweepDisplaced` for S may belong to an **older, already-dropped Worker stream** rather
than to the stream that currently owns S — and the tree it would remove is then one a NEW
stream's re-placement hydrate has just created. The exposed window is small (the dropped
stream's upload is cancelled with its stream, so only the brief post-upload tail can still
sweep), but the tree removed there is the recovery copy that hydrate has just made:
it holds the published state **plus**
whatever the world progressed since that snapshot's *pack* — auto-save resumes before the
upload, and the racing stop's shutdown save lands after it. That bound assumes the racing
hydrate *created* the tree; under oldest-wins a hydrate that finds the slot
occupied creates none, so what such a sweep removes is instead the older retained tree,
which the bound does not describe at all. The Worker therefore **declines the sweep**
whenever the working directory is not the tree the snapshot packed, using the same
identity pin that guards the snapshot's generation stamp (CONTROL_PLANE.md
Section 4.1). The publish still succeeds — only the GC is skipped, with an `INFO` line
naming the reason:

```
INFO  skipped sweeping the displaced recovery tree: the working dir is no longer the directory this snapshot packed  server_id=<id>  reason=working_dir_replaced
```

`reason` is one of three values, and each one sends you to a different place (the same
three reasons appear on the second check below):

- `working_dir_replaced`: a different directory now sits at `<scratch>/<id>`. This is
  the concurrent re-placement hydrate described above.
- `working_dir_absent`: nothing is at `<scratch>/<id>` any more, or it was already gone
  when the snapshot pinned it.
- `identity_unavailable`: the Worker could not establish the directory's identity (a
  descriptor or permission failure while pinning or re-checking it), so it cannot prove
  the tree is unchanged and declines the sweep.

**The tradeoff.** The GC occasionally declines to reclaim disk: a `.displaced-<id>` tree
can survive a snapshot that succeeded, and it is then reclaimed only by the next successful
snapshot for that id — the ordinary GC-on-success contract, so a server that keeps
snapshotting reclaims it on the following tick. A server that stops snapshotting right
after such a skip keeps the tree until an operator removes it by hand (step 4 of the
recovery procedure above). No other automatic path reclaims it, because the deleted-server
reclaim deliberately excludes `.displaced-<id>` (Lifecycle, above). Treat it
as one more world-sized copy under "Scratch capacity" above. What the decline
buys is narrower: a `.displaced-<id>` tree never disappears on the success of a
snapshot whose working directory is no longer provably the one it packed. That is
not a promise the tree is kept — the ordinary clock keeps running, and the next
snapshot that succeeds for this id while the working directory is still the one it
packed reclaims it (Lifecycle, above). What a
decline adds is **no deadline of its own**: recovery (the procedure above) races nothing
but that ordinary reclaim, so it does not have to be done inside the window this skip
opened.

**The sweep re-checks after its rename.** The identity check above runs *before* the
sweep starts, and it keeps passing until the racing hydrate renames the working directory
aside — so what the sweep's rename lifts out of the slot is whatever is there at that
instant, not what the check saw. A hydrate can clear world-less junk from the slot and
park its own live set there in between, and the rename then carries off that fresh
recovery copy. The sweep therefore checks the identity a **second** time, after the rename
and before anything is unlinked. It removes the tree only while the working directory is
still the one the snapshot packed; otherwise it renames the tree back into the slot, and
leaves it under its `.sweeping-<id>-*` name for the next boot to reclaim when it cannot.
Two things have to hold for the tree to go back, and both are content, not names:

- **The tree must hold a working set** — by the *same rule the hydrate applies to the
  slot*: it must be a directory (checked without following a symlink, so a link to a
  populated directory is junk on both sides) holding at least one entry that is not
  Worker-private generation state. Running-id snapshots take no per-server reservation, so
  *two* sweeps for one id can be in this window at once (only a running-id sweep ever puts
  a tree back, but the sweep it would block may be the stopped-id one), and world-less
  junk put back by one of them would occupy the slot against the other, which may be
  holding the hydrate's live set. Junk is left under `.sweeping-` instead, which is what
  the sweep was going to do with it anyway. A tree the Worker cannot *read* is **kept**,
  not dropped: a transient `EACCES`/`EMFILE`/`EIO` must never become "delete this at the
  next boot", the same direction an unreadable slot takes on the hydrate side.
- **The slot must be empty.** Not "must hold nothing worth keeping": a directory rename
  cannot replace an existing directory here, so marker-only junk in the slot blocks the
  put-back whatever the sweep thinks of it, and emptying the slot first is not available to
  a sweep — it holds no reservation, and removing the slot in place is the very thing the
  rename-then-remove discipline above exists to avoid (a hydrate can clear that junk and
  park its live set in between, and the removal would take the live set). Only a hydrate,
  under its per-id reservation, clears the slot.

**One sweep decides about the slot at a time.** Keeping an unclassifiable tree is only
safe because no *other* sweep can be deciding about the same slot meanwhile. Running-id
snapshots take no per-server reservation, so two sweeps for one id can reach it at once —
two running-id ones, or one from an older, already-dropped stream reaching it alongside
the stopped-id sweep, whose reservation rejects hydrates and starts but not a sweep that
takes no reservation at all — and while both sit between their rename and their decision,
whatever one of them puts back occupies the slot against the other, which may be holding
the hydrate's live recovery copy. The Worker therefore claims the id's slot for that
window, in memory. **Both** branches take that claim, and whichever sweep finds it already
held **declines**: it renames nothing and the tree stays where it is, to be swept by the
next successful snapshot for the id. For the stopped-id branch that is the only
*deliberate* decline, since it passes no identity pin — but not the only way it leaves the
tree behind: the sweep is best-effort at every step, so a slot it cannot read, a
`.sweeping-` name it cannot create and a rename out of the slot that fails all leave the
tree exactly where a held claim does (a slot that holds *nothing* is not this case — there
is simply no tree to sweep). What is specific to that branch is where those outcomes land:
it has just removed `<scratch>/<id>`, the advertisement that keeps the id eligible for any
later per-id pass (Lifecycle, above), so a tree left in the slot there waits for a
re-placement onto this Worker or for an operator (step 4 of the recovery procedure above)
— no next tick reclaims it. Only past the rename does a failure leave the tree under
`.sweeping-` instead, where the next boot's reclaim takes it. The claim covers only the
few syscalls from finding the tree to putting it back or committing to remove it — never
the world-sized traversal — and it refuses no command, so it is not the per-server
reservation CONTROL_PLANE.md Section 4.1 records as deliberately not taken. The invariant
it buys, together with the two content rules above: **a tree that holds a working set is
never deleted because some other tree's classification came out junk or uncertain.**

Both outcomes are logged, since they decide what the next boot deletes:

```
INFO  put back the displaced tree this snapshot was sweeping: the working dir was replaced mid-sweep, so the tree may be the replacing hydrate's recovery copy  server_id=<id>  retained=<scratch>/.displaced-<id>  reason=working_dir_replaced
INFO  left a swept displaced tree for the next boot to reclaim: the working dir was replaced while this snapshot swept it, and it could not go back into the slot  server_id=<id>  swept_to=<scratch>/.sweeping-<id>-<nonce>  reason=working_dir_replaced
```

What is left goes to the next boot rather than being deleted on the spot. A power loss
after the rename out of the slot and before the put-back is durable, and a slot a hydrate
refilled with a world-less directory, both leave a tree under `.sweeping-` that the boot
reclaim removes. Both are strictly narrower than the unconditional removal they replaced,
and the boot reclaim is deliberately not taught to put trees back: it cannot tell those
cases from an ordinary interrupted sweep, and guessing would resurrect trees a sweep was
entitled to delete. Neither check needs the per-server reservation on
running-id snapshots, which remains deliberately not taken (CONTROL_PLANE.md Section 4.1).

**A hydrate re-checks the slot before it discards.** The identity check still passes
while a concurrent hydrate is working, right up to the moment that hydrate parks the
working directory aside. So the sweep's rename can empty the slot after the hydrate's
oldest-wins check found it occupied, and before the hydrate discards the set it displaced.
Discarding then would leave no local tree at all. The sweep has removed the tree
oldest-wins kept, and the discard removes the one given up for it. Run one after the
other, the two operations keep one tree between them in either order. If the sweep runs
first, the hydrate finds the slot empty and parks the displaced set there. If the hydrate
runs first, the sweep declines and the kept tree stays. The discard is justified only by
the kept tree still being there, so the hydrate checks the slot again after its swap-in.
If the slot is empty, it moves the displaced set into the slot instead of deleting it.
That set holds the snapshot's published pack plus whatever the world wrote since:

```
INFO  hydrate: the retained displaced tree was swept by a concurrent snapshot before the discard; keeping the replaced working set in its slot instead (issue #3112)  server_id=<id>  retained=<scratch>/.displaced-<id>
```

Together with the sweep's own second check, that closes the no-local-tree outcome. The
sweep empties the slot *before* it re-checks, so a sweep that goes on to remove has
already left the slot empty for the hydrate's re-check to find. And it removes only while
the working directory is still the one it packed — which stops being true the moment the
hydrate parks that directory aside, before the hydrate can discard anything. Whichever
order the two run in, one tree survives beside the newly hydrated one: the kept tree if
the hydrate got there first, the displaced set (put into the slot by whichever of the two
finds it empty) if the sweep did. When both try to fill the same empty slot, one rename
wins and the loser leaves its tree under its own aside name for the reclaim that owns it.

### 4.7 Recovering a torn working set

A server's working set on a Worker is **torn** when a region check of the set at rest
finds a corrupt region file (issue #3204). Four checks can find it: the boot's held-set
scan when its container orphan sweep succeeded, a hydrate, a launch (a start or a
restart's relaunch), and a stopped server's snapshot, a stop's final snapshot included
(CONTROL_PLANE.md Sections 4.1 and 5). A running server's snapshot refuses a tear but
does not record it. The Worker records it in a verdict file beside the generation
marker, `<scratch>/<id>/.mcsd_generation.torn`, and from then on refuses to launch the
set or to hydrate over it, `WORKING_SET_TORN` (CONTROL_PLANE.md Section 7). The set may
hold the only copy of the world: what the game wrote since the last snapshot that
published, which the tear kept from publishing. So the Worker neither boots it, which
would let the game rewrite the regions it cannot read, nor replaces it with the store's
copy. It writes nothing to the set but the verdict, and the verdict leaves only with the
directory: when an operator moves the directory away (below), when the server's delete
reclaims it, or when a snapshot of the stopped server publishes and the Worker removes
the directory, which only a set that checks sound reaches.

The API holds the server on that Worker once it learns of the tear, in the server's
`working_set_torn_worker_id` ([`DATABASE.md`](DATABASE.md) Section 7): when the Worker
refuses a start's hydrate or launch, or a restart's relaunch, `WORKING_SET_TORN`; when it
refuses a stop's final snapshot over a corrupt region, whether the answer reaches the stop
in time or arrives after the stop stopped waiting; and when it registers and reports the set torn while the server is
unassigned or assigned to it (CONTROL_PLANE.md Section 4.1). The mark names the first
Worker that reported the tear. A release, an API restart and that Worker's later
registrations leave it, and only a platform administrator clears it (step 4 below).
While it stands, no start of the server is sent to that Worker or to any other: a start
answers `409 working_set_torn` before anything is placed, and the reconciler takes no
action on the server.

**What the operator sees.** A start or a restart answered `409 working_set_torn`, and,
once a snapshot was refused, the server page's corrupt notice
([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.4). Once the API has marked the
server, the page shows the hold's notice, naming the Worker, in place of the corrupt
one, and the platform administrator's list of the community's servers names the Worker
under the server's state, with **Clear hold** (WEBUI_SPEC.md Section 6.12). The API logs
a `WARN` naming the Worker and the server each time it marks one. On the Worker, the check that found
the tear logs a `WARN` naming the server, the working dir, the generation the marker
records (`recorded_generation`) and the first corrupt file (`example`, `reason`):

```
WARN  working set has a corrupt region; recorded it torn: the Worker neither launches it nor hydrates over it until an operator recovers it (STORAGE.md Section 4.7)  server_id=<id>  working_dir=<scratch>/<id>  recorded_generation=<g>  corrupt=<n>  scanned=<total>  example=r.0.0.mca  reason=truncated_chunk
```

The boot scan's line reads `held set has a corrupt region; recorded it torn`, and each
later refusal logs `start refused: the working set carries a torn verdict` or
`hydrate refused: …`.

**Steps,** on the Worker host the `WARN` names:

1. **Stop the server**, if it is not stopped. Its final snapshot is refused, so the
   stop releases it, the Worker keeps the set (Section 4.6), and the API marks the
   server if it has not already.
2. **Archive `<scratch>/<id>` whole,** marker and verdict included, then move the
   directory out of the scratch root. With the directory gone, the Worker holds
   nothing for the server, and nothing is left for a hydrate or a launch to refuse.
3. **Recover the world,** in one of three ways:
   - repair the archived world offline, then upload it as a backup and restore it
     (`POST /api/communities/{community_id}/servers/{server_id}/backups/upload`, then
     `restore_backup`). Pack it for the upload with the `tar` command in Section 4.6,
     which leaves out the marker and the verdict: with either, the upload is refused;
   - restore a backup you have verified;
   - accept the store's copy as it stands, and lose what the game wrote since it was
     written. Only a sound copy recovers the server: a damaged world put in the store
     (below) is hydrated and refused at the launch again, so remove its damaged region
     files first, as below, or take one of the other two ways.
4. **Clear the hold,** as a platform administrator: **Clear hold** on the server in
   the community's server list on the administration's Communities page, or
   `POST /api/admin/communities/{community_id}/servers/{server_id}/clear-torn-working-set`
   (`204`, idempotent, recorded as `server:admin_clear_torn_working_set`). Clear it only
   after step 2. While the directory and its verdict are still on the Worker, a start
   placed on that Worker is refused and marks the server again, and so does the
   Worker's next registration while the server is unassigned, but a start placed on
   another Worker hydrates the store's copy there and boots it, unless that Worker
   already holds the store's generation or newer and boots its own copy
   (CONTROL_PLANE.md Section 5.1). The clear leaves the corrupt notice, which stays
   until a snapshot of the server publishes (Section 8).
5. **Start the server.** Its start hydrates the store's copy, the restored world in the
   first two cases. Until the Worker next registers, the API may still count the moved
   set as held and send the start without a hydrate; the Worker refuses that start for
   the missing directory, and the API sends it again with the hydrate (CONTROL_PLANE.md
   Section 5.1). In the third case, a start placed on another Worker that already
   holds the store's generation or newer boots that Worker's own copy instead, with no
   hydrate (same section).

Repair in place is not supported: a store write, such as a backup restore, makes the
server's next start hydrate over the repaired set. The server's own code can write in the
working-set root, so it can create the verdict file on a sound set too. That blocks only
that server. A stop of it removes the verdict with the set, since its final snapshot
publishes; the same steps recover it too.

**A damaged world put in the store.** A restore with `?force=true` of a backup the
region check quarantined puts a torn world in the store
([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.7). So do an import whose archive holds
a torn region file and an upload of one through the Files tab at rest: both write it
into the store as a file, and neither runs the region check that a snapshot's publish, a
backup and a restore run. The next start hydrates the torn world, and the launch refuses
it and records the verdict, so the server is blocked until the steps above (owner
decision on issue #3204). To avoid the block, remove the damaged region
files from the store's copy before that first start: the Files tab deletes a region file
at rest like any other file, while the server is stopped and released, and the region
check judges only the region files present. The delete loses what those regions held.

**What this does not cover yet.** The API leaves the server unmarked here. A mark that
a refused start or restart fails to write is only logged. A Worker's report
of a torn set marks nothing while the server is assigned to another Worker (owner
decision on issue #3204). In each case the verdict stays on the Worker: a start placed
on that Worker is refused and marks the server, and so does that Worker's next
registration while the server is unassigned, but a start the API places on another
Worker before then hydrates the store's copy there and boots it, unless, on an
operator's or a schedule's start, that Worker already holds the store's generation or
newer and boots its own copy (CONTROL_PLANE.md Section 5.1). Either way, the torn set
stays where it was. A server deleted while it holds a torn set is reclaimed as any
other, the set and its verdict included (Section 4.6), so archive the set before
deleting the server.

---

## 5. File version retention

**Requirement (FR-FILE-3).** Prior versions of each file are retained, and a
file can be rolled back to any retained version. On a stopped server each edit
retains the content it replaces. On a running server an edit retains the content
as of the last snapshot, so at most one edit between two snapshots adds a
version, and none does before a snapshot holds the file.

**Decision — copy-on-write per file, count-bounded retention.** On every
`write_file` (and `rollback_file`), the **prior** content of that file is
copied into `versions/<rel-path>/<version-id>` before the new content is
published. `version-id` is a monotonic, opaque id whose lexicographic order is
creation order, so listing and pruning are a plain enumeration of the version
directory. Versions are **storage-only** — no database table indexes them
(DATABASE.md Section 8).

Retention is bounded by a **configurable per-file version count** (default and
key owned by CONFIGURATION.md); when the count is exceeded the oldest version of that file is
pruned. Versioning applies to the **authoritative copy only** — edits to a
running server's live working set go over the control plane (ARCHITECTURE.md
Section 7.2). Before such an edit, the application retains the file's
authoritative copy through `retain_file_version`, which skips the capture when
that copy equals the newest version. The copy can be older than the live file,
and it does not change until the next snapshot, so at most one running edit
between two snapshots captures a version. A file created while the server runs
has no authoritative copy, so its edits capture none.

**What captures a version.** `write_file` over an existing file (and so
`rollback_file`), `delete_file` of a file, and `retain_file_version` unless it
skips; on object, the first two not when the store answers the copy with a
fault of its own (below). Nothing else: the first write of a new file has no prior content, a
snapshot commit and a backup restore replace `current/` without touching
`versions/`, `rename_file` replaces a file at its destination without a
capture, and `delete_dir`, `rename_dir` and the delete of a link capture none
(Section 3.4).

**A managed plugin jar keeps no version** (issue #5925). The plugin and catalog
operations and the restore's plugin reconcile write and delete a jar with
`keep_version=False`. A jar is large, the count bound never applied, since each
version of a plugin tends to have its own file name, and a rollback of one is
refused `content_dir_protected`. The plugin cache, while a plugin row names the
jar, and backups cover recovery. The copies kept before this stay under
`versions/` until the server is deleted.

**Who changed the file, and how (issue #4989).** A version holds the content
from *before* a change, so its origin is the change that replaced it. An origin
is the acting user's id, or none, and the audit operation code of the change
(`file:write` and the like). `write_file`, `delete_file` and `rollback_file`
take an optional `origin`. A capture given one writes it beside the version as
`<version-id>.meta`, a small JSON object
`{"actor_id": "<uuid or null>", "operation": "<code>"}`: after the version, and
before anything in `current/` changes, so a failure there fails the edit as a
failed capture does. A running edit's capture comes before a change the Worker
may still refuse, so `retain_file_version` records no origin and returns the id
of the version it captured. The application records the origin through
`record_file_version_origin` only once the Worker has accepted the edit, so a
refused or failed edit leaves the version with no origin. A skipped capture
returns no id and records nothing, so the newest version keeps the origin it
has. The sidecar is named by its version's id, so a crash between the version
and its sidecar leaves that version with no origin, never with another
version's. `list_file_versions` returns each version with its size (a
`stat` on fs, the listing's size on object) and the origin its sidecar holds. A
version with no sidecar, or one that does not parse, lists with none: "not
recorded". That covers every version retained before origins were recorded, so
nothing is migrated. No sidecar outlives its version. A prune removes the
sidecar, then the version, and server delete removes `versions/` whole.
`record_file_version_origin` writes one only beside a version still in that
file's ring, checked under the server lock the prune takes: a version a prune
removed, as the retain's own prune does at a retention of 0, or one the file
never held, gets none. A
`.meta` name is not a ring member, so no enumerator takes it for a version. On
fs, only a regular file at that name is a sidecar. A directory there is the ring
of a user file named `<version-id>.meta` from before such a name took a leading
DEL (below), so it is neither read nor pruned as a sidecar. On the object
backend, a capture with an origin costs one more `PUT`,
a running edit's record costs a `HEAD` and a `PUT`, pruning a
version that has one costs one more `DELETE`, and a history list costs one
`GET` for each version that has one, issued together, beside its one listing.

**On fs, a ring's path never names a ring entry** (issue #5084). A file's ring
directory holds its versions and sidecars beside the rings of the paths below
that name, which exist once the file is replaced by a directory. So in the
path of a ring, a component named `<version-id>` or `<version-id>.meta` takes a
leading DEL (0x7F), which no `rel_path` component holds (Section 6). Without
it, after `cfg` was deleted, the ring of a file `cfg/<id>` was the name where
`cfg`'s version `<id>` is a file: its second write answered 409, and its
retain and delete a raw error. Every other component keeps its name, so no
other ring moved. A ring kept before this for a path with such a component
stays under its old name and no longer lists. Only a user who typed a version
id as a name made one. The object backend needs no escape, since a key and a
prefix of the same name coexist.

**An edit prunes only once it has landed** (issue #4475). `write_file` and
`delete_file` capture the prior content before the generation bump, but prune
the ring only after the mutation (on object, after the pointer rewrite too).
An edit that fails before then has captured a version and pruned none. The
oldest version, which may be the one a rollback restores, is still there, so
the repeat converges. So the ring may be one over its size after a failed edit;
its repeat replaces that version rather than adding one (below). When the prune
after a landed edit fails (on fs, any I/O error; on object, an outage or a
refusal), it is logged rather than reported, as the post-publish cleanup is
(issue #3269): the edit is published, and failing it would invite a repeat that
captures one more version or, for a delete, answers a miss. That leaves the
ring over its size too. The next edit of the file that captures a version
prunes the whole excess. `retain_file_version` changes nothing in `current/`,
so it prunes right after its capture.

**A repeat replaces the version a failed edit kept** (issue #6396).
`write_file` and `delete_file` mark the version they capture as pending, from
before they copy it until the edit has succeeded, right before its prune, so
the next capture of the file finds a mark only after an edit that failed, even
one whose copy landed but got no answer. A copy the store answers with a fault
leaves no mark (below). When that version is still the
newest and the file still equals it, that edit changed nothing and the version
records no change: the capture removes it (the origin first, as the prune does)
before it keeps its own. The mark moves to the new version only after the
compare and any removal, so a capture that fails at either leaves the mark to
the next one; a mark whose copy never landed names no version, and the next
capture removes none. However often an edit fails that way, the edit that lands
leaves the ring that a single edit leaves, with its own id, and so its date,
and its origin. Until then the failed edit's version lists like any other, with
that edit's origin. A rollback to it changes nothing in the file; if that
rollback fails, its repeat finds the version replaced and answers a miss. Every
other version records a change that landed and stays, even when the file equals
it, as after a delete undone by a rollback or a write of the same bytes. An
edit that failed after its change landed, as at a failed pointer rewrite or a
lost answer, keeps its mark, and its version still stays: after a write the
file no longer equals it, and after a delete the file is missing, so the next
edit of it captures nothing, and an edit that captures nothing (the file is
missing, a link, or `keep_version=False`) drops the file's mark. Only a
restore, a snapshot commit or a rename that brings that content back before the
next capture lets the capture remove it. The repeat of such a write keeps the
new content as a version too, which evicts one more of the oldest versions than
a single edit does, however often it is repeated. The mark is kept in the API
process's memory, under the server lock, which is in-process too (Section 2). A
restart forgets every mark, and the first capture after it keeps its own
version beside a failed edit's, as on any edit. On the object backend, a
capture that finds a mark costs a `LIST` of the ring, a `HEAD` of the file, a
`GET` of both when their sizes match, and, when it removes the version, a
`DELETE` of it and of its sidecar. A capture with no mark costs nothing more.

**An edit replaces a file whose content the store cannot copy** (issue #6446).
SeaweedFS 4.59 answers `CopyObject` with a 500 for an object that has lost a
chunk, as 8 objects in production did (#5339), on every try, while it answers
`HEAD` for it and serves every other object. So on the object backend, when
`write_file` (and so `rollback_file`) or `delete_file` copies the prior content
into the ring and the store answers that copy with a fault of its own (a 5xx),
the edit keeps no version, drops the file's mark, and goes on. Once it has
landed, it logs a WARNING that names the file and its server. A copy that got
no answer at all (a refused connection, a timeout, a dropped connection) is an
outage and fails the edit, as before. A store that is out can answer faults
too, and the edit still fails with nothing changed, because it changes nothing
before its generation bump, which reads and writes the generation marker.
Measured on the 4.59 binary: a stopped, restarting or frozen store gave the
copy no answer. With the volume server down, it answered the copy with a 500
after 30 s and the bump's read with a 500; with the filer down, every call but
a `DELETE`, which timed out, with a 5xx; with a full disk
(`-volume.minFreeSpace`), the copy and the bump's write with a 500. The volume
server and the filer were run as separate processes for this, which the compose
service does not. Not covered: `rename_file`'s copy is the move itself, so such
a file still cannot be renamed; `retain_file_version`, a running edit's
capture, still fails on such a copy; and the file routes' delete and rename
first read the file's first chunk to tell a file from a folder, which SeaweedFS
answers with a 500 after 13 s once that chunk is gone, so there such a file
still answers 503 (with a later chunk gone, the delete goes through).

**Crash-safe capture.** The version capture keeps its temp inside
`versions/`: the prior content is streamed into a dot-prefixed temp sibling
(`.{version-id}.*.tmp`) in the target `versions/` directory, fsynced, then
atomically renamed to its final name. A crash mid-capture leaves only the temp
sibling — never a truncated file under a valid version id. The fs sidecar is
written the same way, through a dot-prefixed temp sibling. The enumerators
(`list_file_versions`, `_matches_newest_version`, `_prune_versions`) filter
dot-prefixed entries so leftover temps are invisible to callers. The startup
sweep (`_sweep_server`) reclaims stale `.*.tmp` files under `versions/` using
the same mtime age threshold as backup spool litter (Section 4.3).

**Alternatives considered.**
1. *Whole-working-set versioning* (snapshot the entire `current/` per edit) —
   simple to reason about but stores enormous redundant data per single-file
   edit; rejected at this scale.
2. *Delta/diff chains per file* — storage-efficient but adds a reconstruction
   step and a corruption-propagation risk across the chain; rejected as
   premature optimization for small files like configs (NFR-SCALE-1).
3. *Time-windowed retention* instead of count-bounded — harder to reason about
   storage bounds; count is simpler and predictable. (A time policy is not
   provided; the Port shape leaves room for one.)

**Rationale.** Full-content copies of individual files are tiny (configs,
properties, scripts), so copy-on-write is the simplest correct scheme and makes
rollback a plain read+write with no reconstruction. Backups (Section 3.3) already
cover whole-working-set recovery, so file versioning only needs to cover the
fine-grained file-edit case it exists for.

---

## 6. Path-traversal protection

**Requirement (FR-FILE-4).** Path-traversal protection is enforced inside the
`Storage` adapter (and, separately, on the Worker side for live working sets —
ARCHITECTURE.md Section 7.2, the Worker's `WorkingDir` Port).

Every operation that accepts a caller-supplied `rel_path` (Sections 3.4, 3.5)
enforces, inside the adapter, before any I/O:

- The path is treated as **relative to the server's `current/` root**; absolute
  paths are rejected.
- The path is **canonicalized** and must resolve to a location **inside** the
  server's namespace root. Any result escaping the root (via `..`, symlinks, or
  encoding tricks) is rejected with a domain error, not silently clamped.
- **Symlinks** are refused at **every** path component, not followed — see the
  per-component rule below.
- The `(community_id, server_id)` scope is applied by the adapter from
  trusted, API-minted ids (Section 2), never from the `rel_path`, so cross-server
  or cross-Community access is structurally impossible.

This is enforced in each adapter (not the use case), so **every** backend must
enforce it; the rejection is a typed domain error so the API surface can map it
to a uniform response.

A refusal or a miss names the caller's path escaped (`repr`) in its message, on
both backends (issue #3957). `rel_path` refuses C0 and DEL but not a C1
character, and a traceback in the `text` log format keeps a message's own line
breaks, so a raw path could split the line it is logged on.

`rel_path` also refuses a component holding a lone surrogate other than a
surrogate escape (U+DC80 to U+DCFF), on both backends and at every files-API
use case, as `invalid_path` (issue #3989). Such a name has no bytes, so no
backend can hold it: fs cannot encode it, and botocore cannot send it as a key.
A surrogate escape stands for one byte of a name that is not UTF-8, as
`tarfile` and `os.listdir` decode one, and fs holds such names, so it stays
allowed. Over HTTP none arrives: the request validation refuses one in a JSON
body as `422 validation_error`, and a query string decodes to none.

### 6.1 The per-component symlink rule

**Symlinks in a working set are unsupported, full stop — at rest included.** The
stored working set cannot acquire one through any supported write: uploads refuse
symlink members, hydrate rejects them, and the Worker's snapshot tar skips them.
The live copy on a Worker is different. While a server runs, its own code, which
the system does not trust ([SECURITY.md](SECURITY.md) Section 6), has that copy
bind-mounted and can create symlinks in it at will. The snapshot walk skips them
without following them, and the Worker's file operations on a running server
refuse to follow them, so none of them reaches the store. One can therefore
reach the stored working set only out of band, from an operator over SSH. The
hydrate does not rely on its fresh staging directory holding no link either: it
opens every directory on a member's path relative to the one before it without
following a link (`openat2` with `RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS`, or
`O_NOFOLLOW` where `openat2` is unavailable: a kernel older than 5.6, or a
seccomp profile that denies it). It creates each file only where nothing is
(`O_EXCL`), so neither a symlink nor a hard link already at a member's name is
written through. Either fails the hydrate instead of redirecting a write (issue
#3940).

Every operation that takes a `rel_path` resolves it the same way, in this order:

1. **Containment** — the resolved candidate must stay inside the server root.
   Failing it is `PathTraversalError`, and it is decided **first**, so a link out
   of the root always reports the escape rather than the refusal below.
2. **The symlink refusal** — if resolving the path crossed a symlink at any
   component, it is `SymlinkRefusedError`, distinct from `PathTraversalError`. The
   edge renders it as `422 symlink_refused`, which is the same reason the Worker's
   running-server path returns (`FileAccessReasonSymlinkRefused`), so one
   browser click gets the same sentence whether the server is at rest or running.
3. **The literal join is opened** — nothing has been followed, so the open answers
   what is really at the path.

Consequences worth stating:

- Read-through of an operator-created **intermediate** symlink is deliberately
  foreclosed on the fs backend (browsing a subfolder SSH-symlinked onto another
  disk, say). That workflow is unsupported system-wide — the running path
  refuses it and hydrate will not start such a server at all.
- A symlink **loop** and an over-long component stay the modelled **miss**: a
  non-strict canonicalization leaves both literal, so step 2 sees nothing crossed
  and the open reports `ELOOP` / `ENAMETOOLONG`, which the read paths fold
  into the miss.
- **Mutations** apply the rule to their parent chain, and a symlink **dirent** (a
  leaf link) supports exactly two operations — being listed and being deleted.
  `delete_file` unlinks the link itself (working, dangling and looping
  alike), capturing no version because a link has no readable content to retain;
  every other mutation refuses it — `write_file`, a `rename` **source**, and
  `make_dir` are `symlink_refused`, `delete_dir` misses (a link is never a
  directory dirent), and `retain_file_version` is a no-op. So the mutation surface
  matches the listing: the delete button acts on the dirent the browser shows, and
  nothing writes through, moves, or destroys a link's target.
- `path_exists` likewise applies it to the parent chain only: its leaf is described
  as itself, because a link occupies its name whatever it points at.
- The fs realization compares the already-computed canonical path against the
  literal join, so the rule costs no syscall beyond the one every resolve pays
  anyway (no `lstat` is needed). It leaves a resolve-then-open window (only
  operator SSH can race it at rest); closing that wants an `O_NOFOLLOW` open and
  is not provided. A fault while canonicalizing a component (an `EIO` on a
  link's `lstat`, say) is raised under the errno posture of Section 3, never
  read as "no link", which would let the open follow the link (issue #4361).
  Only a missing component is kept literal; a loop, an over-long name or a name
  below a file is canonicalized again, non-strictly, as the bullet above says.
- On a backend without symlinks (object storage, Section 7.3) step 2 is vacuous.

### 6.2 The member-name rule

A working set the Worker cannot settle, check or snapshot is a trap: the server
restores and starts, then cannot be stopped without losing what it wrote. So the
platform does not create one. One rule says how deep and how long a working
set's names may be (`member_name.member_name_refusal`, issue #3973), and its
numbers are the cross-language contract
[`proto/contract/member_name_limits.json`](../../proto/contract/member_name_limits.json),
which the API's constants and the Worker's walk bounds are each tested against:

- **at most 128 directory levels**, counted as the Worker counts them: the
  working-set root is level 0 and only directories count, so a directory may
  have 128 components and a file 129 (`path_too_deep`). It is the bound of the
  Worker's settle scan, region check and snapshot walk ([SECURITY.md](SECURITY.md)
  Section 6);
- **at most 255 bytes in one component**, in UTF-8, Linux's `NAME_MAX`
  (`name_too_long`);
- **at most 847 bytes in the path** (`path_too_long`), counted in the bytes of
  the object key that holds it: the name's UTF-8 bytes, with DEL and each byte
  outside a valid UTF-8 sequence counted as 3, as the object store escapes them
  (Section 7.3). For a UTF-8 name without DEL that is its length. It is the
  Worker's snapshot member bound and the bound on the path a running edit
  writes, and the Worker counts it the same way (`scratchformat.PathBytes`),
  both sides pinned to the contract's `path_bytes_vectors`. A directory
  make-dir creates is held to 842 bytes (below).

**Where 847 comes from (issue #3979).** The owner chose one bound that every
layer carries (option B) over keeping 4,095 bytes, which no object key could
carry:

- SeaweedFS refuses an object key over 1,024 bytes (`KeyTooLongError`), S3's
  limit too: a probe of 4.54 found the accepted maximum exactly 1,024 (issue
  #4278). Measured on 4.41, 4.53 and 4.55 alike (issue #3979), a key of
  1,024 bytes passes PutObject, a multipart upload, HeadObject, ListObjectsV2,
  GetObject, CopyObject from and to it, and DeleteObject, and a key of 1,025
  bytes is refused as `400 KeyTooLongError`. The count is UTF-8 bytes, not
  characters: a key of 392 characters in 1,025 bytes is refused. The longest
  prefix the object store puts before a name is a restore's staging prefix,
  `communities/<c>/servers/<s>/incoming/restore-<backup key>-<hex>/`, 177 bytes.
  The live snapshot's `snapshots/e1-<id>/` is 140, a snapshot's, an extract's
  or a write's staging 136, a file version's `versions/<name>/<id>` 133
  around the name, and its origin sidecar's `versions/<name>/<id>.meta` 138
  (Section 5). So 1,024 − 177 = 847 is the longest path every key carries,
  with no margin: a prefix one byte longer would need a cap one byte lower.
- The object store keeps a directory make-dir creates as a marker object,
  `<dir>/.dir` (issue #1125). A hydrate writes it to the Worker's disk as a
  file, and every later snapshot, backup and restore carries it as one, 5 bytes
  past the directory. So make-dir holds the directory to 842 bytes on both
  backends, and a directory rename measures a marker below the source as the
  name it is: on object an empty directory moves to at most 842 bytes, on fs,
  which holds no marker, to 847.
- On fs, the longest path the store builds is a restore's staging directory,
  the storage root plus 178 bytes, then the member. Any storage root up to
  3,070 bytes keeps every path the rule admits within Linux's `PATH_MAX`
  (4,096 with its NUL). Nothing checks the root's length at startup.
- A component's 255 bytes are counted before the escaping, and its key
  segment after it: a component of 255 bytes that are not UTF-8 is a 765-byte
  segment. SeaweedFS holds a key's last segment to 255 bytes by default, and
  `compose.yaml` raises that to 1,024, so the store holds every file name the
  rule admits (Section 7.3).
- Data stored under the earlier 4,095-byte bound keeps its paths. A working set
  with a path of 848 to 4,095 bytes refuses to hydrate (`409
  member_name_refused` at start, below) until a rename at rest shortens it. A
  backup holding one is refused at restore and marked `unreadable` by the
  integrity sweep (Section 3.3).

The rule is the application's, above this Port: every door that creates a name
asks it before anything is written, and answers a refusal with that `422`
reason. The files-API write (at rest, and running, before the Worker is asked),
make-dir, upload and each archive member joined to the upload's directory, a
rename's destination, and a rollback of a file that no longer exists, whose name
it creates again (issue #4008). A plugin's enable, disable and side change judge
the name they move or write the jar to, its recorded path with or without
`.disabled`, since a restore's ghost jar keeps the name it came with. The other
writers do not ask, as they cannot create a name the rule refuses: the fixed
root names the platform writes (`server.properties`, `eula.txt`, `ops.json` and
`whitelist.json`), and a plugin install's or catalog update's jar at
`<content dir>/<file name>`, one level deep under a file name of at most 246
bytes, `.disabled` or not. A rename judges the limits on where a
name sits only where the move grows what they bound: the depth when the
destination has more components than the source, a directory's destination
counting as a level, and the length when it has more bytes. A limit
the move does not grow makes no name deeper, or longer, than one already there,
so a name already past a limit can still be renamed at its own level, to a
longer name too. The destination's components and characters are new, so they
are always judged. A directory rename judges the names the move creates below
the destination the same way, each the destination plus a path below the source.
A destination that grows neither is not measured. Any other is judged by the
subtree's extent, its deepest directory and longest path below the source,
measured as stored (`subtree_extent`), each path as its object key would hold
it: on fs in one walk that opens each directory by its parent's descriptor, so
a subtree past `PATH_MAX` is measured like any other, and on object in one
prefix listing, a `.dir` marker counted as the name it is. A subtree too deep
or too long to move is refused whole. The measure goes no deeper than the level at
which a directory below would put the moved subtree past the depth bound, at
most 128 levels below the source: a directory there decides the answer, so the
fs walk holds at most about 130 descriptors however deep the tree is, as the
Worker's walk stops at its bound, and the names below that level, already past
the bound unless the move deepens them, are not measured for their length. A
directory the walk cannot open or list fails the rename as the adapter's errno
posture says (issue #2555): a transient fault is `StorageUnavailableError`, and
a standing one, such as a mode-000 directory, stays the error it is when the
same directory is listed, read or made into. The rename route answers the
transient one `503 storage_unavailable`, as it answers any outage (issue #3317),
and the standing one 500. The moved names keep their
characters and are not asked about them, so a directory whose name no path can
spell moves with the rest. A server import refuses such a member before its row
exists. It judges each member by the path rule (Section 6) there too, and
answers a member whose name carries a C0 control character or DEL as
`422 invalid_archive`, which no write could create (issue #4008). The backup
upload gate refuses one as `422 invalid_archive`, its `detail` naming the member
and the reason, before the archive is stored. A server import also answers
`422 invalid_archive`, before its row exists, for a member below a path another
member is the file at (`a/b` beside `a`): fs could not hold both, and object
would store both keys (issue #4255).

The files-API doors also refuse the characters an uploaded file's name may not
carry (issues #3922, #3969, #3988): a `\`, a control character (C0, DEL or C1),
a line or paragraph separator, a lone surrogate or a Unicode noncharacter, in
any component, as `422 invalid_name_character`. C0, DEL and a lone surrogate
with no bytes keep the path's own `invalid_path` (Section 6). The import and the backup upload do not: a running
server can create any name its game or a plugin writes, its snapshot and backup
carry it as it is, and the platform's own export or backup must upload again.

Reads, deletes and a rename *away* do not ask, so a name created before the
rule, or by a running server, stays reachable: it can be listed, read,
downloaded, deleted or renamed to one the rule admits. Restore and the health
check ask the whole rule (Section 3.3, issues #4278, #3975), and so does the
snapshot ingest (Section 8, issues #4607, #3975). The ingest is never stricter
than the Worker's pack: both hold the contract's numbers.

**Stored data past the rule** stays as it is, as stored before the rule, before
the cap was lowered (issue #3979), or before the ingest held it: nothing
migrates it (issue #3975). A working set that holds such a name keeps it
reachable as above, and refuses to hydrate (below). A backup that holds one,
uploaded before the gate or written of such a working set, is refused at
restore, with nothing written and the live world kept, and marked `unreadable`
by the integrity sweep, on both backends (Section 3.3). The user sees
`409 backup_unreadable` and the `unreadable` health, as for any backup nothing
can be restored from. The restore's and the sweep's WARNING lines name the
member and the bound it is past.

The Worker holds the same numbers (issue #3976). Its snapshot walk refuses a
tree past any of them, and checks a name's 255 bytes itself rather than
leave that to the scratch filesystem. A hydrate refuses a stored working set
that holds a directory deeper than 128 levels or a path longer than 847
bytes, which would start and then never snapshot. It refuses before its
swap, so the Worker's working dir keeps the tree it had, and the start
answers `409 member_name_refused` ([CONTROL_PLANE.md](CONTROL_PLANE.md)
Section 7). A running write (`EditFile`) refuses a path past either bound
before it creates a directory. A name the running server's game or a plugin
creates past a bound fails every snapshot of it, whole, with nothing
published. A running server's settle scan or the pack refuses it, and the
Worker answers that refusal `TRANSFER_FAILED` with `MEMBER_NAME_REFUSED` (issue
#3342): a periodic snapshot logs a WARNING in the API log only, a backup of
the running server answers `409 member_name_refused`, and the stop releases
the server with `final_snapshot_failure` set (DATABASE.md Section 7). The
Worker keeps the newer files, but with more than one Worker the next start can
hydrate the older stored world on another one. A depth past 128 did this on
both backends before issue #3979, and a path past about 884 bytes on object.

On fs the write's staged file is not named after its target, so a 255-byte
name is written there as on object (issue #3973); named after it, the temp the
write once used was 14 bytes longer than the target and fs refused a name past
241 bytes.

---

## 7. Adapter families

All three families implement the **same `Storage` Port** (Section 3) and provide
the **same observable atomic-publish guarantee** (Section 4); they differ only in
how they realize it. Selection is by configuration (CONFIGURATION.md Section 5.2); no caller changes when
the backend changes (FR-DATA-2). Adapters are named `<Tech><Port>` per
ARCHITECTURE.md Section 6 (e.g. `FsStorage`, `ObjectStorage`).

### 7.1 fs (local filesystem) — default

| Aspect | Guarantee / mechanism |
|---|---|
| Backing | A directory tree on the API host's local disk, rooted at `<root>` (Section 2). |
| Atomic publish | `current` symlink flip via same-directory `rename(2)` (Section 4.2). |
| Single-file write | stage under `incoming/` + fsync + atomic rename (Section 4.4). |
| Path-traversal | canonicalize + root-containment check (Section 6). |
| Caller fences | The per-server lock is a thread lock, so a commit, a restore or a prune runs its caller's fence (Section 3) on the event loop while the thread that holds the lock waits for the answer. The wait is bounded (issue #3948): a fence with no answer within a minute, or whose event loop has stopped, fails the call with nothing written past the fence, and the lock is released. |
| Best for | A single-host deployment where the API and its store share one disk — the simplest deployment. |
| Caveat | `<root>` must be a single filesystem so the snapshot move and the symlink rename stay atomic; staging, snapshots, and the symlink must not straddle a mount boundary (a cross-device rename is not atomic). |

### 7.2 remote-fs (network/shared filesystem)

| Aspect | Guarantee / mechanism |
|---|---|
| Backing | A POSIX-like remote/shared mount (NFS, SMB, a CSI volume) presented as a normal path. |
| Atomic publish | Same `current` symlink-flip mechanism as fs, **provided the mount honors symlinks, hard links, atomic same-directory rename, and close-to-open consistency.** |
| Single-file write | stage under `incoming/` + fsync + atomic rename, same as fs, **provided the mount also makes a rename between two of its directories atomic**, which `rename_file` and `rename_dir` need too. |
| Path-traversal | Identical to fs (the adapter logic is shared). |
| Best for | Letting the authoritative store outlive a single API host / sit on shared infrastructure without moving to object storage. |
| Caveat | Atomicity and durability depend on the mount's semantics; the adapter documents the required guarantees (symlink support, hard-link support, atomic same-dir rename, atomic rename between directories, fsync durability) and the operator must provision a mount that meets them. SMB mounts frequently lack POSIX symlink support, so the remote-fs adapter requires a backing filesystem/mount with POSIX symlink semantics and atomic rename, within a directory and between directories (NFS qualifies; SMB often does not). The store owner marker is claimed by hard-linking a temporary file into place at the root (Section 4.3), so the mount must also support hard links, and one that does not fails the API at startup (NFS qualifies). Cross-device rename caveat (Section 7.1) applies identically. |

`remote-fs` may share most code with `fs` (both are path-based); they are
distinct entries because their **operational guarantees and failure modes
differ**, and `storage.backend` selects between them explicitly. Config: set
`storage.backend = remote-fs` and point `storage.fs.root` at the mount path
(CONFIGURATION.md Section 5.2).

### 7.3 object (object storage)

| Aspect | Guarantee / mechanism |
|---|---|
| Backing | An S3-compatible object store; the Section 2 tree is a **key-prefix scheme**, not directories. |
| Atomic publish | **Pointer-object flip** (Section 4.2): write data objects under a fresh prefix, then atomically overwrite a single pointer/manifest object to reference it. Relies on the store's read-after-write and atomic single-object PUT. |
| Single-file write | For a server with a live prefix, upload the new object over its key there; the upload publishes it, and the pointer is then written back unchanged. A never-published server's first write is published by the pointer flip (Section 4.4). |
| Path-traversal | The same canonicalization is applied to derive the **key** from `rel_path`; a `rel_path` that would escape the server's key prefix is rejected (Section 6). No symlinks exist, removing that vector. |
| Key characters | Storage reads `\` in a name as an ordinary character (Section 3.3), and fs keeps it in a file name, so the store must keep it in a key. SeaweedFS rewrites it to `/` unless started with `-s3.allowBackslashInKey`, which `compose.yaml` passes (issues #4499, #4500). A key stored before the flag keeps its `/` ([DEPLOYMENT.md Section 5](../dev/DEPLOYMENT.md#a-backslash-in-an-object-key)). |
| Key escaping | A name is bytes and fs holds any, but a key must be UTF-8: botocore cannot send a surrogate escape (issue #4503). So the adapter escapes a name into its key. Valid UTF-8 passes through, except DEL (0x7F), which becomes DEL `7f`. Each byte outside a valid UTF-8 sequence becomes DEL and its two lowercase hex digits. `/` is never escaped. Names are escaped below every `incoming/` prefix, below `versions/`, and below a snapshot prefix minted as `snapshots/e1-<id>/`. A snapshot prefix from before the escaping holds its names as they are, DEL included, and its keys read unchanged. A server moves to an `e1-` prefix at its next publish: a snapshot commit, a restore, or a never-published server's first write. Until then, a lookup or write of a name that is not UTF-8 raises `ObjectKeyUnencodableError`, which no seam translates, so the request answers 500. A key below an `e1-` prefix whose escapes are not the ones the adapter writes is left out of hydrate, archives and listings with a warning. An API from before the escaping reads an `e1-` prefix's escapes literally. |
| Key segment length | SeaweedFS's filer refuses a key whose last segment, the object's own name, is over `max_file_name_length` bytes, 255 by default. A segment before the last is not held to it. `compose.yaml` sets it to 1,024 (`WEED_FILER_OPTIONS_MAX_FILE_NAME_LENGTH`, issue #3979), because an escaped byte takes three: a file name the member-name rule admits (Section 6.2) takes up to 765 key bytes, as one of 255 bytes that are not UTF-8 does. At the default, measured on 4.41, 4.53 and 4.55 alike (issue #3979): a last segment of 255 bytes passes and one of 256 fails, counted in bytes, not characters; an earlier segment of 256 bytes passes, and so does one of 845, the longest a 1,024-byte key holds below the 177-byte staging prefix. For a last segment over 255 bytes PutObject answers `400 KeyTooLongError`, CopyObject and CompleteMultipartUpload answer `500 InternalError`, the filer logs `entry name too long`, and nothing is stored, so a restore of such a name answered 503 `storage_unavailable` (the multipart upload fails as `ObjectStoreUnavailableError`). At 1,024, measured on 4.55 with `compose.yaml`'s service (2026-12-08): last segments of 256, 258, 765, 840, 847 and 1,000 bytes store by PutObject, multipart upload and CopyObject, and list and read back unchanged, and the `live-s3` job restores a backup holding a 765-byte one. A store that moves to the setting keeps its keys ([DEPLOYMENT.md Section 5](../dev/DEPLOYMENT.md#a-long-name-in-an-object-key)). |
| Garbage collection | Orphaned prefixes (from aborted/crashed publishes, or old prefixes after a flip) are reclaimed by a sweep keyed off the live pointer (Section 4.3). |
| Best for | Decoupling the authoritative store from any host filesystem; durability/scale beyond local disk. |
| Caveat | No atomic multi-object rename and no real directories — hence the pointer-flip design. List operations are prefix scans, except a folder's listing, which asks for its level alone (`Delimiter=/`, issue #5791). SeaweedFS goes on listing a folder there after its last key is deleted (seen on 4.57), so the listing asks each folder for one key, or scans the prefix when it has more than 100 folders. Multi-member at-rest edits (`delete_dir`, `rename_dir`, `rename_file`) are per-object loops, not crash-atomic (Section 4.4 accepted gap). |

**Compose deployment.** This is the **default** backend for the
compose deployment, realized over **SeaweedFS** (Apache-2.0, master/volume,
designed for many small files). The deployment wiring, credentials, opt-out, and
the live contract tests are in
[DEPLOYMENT.md Section 5](../dev/DEPLOYMENT.md#5-storage-backend-object-on-seaweedfs-default).
The app implements its own snapshot/version logic, so S3 versioning / object-lock
are not required. The API's sweep, at startup and then periodically, is what
reclaims orphan multipart uploads (Section 4.3). On the pinned SeaweedFS that
includes an upload that crashed before its first part. A one-shot compose service
(`seaweedfs-lifecycle`) also puts a bucket-level `AbortIncompleteMultipartUpload`
lifecycle rule in the store on startup and verifies that the store kept it. The
rule is **stored, not executed**: nothing compose starts runs SeaweedFS's lifecycle
rules (DEPLOYMENT.md Section 5). `weed shell s3.clean.uploads` is an optional
operator-side cleanup.
**Bucket provisioning.**
SeaweedFS auto-creates the bucket on the first **write**, not on read, so a fresh
deployment needs no manual bucket setup: every **read** against the not-yet-created
bucket returns `NoSuchBucket`, which the adapter treats as empty/not-found, so the
startup sweep (and the API lifespan) boot cleanly against a bucketless store and the
first publish creates the bucket. A non-SeaweedFS S3 backend that does not
auto-create buckets must have the bucket **pre-provisioned**. The hot
path is **CopyObject-heavy and small-object-heavy** — each publish server-side
copies every world file into a fresh prefix and uploads members via multipart — so
operating cost/latency scale with **operation count** (files × snapshot
frequency), not stored size or egress; keep the snapshot interval coarse enough
that a publish completes well within it.

**A file at a removed folder's path (issue #5822).** SeaweedFS removes an
emptied folder in the background, a few minutes after its last key is deleted
(its `EmptyFolderCleaner`). Removing a folder mostly queues the folder above it
a second time, from a second delivery of the cleaner's own delete event, so a
file stored at that folder's path between the two passes was deleted as if it
were the empty folder. The second queueing is a race: that delivery is lost when
it arrives before the folder is taken off the queue, so some removed folders are
not queued again. The API had answered success, and
nothing was logged there. Only the creation of a folder takes a path out of the
queue. So before `write_file`, `rename_file` or `rename_dir` stores a file at a
path that holds none, the adapter deletes, puts and deletes an empty `<key>/`,
which keeps the file whether or not the folder was queued again.
The first delete matters: while the emptied folder still stands, the put does
not count as a creation. That is three small requests for each new file, an
extract's members included; overwriting a file costs none. An outage or a kill
between the put and the last delete leaves the empty `<key>/`. No file's key
ends in `/`, so listings, hydrates, archives and the checks whether a name is
taken all pass over it (issue #6051): a folder that holds nothing else is
absent, and its parent still shows everything else it holds. A later write at
`<key>` removes it, and so does the reclaim of the old snapshot prefix after the
next snapshot or restore. Snapshots and restores write under a fresh prefix and
need none. SeaweedFS does not document this behaviour.
It was read in the 4.59 source and measured on 4.59, and a `live-s3` test fails
when the workaround stops working, or when SeaweedFS no longer removes a file
stored at a queued folder's path.

**Supported SeaweedFS version.** The one `compose.yaml` pins for the
`seaweedfs` service. The `live-s3` job runs the same image, so it is the only
version the object store is tested on. Older versions are not supported.
SeaweedFS 4.33 has these known faults, the listing ones found in the review of
the store owner claim (issues #3886 and #3949):

- SeaweedFS keeps the directories of deleted keys, and 4.33 reads only
  `MaxKeys + 2` entries of a directory, so a `MaxKeys=1` listing behind three
  emptied directories returned no key although one followed.
- With 1,100 emptied directories directly under a namespace, both `first_key`
  and the paginated `list_objects` return nothing on 4.33 although the
  namespace holds a key; 4.53 finds it. The claim's sample (Section 4.3) then
  reads that namespace as empty, and every GC pass that lists it sees none of
  its keys.
- 4.33 lists keys in path-component order; 4.53 lists them by full key, the
  order S3 specifies.
- 4.33 omits `Initiated` from `ListMultipartUploads`; 4.54 returns it
  (Section 4.3).

Each fault was checked only on the versions named. A container keeps the image
it was created from, so a store whose container is not recreated by an upgrade
stays on its old version, and the API's first start after the upgrade runs the
store owner claim on that version. On 2026-11-21 the canonical host's store
still ran `chrislusf/seaweedfs:4.41`, which has not been checked, while
`compose.yaml` pinned 4.53 (issue #3949).
How to read the pin and recreate the store:
[DEPLOYMENT.md Section 5](../dev/DEPLOYMENT.md#supported-seaweedfs-version).

**Explicit transport budget.** The S3 client is built with an
explicit `botocore.config.Config` rather than inheriting botocore's hidden
defaults (60 s connect/read timeouts and the `legacy` retry mode), so every
object operation — hydrate, snapshot, upload, restore, and the at-rest backup
archive — runs against a known,
operator-sized ceiling and a stalled read fails fast instead of silently hanging.
The three knobs (`storage.object.connect_timeout_seconds`,
`read_timeout_seconds`, `retry_max_attempts`; CONFIGURATION.md Section 5.2) are
threaded into `make_s3_client_factory`. `read_timeout_seconds` bounds a single
socket read, not a whole transfer, so a multi-GB stream (chunked at 8 MiB) is
unaffected while a genuinely stalled read is still capped; retries use botocore's
`standard` mode (capped exponential backoff, broader retryable-error set).

The body of an upload request, a PutObject or an UploadPart, has a bound of its
own. botocore sends one with `Expect: 100-continue`. aiohttp, the HTTP client
under aiobotocore, starts its read timeout only once the whole body is written,
and has no write timeout, so by itself it waits with no bound on a store that
goes silent before its `100 Continue` or stops reading the body. An attempt of
an upload request therefore fails once `connect_timeout_seconds +
read_timeout_seconds`, 70 s at the defaults, pass without a chunk of its body
moving: from the start of the attempt to the first chunk, and from each chunk to
the next. aiohttp reports a chunk before it writes it, once the previous one has
left for the socket. A store that reads slowly but steadily is not cut; it must
take one chunk in that time. With the pinned libraries, a 16 MiB PutObject went
out in chunks of 256 KiB over HTTP and of 1 MiB over HTTPS, where botocore sends
the body `aws-chunked`. An attempt that runs out fails as a read timeout, which
is retried like any other; when the attempts run out, the caller gets the store
outage. Once the whole body is written, the read timeout bounds the wait for the
answer, as for any other request.

**At-rest integrity sweep limitation.** The at-rest **structural**
fsck of a published snapshot (`check_current_health`, Section 3.1) does not
inspect the stored regions on the object backend.
The reason is structural: the object backend has no local working-set directory to
walk; the fsck implementation walks a local filesystem tree (the `current/` symlink
target on fs), and no equivalent materialisation exists on the object side. The
**publish-time** fsck (`_check_staged_regions`, wired on `commit_snapshot`,
`restore_backup`, and `create_backup_from_current`) **is** implemented on the
object adapter and is the authoritative gate — it downloads and validates
each `.mca` member during staging, so a corrupt region is refused before it
becomes authoritative. The gap is limited to the **read-only sweep** that
re-checks already-published snapshots at rest: on the object backend that sweep
examines no server's `current` at all. Fetching and structurally checking the
`.mca` objects from the store (downloading headers only, mirroring the fs walker)
is not implemented — the publish-time gate is the correctness guarantee, and the
sweep is defense-in-depth.

**Saying so in the sweep summary.** On this backend `check_current_health`
returns `None` — **not examined** — rather than a healthy `WorkingSetReport`: a
healthy report here would be a verdict nothing produced, and one an operator could
not tell apart from a real one, given that `check_backup_health` on this backend
*does* read the bytes and check the regions (below). The servers seam reports `None` as
`SnapshotScan.NOT_EXAMINED` and the sweep counts it as `snapshots_not_examined`,
printed on its own `integrity_sweep_cli` line and kept out of `snapshots scanned`.
A backend that examines nothing answers this for **every** server, published or
not: it reads nothing that would tell the two apart, so unlike fs it cannot skip
the never-published ones. The limitation above stands — no published snapshot is
read at rest on this backend; the sweep summary says so rather than claiming
otherwise.

**Backup readability probe.** `check_backup_health` on the object backend is
*not* limited that way: it answers the question a `HEAD` never could — can the
store still **produce** this archive? A store can serve an archive whose body ends
deterministically short of the `Content-Length` its `HEAD` declares. The
signature of that failure: the connection stalls for ~12 s at the same offset on
every attempt and then aborts, reproducibly across days. Such a backup is
unrestorable, yet a probe that reads no bytes would list it as
`health: healthy`.

The probe therefore streams the stored object end to end — the same object the
download and restore paths read — and requires both that the delivered byte count
equals the declared length **and** that the bytes decompress as a gzip stream
terminating at a well-formed CRC32 + ISIZE trailer, so silent bit-rot is caught
and not only truncation. Decompressed output is discarded as it is produced
(`GzipReadProbe`), and nothing is buffered whole. The probe counts the bytes it
decompresses toward the restore decompressed-size cap, and a stream past it
raises `ArchiveTooLargeError` there, before the rest of the body is read. One
part of a gzip bomb can still inflate to the whole cap, so the probe
decompresses each part the store delivers on a worker thread, not on the event
loop (issue #3914). The bytes the read delivers are
spooled to a local temp file, which a sound read then walks member by member the
way restore does, discarding the bytes of every member but a `.mca` one
(below): bytes the store can produce can still hold
nothing restore can stage. A member the archive member rule (Section 3.3)
refuses raises `ArchiveUnreadableError`, and so does an archive that does not
read to its end the way restore reads it (One archive member rule, Section 3.3);
an archive decompressing past the restore decompressed-size
cap raises `ArchiveTooLargeError`, as in restore. It stages no member, but reads
each `.mca` member whole and checks it by the single region rule set
(`check_region_bytes`, as the restore's region gate checks each staged region), so
its report names the torn regions as the fs probe's does. The sweep then records a
torn world as `QUARANTINED` on this backend too, the verdict a restore's region
check reaches for it.

The spool has an operational cost that operators on this backend must provision
for:

- **Location.** Python's default temp directory (`TMPDIR`, normally `/tmp`) in
  the API process, which is not a storage volume.
- **Size.** About one full compressed archive per concurrent health check, with
  no explicit cap. The decompressed-size cap does not bound it: the member walk
  runs only after the whole archive has been downloaded into the spool.
- **CPU.** The member walk decompresses the archive a second time, after the
  gzip probe.
- **Memory.** One region file at a time, held whole while it is checked, as the
  restore's region gate holds each staged region.

A transient fault on the spool (the fs errno policy's set, such as `EIO`) is
`StorageUnavailableError`: the sweep stops with no verdict written, exactly as for
a store outage, and the fault never reaches the short-body classification, so it
cannot mark an intact archive unreadable. `ENOSPC` / `EDQUOT` on the spool stay
the raw resource error that policy keeps them as. An archive the store
cannot reproduce raises `ArchiveUnreadableError`, which the servers seam
translates to `BackupUnreadableError` and the sweep records as `UNREADABLE` — a
verdict of its own, not the structural `QUARANTINED` — so the stored health, the
summary, the audit trail and the webui all tell "the bytes are gone" from "the
world is corrupt".

**`UNREADABLE` vs. `QUARANTINED`.** The two verdicts carry different remedies. A
`QUARANTINED` backup holds a structurally corrupt world: every byte is there, and
the operator override (`?force=true`) can still restore it. An `UNREADABLE`
backup's archive could not be read back at all — the store cannot produce its
bytes, or (a dangling row) holds no archive for it — so nothing can restore it,
and the fault points at storage rather than at the world. The restore use case
therefore refuses an `UNREADABLE` backup from its recorded verdict, before any
read and whatever `force` says (409 `backup_unreadable`), and the webui offers no
restore for it. The sweep audits the two under separate operations
(`backup:quarantine`, `backup:mark_unreadable`).

A restore can also be the **first** read to find an archive unreadable: on either
backend its extraction raises `ArchiveUnreadableError` when the bytes do not read
back as a `tar.gz` (truncated, damaged gzip/tar framing, a gzip stream that does
not end soundly or a tar that does not end at its end-of-archive marker, issue
#3798, or a member header
whose `GNU.sparse.size`, `GNU.sparse.realsize` or `GNU.sparse.map` field, or
sparse format 1.0 map, is not a number, issue #3790, or whose numbers cannot
describe a file: a negative size, or a sparse map entry with a negative offset
or length, one past the real size, or entries that overlap or are out of order,
issue #3802, or a size past `2**63 - 1` bytes, or whose records `tarfile`
misreads: a PAX `size` record that disagrees with the GNU sparse real size,
which GNU tar 1.35 writes for a sparse member that stores over 8 GiB, past the
8 GiB decompressed-size cap anyway, or a name other than its
`GNU.sparse.name`, as GNU tar's sparse format 0.1 gives a member with a long
name, issue #3828) or
hold a member the extraction refuses, and `ArchiveTooLargeError` when the
archive decompresses past the decompressed-size cap. Neither can be overridden, so the servers seam translates
both to `BackupUnreadableError`, for the restore and for the sweep's probe alike.
The restore answers the same 409 and records `UNREADABLE` on the row — the verdict the sweep would have reached,
just as a refused corrupt restore records `QUARANTINED` — so the next attempt is
refused from the verdict instead of re-reading the archive. On the object backend
that verdict is reached only once every declared byte is in the restore's spool: a
restore reads the archive once, so a body that ends short of its `HEAD` length is
the single ambiguous observation the probe below re-reads to classify, and restore
refuses it as an outage (`ObjectStoreUnavailableError`, 503) rather than condemning
the backup. The fs `check_backup_health` reaches the verdict the same way as
restore, its extraction failing before any region is walked.

A restore can also find no archive at all, a dangling row (issue #4824). The
store raises `NotFoundError`, which the servers seam translates to
`BackupNotFoundError` for the restore as for the probe. The restore use case
then records `UNREADABLE`, as the sweep does for that row, and answers the same
409. Only a backup row that does not exist answers 404 `not_found`. It records
the verdict only while the owner marker names this database's installation,
as the sweep does (below, issue #6407).

**The object backend's local spools.** This backend spools whole archives in the
API's temp directory while it works: a backup, a restore, a backup health check, a
delete's final archive, a snapshot publish and a JAR. A spool's name carries the id
of the process that made it. So the startup sweep removes each one whose process no
longer runs, whatever its age, before the API serves (issue #5813). An id equal to
the API's own counts too, since a container restarted in place repeats its process
ids. The periodic passes leave them alone.

**The fs backup fsck's staging.** The fs `check_backup_health` extracts the
archive into a new directory in Python's default temp directory (`TMPDIR`,
normally `/tmp`) of the process that runs it, not into the store's `incoming/`
(issue #3537). The integrity-sweep CLI runs it beside the API, whose sweep pins
only its own process's staging under `incoming/`: it would remove the CLI's
mid-walk, and the regions not yet read would count as absent, so a corrupt
backup would come back healthy. The directory holds up to the 8 GiB
decompressed-size cap and is removed when the check ends; a process killed
during the check leaves it behind.
SIGTERM and SIGHUP leave it as SIGKILL does, and no sweep reclaims it: the
fs store's sweep never looks in temp. Under the bundled compose deployment the CLI
runs in the `api` container (`docker compose exec api`, as
[`DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 5 runs it), whose temp directory
is `/tmp`: neither the image nor `compose.yaml` sets `TMPDIR`. So the tree stays
in that container's writable layer until the container is recreated, which a
restart does not do, or the operator removes it while no integrity sweep runs:
`docker compose exec api sh -c 'rm -rf /tmp/.fsck.*'`.

Neither verdict is sticky. The sweep re-reads **every** backup row whatever its
recorded health, so a `QUARANTINED` or `UNREADABLE` row whose archive now reads
back sound returns to `HEALTHY`. The same pass is what re-classifies rows
quarantined before `UNREADABLE` existed: migration `0038` leaves them as they are,
so until a sweep completes a `quarantined` row may mean either finding.

A false *unhealthy* is as harmful as a false *healthy* — it
condemns a restorable backup and emits a spurious audit entry — so the gzip
probe refuses nothing that restore accepts. The probe reads gzip through the
same decoder as restore (`archive_member.GzipDecoder`, issues #3835, #3847;
One archive member rule, Section 3.3): every gzip member, a concatenated one
too (legal gzip, and what the shell tools produce), its header CRC and reserved
flag bits, its CRC32 and ISIZE, zero padding between and after members, and at
most 10,000 members. Only the end of the stream waits for the whole body, so a
body cut short reaches the re-read below. The member walk that follows the
probe on the spool reads the archive as restore does, so it refuses a second
tar after the end-of-archive marker, or a first gzip member that holds only
part of the tar (issue #3236). So the health check and restore reach one
verdict on the gzip stream, its headers and trailers included.

Reading every archive is deliberate cost: the sweep is operator-invoked only
(`integrity_sweep_cli`, never run on boot), so there is no sampling, cap, or
config knob.

**Sweep exit status.** `integrity_sweep_cli` exits 0 when the pass completed, 1
when the store could not serve an archive read (an outage, below) or the owner
marker could not be read, 2 on a bad argument or configuration or a store that is
not this database's (below), with one line, and 3 when the database failed or a
server's lifecycle lock was lost (DATABASE.md Section 7). The database fails when
it refuses a connection, at the start or mid-pass, or the driver raises an error
(SQLAlchemy `DBAPIError`, such as a dropped connection or a terminated backend).
A 1 or a 3 stops the pass with a one-line message rather than a traceback:
verdicts already written this run are committed, and the sweep re-checks every
row, so re-running it is safe. `log.level=debug` (CONFIGURATION.md Section 5.10)
logs the traceback of a 3. Any other error ends in a traceback, and Python exits
1 for it too, so a 1 alone does not prove a store outage. Among those are the
`OSError`s the fs adapter keeps raw, a full disk for one: a refused database
connect is an `OSError` as well, so the command tells the two apart where it
connects, not by type.

**The sweep checks whose store it reads.** A store that is not this database's
holds none of its archives, and neither does an fs root whose mount dropped, so
every backup would read as missing and be marked `unreadable`, which refuses its
restore. The sweep therefore runs only while the owner marker (Section 4.3) names
this database's installation. It checks the marker before the pass and again
before a missing archive marks its backup, so a store that goes away mid-pass
stops it. Either way it exits 2. A store the API did not claim (Section 4.3) is
refused too, until it is claimed. Once the database has had a marked store, an
API that starts while the store is away does not claim the stand-in (Section
4.3), so the check still holds after a restart.

**A restore and a server delete check it too** (issue #6407). Neither may take
a missing object for a fact while the store may be gone. A restore that finds
no archive reads the marker before it marks the backup `unreadable`. A server
delete reads it on every attempt, once the server is found at rest and before
its pack: a store that went away holds no `current` to pack and no archive to
keep, as if the server had never published, and the delete would drop the rows
and leave the world and the archives in the store with no `final.tar.gz` and
no kept-archive record (Section 2.1). While the marker does not name this
database's installation, or is missing, the restore writes no
verdict, the delete changes nothing and keeps the rows, and both answer 503
`storage_unavailable`. A WARNING in the API log names the marker's refusal. A
marker read that fails, as in a store outage, answers the same 503, and writes
no verdict either. Both go on once the store is back: the backup restores, and a repeat of the
delete packs the world. A store this API process did not claim at startup is
refused in the same way, so until it is claimed and the API restarted, every
server delete answers 503, and so does the restore of a backup whose archive is
really gone. That includes an API that started while the store was away, once
its database has had a marked store (Section 4.3): both keep answering 503 until
the store is back and the API restarted.

**Dangling-row repair.** The sweep marks a row with no archive `unreadable` but
never deletes it. `integrity_sweep_cli --delete-dangling` is the repair (issue
#4107): instead of the sweep, it HEADs every backup row's archive, under the
server's lifecycle lock and reading no bytes, and lists the rows whose archive
the store reports missing. It deletes nothing unless `--apply` is given; then
each listed row is deleted and audited as `backup:delete_dangling`. Only the row
is deleted: the store is sent no archive delete (issue #4158), so a NotFound
that was false, from a store that flapped, leaves the archive in the store with
no row rather than deleting it. The row-less archive reclaim (Section 4.3) then
deletes that archive once its grace has passed since the first API start or
sweep pass after the repair, the first to see it with no row (issue #4171).
DEPLOYMENT.md (Storage-capacity incident runbook) says how to copy it out in
that window, the only way to keep it. Only a NotFound answer condemns a row: a HEAD
that fails any other way skips it, and the command then exits 1. `--apply` runs
only while the owner marker (Section 4.3) names this database's installation,
since a store that is not this database's answers NotFound for every row. It
checks the marker before the pass and again before each deletion, so a store
that stops being this database's mid-pass stops it. A marker read that fails
stops it too, with exit 1. The procedure, a worked example and the cases the
marker check does not catch are in DEPLOYMENT.md (Storage-capacity incident
runbook).

**Sweep log.** The sweep logs through the API's handler, in `log.format` (JSON
by default), at `log.level`. The per-backup verdict line of a healthy or
quarantined backup (`integrity sweep: backup <id> -> healthy`) is an `INFO`
record, so `log.level=warning` hides it and leaves the summary's counts; an
unreadable or dangling backup's line is a `WARNING`.

**Damage vs. outage.** A body that ends early looks identical whether the object's
bytes are damaged or the store is merely having a bad minute — and a verdict on
the latter would condemn every backup in the deployment over one outage. The
damage class the probe exists to catch is *persistent*: the transfer never gets
past one fixed point, on every attempt. So the probe re-reads once, after a short
backoff so a momentary fault has a chance to clear, and the two reads decide:

- **The re-read completes** — the archive is healthy (subject to the same gzip
  check as any full read): the store just produced every declared byte, which a
  damaged object cannot do.
- **Both reads ended short, each after delivering bytes** — the archive is
  unreadable, reported as ending at the **further** of the two points. The two
  need not agree: a connection torn down with an RST rather than a graceful close
  discards whatever was still in flight — a timing-dependent few MB — so two reads
  of one damaged body stop at different offsets (issue #2381). An RST only ever
  loses bytes, never invents them, so neither read got past the cut and the
  further one is the better estimate of it.
- **Neither read delivered a byte** — the archive is unreadable (issue #2379).
  The store answered `HEAD` for this object moments earlier, and a store that is
  down fails there first, so an object it reproducibly serves nothing of is
  treated as dead rather than as an outage. Treating it as an outage stopped every
  sweep pass on that one object, so no other backup was ever checked again.
- **One read ended short after delivering bytes, the other delivered none** — an
  outage. The empty read never reached the body and says nothing about where this
  object's bytes end, so it cannot corroborate the short one, and the pair stays
  `ObjectStoreUnavailableError` → `BackupStorageUnavailableError`. The sweep does
  not catch that: the pass stops, logging which backup it died on, and the CLI
  exits 1 with an operator-facing message rather than a traceback.

Accepting disagreeing stop points trades away some outage protection: a store that
tears down both reads mid-body, at different points, now marks the backup
`UNREADABLE` rather than stopping the pass. The alternative was worse in practice — requiring
the two points to be equal misread an RST-torn damaged body as an outage on about
one probe in five, aborting the whole pass. Condemning a reproducible zero-byte
delivery trades away more of it: a backend that answers `HEAD` but serves no body
— half-up, or failing between the `HEAD` and the reads — marks an intact backup
`UNREADABLE`. That verdict is never terminal: every pass re-probes every row, and
a later complete read returns it to `HEALTHY`. The extra read is paid only on the
failure path. A clean early EOF takes the same re-read path as a transport
teardown — it is the same observation and equally unable to tell damage from an
outage on one attempt. The stop points are byte-exact in practice, not rounded to
the 8 MiB read chunk: a read returns whatever the connection has buffered rather
than waiting for a full chunk.

Supporting this, `_iter_body` translates **any** exception raised while reading a
response body to `ObjectStoreUnavailableError`, so a teardown is a typed storage
outcome rather than a raw third-party type crossing the Port. The breadth is
deliberate: the shapes a short body produces are spread across three libraries, and
two are outside the transport failures the other paths translate — aiohttp's
`ClientPayloadError` (what a short body raises) is a *sibling* of
`ClientConnectionError`, and aiobotocore's `StreamingBody.read` maps only
`ClientConnectionError` (to `ResponseStreamingError`) and `asyncio.TimeoutError`
(to `AioReadTimeoutError`), so a `ClientPayloadError` passes through unmapped; and botocore's
`IncompleteReadError` is a bare `BotoCoreError`. A name-based enumeration there is a standing bug, because a
miss does not degrade the probe, it disables it. `BaseException` is not caught, so
`GeneratorExit` and `CancelledError` still pass through.

### 7.4 Why backend switching stays a configuration change

The contract is what callers depend on: opaque keys/handles, scope-by-id, the
atomic-publish guarantee, and the traversal-safety guarantee — none of which name
a backend. The differences in Sections 7.1–7.3 are *inside* the adapter. Because
business logic depends only on the Port (ARCHITECTURE.md Section 5.1) and the
adapter is bound at the edge wiring (ARCHITECTURE.md Section 2.1), changing the
configured backend re-binds a different adapter with **no change to any use
case** (FR-DATA-2). The publish mechanism differs, but the guarantee it delivers
does not.

### 7.5 Capacity reading

The API reads how full the store's filesystem is, so that a platform admin sees
it before the disk fills, and so that scheduled backups stop before it does
(issue #4151). This is one read-only measurement behind a Port of its own,
`CapacityProbe` (`storage/domain/capacity.py`), not an operation of the
`Storage` Port. The only data operation that depends on it is the scheduled
backup, which is skipped at the level `low` and runs at every other level. A
backend that cannot be measured has no probe.

| Backend | What the probe reads | Reported as |
|---|---|---|
| `fs`, `remote-fs` | `statvfs` of `storage.fs.root`: total `f_blocks` x `f_frsize`, free `f_bavail` x `f_frsize`. A filesystem that reports 0 blocks, such as `/proc`, is a failed reading. | `fs` |
| `object`, with `storage.object.seaweedfs_volume_url` set | The SeaweedFS volume server's `GET /status`: the sums of `all` and `free` over its `DiskStatuses`, each a statfs of one volume directory (`Blocks` x `Bsize`, `Bavail` x `Bsize`). | `seaweedfs` |
| `object`, without it (a generic S3 store included) | Nothing: S3 has no call that reports capacity. | no probe |

Both measure free space as `df`'s `Avail` over its `Size`, the scale of
SeaweedFS's `-volume.minFreeSpace` and of the host check in DEPLOYMENT.md
Section 5.

**The SeaweedFS answer.** Its shape was read from the SeaweedFS source at tag
4.55: `DiskStatus` in `volume_server.pb.go`, written by the volume server's
`statusHandler` with `encoding/json`. Tag 4.56 has the same code, and so does
4.57 (read 2026-12-22: the same `DiskStatus` fields and `statusHandler`) and
4.59, the version `compose.yaml` pins (read 2027-01-01: the same). Two live
answers had that shape: 4.41 on the canonical host, and 4.55 run on its own
outside compose (2026-12-08). A full disk has not been probed. Every field is
`omitempty`, and the volume server drops a failed statfs silently:

- A full disk has `Bavail` 0, so `free` is missing. The probe reads that as 0
  free, not as a failure.
- A failed statfs leaves `all` missing. The probe reports a failed reading.

A missing or empty `DiskStatuses`, an answer other than 200, a body that is not
JSON or is over 1 MiB, and no answer within 5 seconds are failed readings too.
The GET ignores the HTTP proxy variables, like the catalog fetches
(CONFIGURATION.md Section 2).

**The watch.** A lifespan task takes a reading at startup and then every 60
seconds. Every reader gets the last reading and never waits on the probe; the
platform-admin endpoint `GET /api/storage/capacity` is one (WEBUI_SPEC.md
Section 2.4). The level is:

- `low` below 10% free, where a scheduled backup that would write an archive
  is skipped (CONFIGURATION.md Section 5.14);
- `warn` below 15% free, `ok` at or above it;
- `unknown` with no probe, before the first reading, and once the last reading
  is more than five minutes old. A failed reading keeps the last good one,
  which sets the level until then. Scheduled backups run at `unknown`.

The 15% and the 10% are constants. Each change of level is logged once: a
WARNING on entering `warn` or `low` (`store capacity low`, naming the threshold
the reading is below: 15% at `warn`, 10% at `low`, whichever way it moved) or
`unknown` (`store capacity unknown`, with the last error), and an INFO on the
return to `ok`. A store whose free space hovers at a threshold logs
once per crossing, at most once a minute.

**The boundary it relaxes.** Issue #2251 kept SeaweedFS-specific calls out of
app code, and issue #2267 left alerting to the deploy layer. Issue #4151 relaxes
that for this one read-only GET, confined to the probe adapter
(`storage/adapters/capacity.py`). The API mails and pages no one. The host
check in DEPLOYMENT.md Section 5 stays: it is the check that mails, the one that
runs while the API is down, and the only one that watches PostgreSQL's volume
and the scratch directory when they are on another filesystem.

Only the volume server at the configured URL is read: on a SeaweedFS with
several volume servers, the figures are that one server's.

---

## 8. Data plane (HTTP transfer)

The control plane only *triggers* a working-set transfer; the bulk bytes ride a
separate **API-terminated HTTP data plane** so a multi-GB hydrate/snapshot never
blocks control traffic (REQUIREMENTS.md Section 5.2, ARCHITECTURE.md Section 4,
CONTROL_PLANE.md Section 5). These endpoints are the wire transport the Port's
Section 3.1 contract deliberately leaves out; Storage guarantees the
authoritative-side semantics, and this section is the matching transport.

**Auth.** Worker-only, never community-authenticated: a Worker is platform
infrastructure, not a member. The shared control-plane Worker credential is
presented as `Authorization: Bearer <credential>` and compared constant-time
(`control.worker_credential`, NFR-SEC-1) — the same model as the control-plane
gRPC stream. A missing/wrong credential is `401`. The trigger commands carry the
credential as their `transfer_token` and the full endpoint URL as
`transfer_url`, so the Worker treats both opaquely and never needs to know the
`(community, server)` scope itself.

**Archive format.** A plain, uncompressed stdlib **tar stream** of the
working-set root (the same format `open_hydrate_source` / `write_snapshot`
produce/consume). No compression: the snapshot read takes the body
as a plain tar only, so a gzip, bzip2 or xz body, sound or not, is refused as
`422 invalid_archive` (issue #3786). The Worker's pack writes plain tar. It
refuses a member whose path below the working-set root is longer than the
member-name rule's 847 bytes (Section 6.2), whatever the Worker's data root, and
the hydrate creates each
member relative to the directory it unpacks into. On the Worker side, then, no
data root's length counts against a member: one that packs on one Worker unpacks
on any other (issue #3341). The member walk must end at the tar end-of-archive
marker with only zeros after it, and must not seek back, or the body is
`422 invalid_archive` too (issue #3798): a header past the first that does not
read would otherwise end the walk and publish the members before it alone, and
a member whose data runs past its last 512-byte block would be published padded
with the next member's bytes (one that stays within the block's padding is
accepted, as GNU tar accepts it, issue #3828). The walk is held to the header limits restore holds a backup's
to (Section 3.3, issue #3931): more than 1 MiB of headers before a member, a
member of more than 32 PAX records, members holding more than 8 Mi characters
plus 16 Ki a member, a GNU sparse map of more than 10,000 regions, members whose
maps have more than 1,000,000 in all (issue #3869), and a chain of extended
headers too long for `tarfile` to read are each `422 invalid_archive`. The
Worker's pack gives a member header a name, a type, a mode and a size only, which Go's `archive/tar` writes as at
most two PAX records, `path` for a name past the ustar fields and `size` for a
file of 8 GiB or more. Even at a 4095-byte path, past its bound, a file of
8 GiB or more holds 8,209 characters in 5,632 bytes of headers, so the limits
take every snapshot it packs, whatever its member count. On fs the ingest
extracts a member by its path joined to the staging directory,
`<root>/communities/<c>/servers/<s>/incoming/<transfer>/`, 137 bytes past the
root, so under a root longer than Section 6.2 allows a path can join to past
`PATH_MAX` there: such a member is `422 invalid_archive` too, naming the
member, rather than a raw `OSError` and a `500` (issue #3931). Which paths a
snapshot may hold is the member-name rule's (Section 6.2). The ingest refuses
a member the rule refuses as `422 invalid_archive` on both backends, naming
the member and the bound, before it creates any of it. Past 128 directory
levels (issue #4607), the fs extraction created a deeper member's missing
directories recursively and raised `RecursionError` about 1,000 levels down.
A path past 847 bytes, and on object a component past 255, were published
(issue #3975). The Worker's pack refuses each of them by the same contract
numbers, so the ingest refuses no snapshot the Worker packs.
A snapshot that names one path both as a file and as a directory, a file
member and another member at its path or below it, in either order, is
`422 invalid_archive` on both backends too (issue #4615, Section 3.3): the fs
extraction raised the later member's raw `OSError`, a `500`, and the object
backend published the keys it staged.

**Endpoints** (scoped by `(community_id, server_id)`). Like the rest of the HTTP
API these are namespaced under `/api`; the API builds the full
`transfer_url` it hands the Worker over the control plane, so the Worker follows
whatever path the API emits:

| Method & path | Meaning | Success | Errors |
|---|---|---|---|
| `GET /api/data-plane/communities/{c}/servers/{s}/working-set` | Hydrate: stream the authoritative working set as a tar (with the resolved `server.jar` injected when present). The request MUST carry `X-Worker-Id: <uuid>` (the Worker the hydrate is for, canonicalised as on the snapshot): the working set is served only to the Worker the server is assigned to (issue #4005). The check runs before the transfer slot is taken; `awaiting_hydrate` is not checked, since the hydrate is what clears it. Response always carries `X-Working-Set-Generation: <n>` (the generation of the snapshot served; 0 when no snapshot has been published). | `200` tar body | `204` no published snapshot *and* no resolved JAR (the Worker unpacks nothing, leaves the rest of its working dir as it is and records generation 0 in its marker there, creating the dir when absent; generation header still present); `422` `validation_error` (`X-Worker-Id` absent or not a UUID); `409` `worker_not_assigned` (the server is assigned to another Worker, or to none, or is not a server of that community); `503` `storage_unavailable` (the store failed before the response headers, reading the `current` pointer, the resolved JAR or the first chunk of the working set, such as an object-store outage or an fs I/O error, issue #4675; after the headers, a store read that fails or a send that stalls past its bound ends the chunked body without its terminator and closes the connection, verified on a direct uvicorn + h11 connection, issue #4812); `401` |
| `POST /api/data-plane/communities/{c}/servers/{s}/snapshot` | Snapshot: stream a tar into staging and atomically publish it. The request MAY carry `X-Working-Set-Base-Generation: <n>` (the store generation the Worker's generation marker records: a hydrate sets it to the generation served, and a running-id snapshot that publishes advances it to the new generation only when the tree is durable and is still the one it packed, below) and `X-Worker-Id: <uuid>` (the publishing Worker, canonicalised so any spelling of its UUID compares equal to the assigned worker id), both read by the publish-time generation guard. The guard's stale-base refusal (`409 stale_generation` before the upload, below) needs both headers and its `publisher_not_assigned` fence needs `X-Worker-Id`, so it refuses a publish with neither header while the server's assigned Worker is awaiting a hydrate (`409 publisher_awaiting_hydrate`, below) and lets it through at any other time. The commit's re-check of the generation reads neither header and still applies. The content-integrity gate uses the single region rule set (below): a non-4096-aligned tail is the normal on-disk format of a 26.x world, not corruption (byte-precise per-chunk bounds), on any source — no request header declares a snapshot source. On success the response carries `X-Working-Set-Generation: <n>` (the new generation minted by the publish). | `204` | `400` `length_mismatch` (the streamed byte count differs from `Content-Length`: a short or over-long body, or a Worker that disconnected mid-upload); `400` `empty_snapshot` (staged an empty working set); `408` `chunk_idle_timeout` (no chunk of the body arrived for 120 s; the staging is discarded); `422` `validation_error` (a path id or an `X-Worker-Id` that is not a UUID, or an `X-Working-Set-Base-Generation` that is not an integer); `422` `invalid_archive` (the byte-complete body does not read as a plain, uncompressed tar — a compressed body included — does not end at its end-of-archive marker with only zeros after it, holds a member whose data runs past its last 512-byte block, goes past the header limits or holds a chain of extended headers too long to read, or carries a member ingest refuses: a link, FIFO, device or other member that is not a regular file or directory, an absolute, `..` or non-canonical name, or a path named both as a file and as a directory, on both backends, or a name the staging directory cannot hold on fs); `409` `stale_generation` + `base_generation` + `current` before the upload (the declared base is older than the store's current generation, the publish names its Worker, AND the store records a *different* publisher for that generation, a Worker or the API itself after a restore or an at-rest edit — an A→B→A stale-scratch publish among them; a same-Worker lag is a lost response and is allowed to self-heal, and so is the lag of the server's assigned, hydrated Worker behind a different publisher's `current`, issue #1703: its live case is an instance a start adopted instead of hydrating, which lags the `api-edit` that start's EULA or group-file write stamped, issue #3865; a restore or an at-rest edit reaches it only that way: both refuse a server still assigned to a Worker, `409 server_assigned`, issue #3998, so neither lands under a stop's final snapshot, but one made after the release is still published over when a start then adopts a live instance from before it, which a start whose own hydrate is refused records as a `server:adopt_instance` audit row, issue #4004); `409` `stale_generation` + `base_generation` + `current` at the commit (the commit's re-check found the store's generation advanced past the one the guard read before the upload, such as by an at-rest edit made during the upload, whatever base the publish declared, or none; `base_generation` here carries that guard-time generation, not a declared base, and the staging is discarded); `409` `publisher_awaiting_hydrate` (the server's assigned Worker is not known to hold the store's working set: it has not hydrated the server under this assignment, or a re-sent start marked it for a new hydrate that has not cleared the mark, its row reading `awaiting_hydrate`, issues #3890 and #4024: every publish from that Worker is refused before the upload, whatever base it declares or none, and so is one that names no Worker; a late final snapshot of its previous assignment that starts uploading after the placement is refused too, and the store wins); `409` `deleted_during_upload` + `base_generation` + `current` (a concurrent delete's retention prune ran under the per-server lock during the upload window, so the commit's re-check found the generation advanced and no live snapshot, or the prune had removed the spool or staging itself, before the commit or under one of its lock-free steps — the delete wins and the staging is discarded); `409` `publisher_not_assigned` (the `X-Worker-Id` publisher is not the server's assigned Worker while another one is, checked after the upload stream and again under the per-server lock immediately before the publish; the staging is discarded); `411` `content_length_required` (no `Content-Length`); `413` `snapshot_too_large` (a `Content-Length`, or a streamed byte count, over the 50 GiB cap); `422` `working_set_corrupt` + `corrupt_count` (integrity gate refused the staged set; recorded on the server, see **Worker side** below); `422` `working_set_incomplete` + `affected_count` + `directories` + `truncated` (the missing-region gate refused a staged set that dropped some-but-not-all region files of a still-live dimension; `directories` is a **bounded** per-directory list of the lost `.mca` names — `{directory, missing[]}`, capped — so the operator can drive the recovery in Section 4.5, `truncated` flags that the list was capped; the refusal is also recorded on the server with the same body, and a `204` clears it, Section 4.5); `503` `storage_unavailable` (the store failed during the publish, before the upload, under it or in the commit, such as an object-store outage or an fs I/O error, issue #4443; the prior working set stays `current` unless the fault came after the commit's flip of `current`, which leaves the upload published); `503` `database_unavailable` (the database failed when the server's assignment was read, before or after the upload; nothing is published); `500` `internal_error` (any other fault, such as a standing condition of the store, `ENOSPC` or `EACCES`, which stays a raw `OSError`, Section 3); `401` `worker_credential_rejected` (no `Authorization: Bearer` credential, a wrong one, or none configured on the API) |

**`X-Worker-Id` trust.** The `X-Worker-Id` the guard reads is **not**
authenticated within the shared-credential data plane: any Worker holding the
transfer token can claim any id (consistent with the shared-credential trust model
above). This is acceptable — the guard is defense-in-depth behind the primary
protection (the API holds the assignment across the final snapshot, so the genuine
stale cross-worker publish never arises), and a spoofed id can at worst weaken
(never strengthen) the guard for a caller already trusted to write the working set.
The id the guard reads is also the publisher the marker records, and that
decides a start's hydrate skip too (Section 2, issue #4005): a publish that
claims a Worker's id and the base it holds makes its next start keep its
scratch instead of hydrating. That gives the caller nothing either, since it
could write the working set itself.
The same holds for the hydrate's binding to the assigned Worker (issue #4005): it
keeps a Worker the server is no longer assigned to, or a request sent to the wrong
Worker, from being served, but a holder of the credential that claims the
assigned Worker's id is served. That holder can already read the working set
under the shared-credential model.

**A start waits for its Worker's publishes (issue #3950).** A publish that names
its Worker counts as in flight from the moment its request arrives, before it
waits for a transfer slot, until it has committed or been refused. A start that
hydrates that Worker waits for it first, so the hydrate serves what it publishes
(CONTROL_PLANE.md Section 5). A stop whose final snapshot fails waits for it
too, and keeps the server assigned while it is still in flight, so no write is
let through for it to lose to (issue #4004, CONTROL_PLANE.md Section 5.1). The
count is per process and keeps nothing once the
uploads it counts have left, so a deleted server leaves no entry behind.

This is what keeps the guard's same-Worker allowance safe. A publish whose base
is older than the store's generation is let through when the store's marker
names the same Worker as its publisher, and that is safe while the Worker's
scratch descends from the world `current` holds: it holds unless a hydrate of an
older generation replaced the scratch since, or the Worker's host lost power after
a pack and before the Worker made the packed tree durable
([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1). The lags that reach the
allowance:

- A lost publish response. The Worker's marker reads the generation before,
  but its scratch is the tree it published, or newer. The commit stamps the
  base that publish declared (Section 2), so a start on that Worker in the
  same registration skips the hydrate rather than parking that scratch aside
  (issue #4005, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1).
- The Worker's own upload committed after its command ended, at its transfer
  deadline or across a Worker restart. A start that hydrates that Worker waits
  for the commit, so the hydrate serves it, and a start that skips the hydrate
  runs on the tree the upload packed, or a newer one, unless the Worker's host
  lost power since the pack: the Worker makes the packed tree durable only once
  the publish's answer reaches it, so its working set can then be older
  ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1).
- The Worker's own commit whose bump landed and whose flip failed (issue
  #4495, Section 2). The marker names the Worker at the new generation, with
  the base its publish declared, while `current` still holds the world from
  before the commit. The Worker got no success answer, so its marker still
  reads that base, and its scratch is the tree it packed, or newer, which
  descends from the world `current` holds. Its next publish declares that base
  and is let through. A start on that Worker skips the hydrate on the same
  stamp when the API recorded its held generation in its current registration
  (Section 2).
- Never a restore or an at-rest edit: both stamp an API publisher, so a stale
  publish after one is refused as a different publisher's, and the next start
  hydrates. Neither runs while a Worker is still assigned (issue #3998), so a
  stop's final snapshot does not publish over one. The assigned-Worker exemption
  still lets one through in a single case: a restore or edit made after the
  release, then a start that adopts a live instance from before it. A start
  whose own hydrate is refused records that as a `server:adopt_instance` audit
  row (issue #4004, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5).

An unknown publisher on either side, a publish that names no Worker or a store
marker that records no publisher (`current_publisher`, Section 3.1), leaves the
stale-base refusal nothing to compare, so that refusal lets the publish through.
A publish that names no Worker, whatever base it declares, is still refused
before the upload while the server's assigned Worker awaits a hydrate
(`409 publisher_awaiting_hydrate`), and the guard lets it through at any other
time. The commit's re-check of the generation applies to it all the same.
CONTROL_PLANE.md Section 5 lists what the start's wait does not cover.

**JAR posture.** The resolved server JAR reaches the Worker as part of hydrate
(ARCHITECTURE.md Section 7.3): `StartServer` ensures the resolved JAR is in the
content-addressed pool before placement and records its content key on the
`server` record (in the `config` JSONB blob, key `resolved_jar_sha256` — DATABASE.md
Section 7 has no dedicated JAR column), and the hydrate endpoint **injects** that
JAR into the working-set tar at the conventional `server.jar` relpath. The JAR is
*omitted when not present* (no resolved JAR recorded, or the recorded JAR not
in the pool), so a working set with no resolved JAR is sent alone. The injection
prepends a single tar member to the working set's members; when there is a resolved JAR but no published snapshot, the body is
a tar carrying just `server.jar` (a `200`, not the `204` of the nothing-to-send
case) so the Worker can still launch.

A hydrate is the only way a JAR reaches the Worker, so a JAR update waits for
the next one (issue #4046). `StartServer` records the new key on the row before
the generation-gated skip ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1)
decides. A start that reuses a retained working set, at `held >= store` or at
the base of the Worker's own publish of the store's generation (issue #4005),
runs the `server.jar` that set already holds, because hydrating would roll back
the newer world it keeps (issue #1676). A hydrate that lands records the key it
delivered as well (`delivered_jar_sha256`, issue #3891), and every start that
skips the hydrate while the resolved key differs from it logs a warning, so a
failed or skipped hydrate does not hide the change. A row with no delivered key
yet (no hydrate has landed since the key was added) logs none. The recorded JAR
arrives with the first start that hydrates: once the set is gone (a clean stop's
final snapshot removes it), on another Worker, or after a store write (a backup
restore, an at-rest edit) moves the store past the held generation. A publish
from the running set does not bring one, because the Worker declares the
generation it published and `held` still equals `store`, and one whose answer
was lost leaves the stamp naming that Worker's publish from what it holds. No boundary rests on
this: the server's own code can already rewrite the `server.jar` in its
bind-mounted working set ([`SECURITY.md`](SECURITY.md) Section 6).

The version catalog lists/resolves vanilla (Mojang
manifest), Paper (PaperMC API), fabric (meta.fabricmc.net), forge (the Forge
Maven + promotions feed), and neoforge (the NeoForge Maven). Forge and NeoForge
resolve to
the *installer* JAR, injected into the working set at `server.jar` like the other
types; the worker runs `--installServer` on first start, so the same hydrate
mechanism serves it. The fabric server launcher JAR has no upstream checksum, so
it is pooled content-addressed by its own SHA-256 without source-digest
verification; vanilla (SHA-1), Paper (SHA-256), forge (SHA-1, the installer's
sibling `.sha1`), and neoforge (SHA-256, the installer's sibling `.sha256`) are
verified against their published digest before pooling.

**Proven-complete gate (FR-DATA-6).** The snapshot endpoint is the gate, not
`commit_snapshot`, which cannot tell a complete transfer from a partial one
(Section 4.1). The signal is the HTTP
`Content-Length`: the snapshot endpoint refuses a body with no length, and after
streaming the body into staging it verifies the streamed byte count equals
`Content-Length`. On any mismatch (or a mid-transfer failure / client
disconnect) it `abort`s the staging area and the prior authoritative copy is
untouched — a partial upload is **never** published. The Worker sets the length
from the tar it buffered, so the count matches a complete upload exactly.

**Worker side.** The Worker's `DataTransfer` client (Go) does the byte movement
off the gRPC stream: hydrate = GET + stream-unpack into the instance working dir
(members path-sanitized — absolute paths, `..`, and symlink/hardlink members are
rejected, as the API's fs adapter rejects them when it takes an archive in. A
working set is plain files and directories on every leg: the Worker packs
nothing else, and neither backend holds or gives out a link member — the fs
adapter refuses one at snapshot and restore and writes any link its store holds
regardless as a regular file (hard link) or leaves it out (symlink), and an
object has no way to be one, issue #3371), and the unpack refuses, before its
swap, a body that does not end at the tar end-of-archive marker, issue #4812;
snapshot = pack the
working dir into a tar and POST it with a `Content-Length`. Only the `204`
above counts as a publish, and neither call follows a redirect, since no URL
the API hands the Worker answers one: a redirect, or a `200` page from
something in front of the API, fails the transfer, so a stop's final snapshot
answered that way keeps the scratch (issue #6419). Before packing, the
Worker runs a structural region fsck over the working set: if any
`.mca` file is found corrupt, the snapshot is refused at source with a
`TRANSFER_FAILED` outcome whose message reads `snapshot refused: <n>/<total>
region files corrupt (e.g. <file>: <reason>)` — a clear failure with no wasted
tar+upload — rather
than shipping a corrupt set the API gate (the `422` above) would reject after a
full round-trip. A fsck I/O error is best-effort (logged, transfer proceeds) so
the fsck never wedges a snapshot; the API integrity gate is the correctness
guarantee.

The refusal names itself on the wire (`TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT`,
[`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 7; issue #900), so the API
records `working_set_corrupt` on the server when a periodic snapshot or a stop's
final snapshot answered in time carries it, and when its own gate answers
`422 working_set_corrupt`. It is the same server condition as Section 4.5's,
with no file names, and the next publish that commits clears it. The server's
page shows it with its recovery ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section
6.4): **if the world has not been recovered yet, stop the server; a platform
administrator then recovers the world, after which the server can start again**
(Section 4.7). The notice stays after that recovery until a publish commits, so
its text holds both before and after it (issue #4810). A check of the set at rest, the stop's final
snapshot's or else the next hydrate's or launch's, records it torn, so the Worker that
holds it refuses the server's next hydrate and launch: a backup restore and a start no longer replace the corrupt scratch, which may
hold progression the store lacks (issue #3204). The API marks the server held on that
Worker too, and then sends no start of it to any Worker until a platform administrator
has recovered the world and cleared the mark (Section 4.7, with the cases it misses). A late
final-snapshot result does not record the condition, though its release marks the server.
Nor does an on-demand snapshot, whose
backup already fails in front of the operator; the next periodic snapshot does.

**The Worker's generation marker reaches the disk after its tree.** The Worker
records the generation a transfer leaves its working set at (the
`X-Working-Set-Generation` above) in a `.mcsd_generation` marker in the
working-set root and advertises it at registration, where the skip-hydrate gate
reads it (CONTROL_PLANE.md Section 4.1). A marker newer than the tree on disk makes
that gate boot an older world, whose next snapshot then publishes it over newer
data. So the marker is made durable (written under a temporary name, fsynced,
renamed, its directory fsynced) only once the tree it names is durable (issue
#3999):

- A hydrate fsyncs each file it unpacks and every directory of the tree before the
  rename that swaps the tree in.
- A running-id snapshot, once its upload has published, removes its spool and
  then syncs the filesystem the working set lies on (`syncfs(2)`) before it stamps
  the new generation. Where `syncfs` is unavailable (`ENOSYS`, or `EPERM` from a
  seccomp profile), it fsyncs every regular file and directory of the tree
  instead. A sync that fails leaves the marker at its older generation: the
  publish stands, the snapshot declares no held generation, and the next start
  hydrates.
- A stopped-id snapshot writes no marker; it removes the scratch.

What the marker needs is a durable tree no older than the generation it names,
not the packed state exactly. So the sync runs after the upload, outside the
save-off window, while the server writes again: it flushes everything the tree
held at the pack together with what the server wrote since. The spool is unlinked
before it, so the sync drops the spool's pages instead of writing them; it still
flushes whatever else is dirty on that filesystem. Writes after the sync are not
synced, so a power loss can still tear them; the boot region fsck is what catches
that (CONTROL_PLANE.md Section 4.1).

The guarantee holds only where `syncfs` makes one, so the scratch directory must
sit on a **local filesystem**: not FUSE, which need not pass the sync on to its
daemon, and not a network filesystem. `syncfs` reports a writeback error only
from **Linux 5.8** on; on an older kernel a write the disk refused can go
unreported, and the marker then advances over it. `syncfs` also waits on
everything else dirty on that filesystem, so a scratch that shares it with the
store or Postgres waits on their writeback too; a separate filesystem is
recommended ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 3). Each
successful sync logs `snapshot made the working set durable` at `INFO` with its
duration as `sync_ms`, and with how long the quiesce's RCON commands took as
`save_off_ms`, `save_all_ms` and `save_on_ms`, each being any wait for another
RCON command to the same server to finish (the Worker sends one at a time per
server) plus the command's own round trip.

**The Worker believes only a marker it signed.** The working-set root is
writable by the server's own code, so the marker's value is authenticated
(issue #3349). The Worker writes it as `v2 <generation> <mac>`, where `<mac>`
is HMAC-SHA256, in hex, over the server id followed by the generation as eight
big-endian bytes. Both writers sign: the hydrate, which writes the marker into
the unpacked tree before swapping it in, and the running-id snapshot's stamp.
Every reader verifies: the boot
held-set scan, the scan before each registration, and the snapshot's base
generation. A marker that does not verify reads as generation 0, which makes
the next start hydrate. That covers a bare number (every marker written before
this format, or one written by hand), a marker copied from another server's
working set, and one whose generation was edited. The Worker logs
`generation marker failed verification` at `WARN`, once per server until the
Worker next signs a marker for that server, so a forgery after a genuine
stamp is warned about again. A genuine older marker of the same server can
only name a generation the Worker really stamped, which is never above the
store's, so replaying one also leads to a hydrate. The marker is read
strictly: single spaces, the generation in decimal without leading zeros, the
MAC in lowercase hex, and nothing before or after.

A marker that does not verify is also the base generation the server's next
snapshot declares: 0, so the Worker sends no
`X-Working-Set-Base-Generation` and the publish-time stale-base refusal
(`409 stale_generation`, issue #847) cannot fire for that publish. That is the
same as with an absent marker. The assignment fences
(`publisher_awaiting_hydrate`, `publisher_not_assigned`) still apply.

The key is 32 random bytes at `<worker.scratch_dir>/.generation-key`, mode
`0600`. It lies outside every `<id>` directory, so no container can read it, and
it shares the scratch volume's lifetime, as the markers do. The Worker creates
it on its first boot and reads it back at every later one. It writes the key in
full under a temporary name, fsyncs it, and links it into place, so the key's
name never holds a partial key. Each scratch root belongs to exactly one Worker
process, which also keeps its `worker-id` there. Two Workers sharing one are
unsupported, and nothing enforces it: they can each publish the other's key,
which leaves markers that read as 0 or an unusable key.

- **Losing the key** (a wiped or replaced file, a restored scratch volume
  without it) invalidates every marker on that Worker. The next boot creates a
  new key, and each held server hydrates once. A retained working set holding
  unpublished progression is replaced by the store's copy; the hydrate parks the
  replaced tree aside as it does any other (Section 4.6).
- **An unusable key** is one the Worker cannot use: something at its name that
  is not a regular file of exactly 32 bytes, a key it cannot read, or no key and
  none it could create. The Worker logs an `ERROR` naming the path and the
  remedy, and keeps running. It believes no marker, so every registration
  advertises each held server at generation 0, which makes its next start
  hydrate. It never replaces the key, so the file stays as it was for
  inspection. It still writes markers, which keeps the launch guard satisfied,
  but declares no held generation to the API. Within one session the API may
  still skip a later start's hydrate on the store generation it read for the
  hydrate before. Every snapshot from that Worker declares base 0, so the
  stale-base refusal above cannot fire for any of its publishes. The remedy
  depends on the cause:
  - *Something that is not a key* (a link, a directory, a file of the wrong
    size): remove it and restart the Worker. The new key it creates costs the
    cost above.
  - *A key the Worker cannot read* (permissions, an I/O error): restore access
    and restart the Worker. Every marker signed under that key verifies again,
    and nothing hydrates.
  - *The key could not be created* (the scratch root is not writable, or the
    disk is full): fix the cause and restart the Worker. Usually there is no
    file to remove. If the attempt got as far as publishing the key, for
    example when only the directory fsync after the link failed, the restart
    reads that key back.
- **Upgrading** a Worker from a version that wrote bare-number markers
  invalidates every marker in the same way, and costs more than one hydrate per
  server for the servers that are running at the time:
  - A Worker restart stops every server it runs. Before this change, a server
    whose marker matched the store's generation was started again on its own
    working set. On the upgrade boot every marker reads as 0, so each server is
    hydrated from its last published snapshot instead. It loses what it wrote
    since then: up to one snapshot interval of play
    (`snapshot.default_interval_seconds`, 3600 s by default). It is also down
    for longer: its re-dispatch waits out `reconciler.grace_seconds` (660 s by
    default) rather than `reconciler.held_start_grace_seconds` (90 s), which
    only a server held at the store's generation gets
    ([`CONFIGURATION.md`](CONFIGURATION.md)).
  - The replaced working set is parked at `.displaced-<id>` only while that slot
    is free (oldest-wins, Section 4.6), and the server's next successful
    snapshot reclaims it. It is a short-lived recovery copy, not a backup.
  - To avoid the loss, stop every server before upgrading the Worker. A stop
    publishes the server's final snapshot and removes its scratch, so nothing
    is held when the new Worker boots. That holds only when the final snapshot
    publishes. One the Worker refuses `BUSY` or `UNAVAILABLE` keeps the server
    assigned, so nothing hydrates over its working set until a release. The
    upgrade's restart is a drop: back within `reconciler.grace_seconds`, the
    Worker gets the snapshot retried, which declares no base generation since
    its marker reads 0; past it, the server is released without the snapshot
    ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6). A stop of it while
    the Worker is down releases nothing (issue #4111). One that fails any
    other way, such as `TRANSFER_FAILED`, releases the server and keeps the
    working set (Section 4.6), and the upgrade then hydrates over it, unless
    the set is torn, which the Worker keeps in place (Section 4.7); the
    server's page shows that failure (`final_snapshot_failure`). So check
    that no stopped server is still assigned to the Worker, and that no `<id>`
    directory is left in the scratch root, before upgrading. Alternatively,
    take an on-demand backup of each running server just before the upgrade:
    for a running server it publishes a quiesced snapshot first (Section 3.3).
  - Rolling the Worker back to a version from before this change costs the
    same again: that version reads a `v2` marker as no generation at all.

**One region rule set, applied everywhere.** The structural fsck and
the API integrity gate run **one rule set** at every gate — no source-keyed mode
split. MC 26.x pads region files to a 4096-byte sector boundary only on
shutdown/close, so a **running** (even quiesced) world legitimately keeps an
**unpadded tail** — the last chunk ends mid-sector and the file size is not a 4096
multiple (the trailing chunk is complete and decompresses cleanly). The rule
accepts that unpadded tail and applies a
**byte-precise** per-chunk bound (`offset*4096 + 4 + length <= size`): a trailing
chunk whose declared length overruns the real EOF is still corrupt, an entry
pointing at/past EOF is `sector_out_of_bounds`, a severed prefix is a short-read
`truncated_chunk`. A chunk's declared length must also fit the sectors its
location entry lists (`length <= sector_count*4096 - 4`): a length that runs past
them is a torn header, `truncated_chunk`. A sector count of 255 is exempt.
Forge for Minecraft 1.12.2-1.14.4 saves a chunk of more than 255 sectors with the
count capped at 255 and the real length in the chunk's length field, so at 255
only the EOF bound applies. The rule judges each entry alone and never compares
entries, so a torn length at count 255 that still ends inside the file passes.
Alignment is retained as a signal only for the
**sub-header-size** case (a non-zero size below the two 4096-byte header sectors is
a torn save, reported `not_4096_aligned`). A 0-byte file is an empty container
(healthy).

**Why no source-keyed split.** The alternative is to split the rule by snapshot
**source**: assume a **stopped** world is 4096-padded, so a non-4096 size there is
a torn save (strict), while a running source runs the byte-precise rule (live),
with the source declared via a request header. That `stopped => 4096-padded`
invariant **does not hold**: a sweep-stop timeout, SIGKILL, OOM, crash, or host
loss can leave a stopped world's regions unpadded, and a strict rule would then
refuse the **stop-leg checkpoint exactly when it is the last chance to capture the
world** (a running server the orphan sweep stops on a timeout can keep several
regions unpadded after the stop, and the pre-pack fsck would refuse the stopped-id
snapshot with `not_4096_aligned`). Strict adds detection power **only** under that
invalid invariant, so there is one rule set and no source header. Every gate — the
Worker's pre-pack fsck on either path, the API publish gate,
`create_backup_from_current`, `restore_backup`, `check_current_health`,
`check_backup_health`, and the integrity-sweep fscks — runs the single rule set
(on the object backend `check_current_health` checks no region at all, Section
7.3), so a legitimately unpadded set committed into `current/` (or any archive
derived from it) is never falsely rejected.

Because `check_backup_health` runs the single rule set and the sweep rewrites the
health column every pass, a quarantine is not sticky: a backup whose recorded
quarantine rests **only** on `not_4096_aligned` while all referenced chunk extents
lie within EOF — a shape the single rule set accepts — is marked HEALTHY on the
next sweep. This rescue is intentional: such a backup is loadable content, and the
realistic torn shapes stay caught (a location entry at/past EOF →
`sector_out_of_bounds`; truncation severing a referenced chunk → byte-precise
`truncated_chunk`/short-prefix).

Transport
security
(CA bundle / mTLS / dev-insecure) mirrors the control channel
(CONFIGURATION.md Section 6.1). The session routes every server-scoped command —
hydrate/snapshot as well as lifecycle/file commands — to a per-server lane off
the receive loop: one server's commands run serially (start/stop never
interleave; only a console line or a join runs beside a snapshot,
CONTROL_PLANE.md Section 4.2), but distinct servers' lanes run concurrently.
Lifecycle, transfer and file commands also share a small Worker-wide
concurrency cap, so they can wait for a slot behind other servers' work: while
slow transfers or graceful stops hold every slot, even a file listing on an
idle server waits. Only the commands that CONTROL_PLANE.md Section 4.2
exempts, such as a console line (`ServerCommand`) or a join (`TunnelDial`),
take no slot.

**Lifecycle wiring (FR-DATA-4).** `StartServer` hydrates before the launch (the
API issues a hydrate trigger, then `StartServer`). A stop takes the final
snapshot **before** it releases the Worker assignment: the API
issues the stop, then — once the Worker confirms the process is gone — records
observed=stopped, issues the snapshot trigger, and only then clears the
assignment. Holding the assignment across the snapshot is what keeps a release
from discarding a capturable working set: a start racing the in-flight upload
finds the server still assigned and 409s on its unassigned-only
compare-and-set instead of re-placing it on a different Worker that would
hydrate the pre-snapshot generation. Scratch is reclaimed only after the
snapshot publishes.

The snapshot does not decide the stop's outcome, but it does decide the
release:

- **Success, or a failed or unsent snapshot** that is not a refusal below — the
  assignment is cleared (the
  `SERVER_NOT_FOUND` path additionally requires that the same call established
  the row is at rest under this Worker; a convergence write beaten by a fresher
  report holds instead). A failed result is logged loud because nothing retries
  it, and the release records it on the server (`final_snapshot_failure`,
  [DATABASE.md](DATABASE.md) Section 7; issue #3977), but publication is
  unconfirmed: a later cross-worker
  re-placement may lose progression since the last periodic snapshot
  (#845/#847). Before recovery, inspect authoritative Storage's current snapshot;
  the result carries no publication receipt and cannot distinguish a failed
  publish from a lost publish response ([CONTROL_PLANE.md](CONTROL_PLANE.md)
  Section 5.1). The stop already succeeded and the server is down, so the release
  still proceeds. The deliberate exception is the Worker's
  `working_set_absent` refusal: it holds no working set for the id, so there was
  nothing to capture and the line is INFO, not loss.
- **The snapshot dispatch timed out, or the task waiting on it was cancelled**
  (the reconciler's at API shutdown, for example; a client that disconnects does
  not cancel it) — the assignment is HELD. The Worker session is healthy and the
  transfer is still
  uploading (the control plane has no command-cancel, so abandoning the pending
  result signals nothing to the Worker: it uploads to completion and may publish
  late); releasing would reopen the very race above, whereas an upload that
  lands while the row is still held publishes against the base the Worker's
  generation marker records.
  The Worker's late `CommandResult` releases the hold as soon as the upload
  settles, unless it is a refusal below, and the reconciler is the backstop
  once the stop grace lapses.
- **The Worker refused the snapshot `BUSY` or `UNAVAILABLE`** — the assignment
  is HELD, and the refusal is recorded on the server (issue #3697). The Worker
  packed nothing and still holds the working set the snapshot owes: a release
  would let a start place the server elsewhere, or an at-rest write advance the
  store, and lose it. The reconciler retries the snapshot until one settles
  otherwise, and a holder of `server:stop` can release the server without it
  ([CONFIGURATION.md](CONFIGURATION.md) Section 5.6). A retry that times out or
  meets a session end keeps the refusal recorded, and a stop while the Worker
  is not connected releases nothing (issue #4111).
- **The Worker's session ended**, before or while the snapshot ran, or a fast
  reconnect retired it — the assignment is HELD too (issue #3981). Nothing is
  uploading, but the Worker may be back with the working set, and releasing
  would leave it orphaned in that Worker's scratch while a start placed the
  server from the older store. The reconciler takes the snapshot once the
  Worker is back, or releases the server a grace after the drop
  ([CONFIGURATION.md](CONFIGURATION.md) Section 5.6).

Wherever a final snapshot is taken, it precedes the clear: on the graceful
`StopServer`, on the reconciler's `redispatch_stop` replay of it, on the
`SERVER_NOT_FOUND` release those two share when the Worker holds no live
instance for the id (that is the answer a Worker gives for a
*crashed* instance, whose retained scratch still holds the crash-window world),
and on the reconciler's stale-assignment arm for a stopped or crashed server
whose Worker is still connected. The remaining legs of that
arm release with **no** snapshot at all: a disconnected Worker cannot be asked
for one, and an `unknown` or `stopping` row may still have a live process, so
there is no settled working set to capture. A `HydrateTrigger` is only valid for
a stopped server (refreshing a running server's working set would corrupt live
state).

---

## 9. Design decisions

Each records the decision, alternatives, and rationale, compactly
(NFR-SCALE-1: thorough, not bloated). Decisions already stated inline — the
copy-on-write version scheme (Section 5) and the per-family publish mechanism
(Section 4.2) — are not repeated here.

### 9.1 Per-Community → per-server namespacing; JARs shared

**Decision.** Authoritative data is namespaced `communities/<id>/servers/<id>/`;
JARs live in a single shared, content-addressed `jars/` pool (Section 2).

**Alternatives.** (1) Flat per-server with the Community recorded only in the DB.
(2) Per-Community JAR pools.

**Rationale.** Community is the isolation unit (Section 6.2); making it the
top-level namespace makes isolation visible in the layout, scopes
path-traversal containment to a server root, and makes per-Community operations
(e.g. provisioning teardown) a single-prefix operation. JARs carry no Community
data and are reused across servers (FR-VER-3), so a shared content-addressed pool
deduplicates by construction; per-Community pools would store the same vanilla
JAR many times.

### 9.2 Atomicity enforced by `Storage`; state preconditions by the application

**Decision.** `Storage` guarantees atomic publish and traversal safety
unconditionally. Server-state preconditions (e.g. "restore requires a stopped
server", FR-BAK-4) are enforced by the **application layer**, not by `Storage`.

**Alternatives.** Make `Storage` state-aware (pass server state, refuse unsafe
ops).

**Rationale.** `Storage` has no notion of server runtime state (that lives on the
Worker / in the API records); injecting it would couple the Port to lifecycle
concerns and the control plane. The REQUIREMENTS.md Section 6.9 policy is a
business rule and belongs in the use case. `Storage` stays a pure store:
always-safe primitives,
no policy.

### 9.3 The Port hides the data-plane transport

**Decision.** `Storage` exposes streams and a publish handshake (Section 3.1);
the API↔Worker transfer wire format is the data plane (Section 8), not part of this
Port.

**Alternatives.** Fold the transfer protocol into `Storage`.

**Rationale.** Keeps `Storage` about the authoritative store and lets the data
plane evolve (chunking, resumable transfer, delta sync — FR-DATA-5)
without changing the store contract. The two meet at the stream boundary only.

### 9.4 Backups are whole-working-set archives, not Storage-internal links

**Decision.** A backup is a self-contained archive (Section 3.3), independent of
any Worker and of the current `current/`.

**Alternatives.** Backups as references/snapshots-in-place sharing data with
`current/` (copy-on-write clones).

**Rationale.** FR-BAK-2 requires a backup to be a retained snapshot that does not
depend on a specific Worker; self-containment also means a backup survives
deletion of the live working set and restores cleanly via the same atomic-publish
path. In-place clones would couple a backup's integrity to the live copy's
lifecycle and are backend-specific (not all backends offer cheap clones).

### 9.5 Out of scope (not implemented)

- **A sweep-side guard for long multipart uploads.** The recovery sweep runs at
  API startup and then periodically (Section 4.3), and its spool / multipart
  reclaim paths apply the 1 h age threshold so a periodic pass does not eat a
  live write's temp spool. That threshold is *not* fully safe for a long-running
  multipart upload: unlike an fs spool's mtime — which advances as the write
  progresses — the S3 `Initiated` timestamp is fixed at create time and never
  refreshes, so a legitimate upload still streaming past the 1 h threshold *can
  be aborted mid-flight* by a periodic sweep pass (a startup-only sweep cannot
  collide with a live upload; a periodic one can). The failure is loud, not
  silent — the upload's next `upload_part`/`complete` gets `NoSuchUpload`, which
  surfaces as the backup error and **must be retried** (`upload_multipart`'s
  cleanup routes through the *translated* idempotent abort, so a
  complete-vs-abort race makes that cleanup a no-op and the original error is
  not masked). No in-sweep detection of a live upload is provided; the
  mitigation is the daily loop cadence, which keeps the sweep cold so overlap
  with a multipart upload still running after an hour stays rare. The bucket's
  `AbortIncompleteMultipartUpload` rule does not take the sweep's place: compose
  starts nothing that executes it (Section 7.3).
- **Continuous delta sync** (FR-DATA-5) is not implemented; the streaming Port
  shape leaves room for it.

---

## 10. Related documents

| Doc | Relationship |
|---|---|
| [`../REQUIREMENTS.md`](../REQUIREMENTS.md) | Source of truth: Sections 6.8–6.12, FR-DATA-1…7, FR-FILE-3, FR-FILE-4, FR-BAK-*, FR-VER-3. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | `Storage` Port placement (Section 5.1), layering and edge wiring (Section 2), naming (Section 6), the running-server file-access decision (Section 7.2) that bounds this Port's file ops to the stopped-server case. |
| [`DATABASE.md`](DATABASE.md) | The metadata indexing the blobs this document lays out (`Server`, `Backup`). Blob layout is here; metadata tables are there. File versions have no metadata table — they are storage-only (DATABASE.md Section 8). |
| [`CONFIGURATION.md`](CONFIGURATION.md) | The runtime keys that select the backend family and tune snapshot interval / version-retention count. This document defines *what* is selectable; `CONFIGURATION.md` names the keys. |
