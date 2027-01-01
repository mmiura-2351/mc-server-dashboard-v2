# Integration tests

These tests exercise the real adapters against a live PostgreSQL database (the
HTTP/DB boundary in the testing pyramid; see
[`docs/dev/TESTING.md`](../../../docs/dev/TESTING.md) Section 5). They run only
when `MCD_TEST_DATABASE_URL` is set; otherwise pytest skips them and the unit
suite stays hermetic.

## `MCD_TEST_DATABASE_URL` is a *base* connection

The variable is the **maintenance/base** connection, not the database the tests
run against. At session start (`tests/conftest.py:pytest_configure`) the suite:

1. creates a fresh `<dbname>_<short-uuid>` database off the base URL,
2. repoints `MCD_TEST_DATABASE_URL` at it for the rest of the session, and
3. drops it on teardown (best-effort, with `WITH (FORCE)`).

This makes parallel runs that share one base URL — e.g. two agent worktrees
pointed at the same local Postgres — collide-proof: each session owns a disjoint
database, so the migrations and resets of one can no longer race another's or
leave it orphan tables (issue #379). The base user must be able to
`CREATE DATABASE`, and `CREATE ROLE` for `test_transient_database_error.py`,
which makes a role with no connection slot.

CI is unaffected: it provisions a fresh Postgres service per run, and the per-run
database derived from that service's URL is just as fresh.

## The schema at head is copied, not migrated, per test

Each test process migrates one more database, `<dbname>_<short-uuid>_template`,
to head the first time a test needs it, and drops it when the session ends. A
test that takes the `migrated_database` or `engine` fixture
(`tests/integration/conftest.py`) gets the per-run database dropped and created
again as a copy of that template, and dropped and created empty again after it.
The tests of a migration, and the others that call `upgrade_to`, run the real
Alembic chain on the per-run database instead.

## Known limitation: cluster-level contention under concurrent runs

The per-session scratch database removes *name collisions* and orphan tables, so
two sessions never touch the same data. It does **not** isolate the shared
Postgres *cluster's* resources (connection slots, shared buffers, disk IO). When
several full suites hammer one local cluster at once, the DB-gated integration
tests — most visibly `test_lifecycle_repositories` / `test_lifecycle_scenarios`
— can throw transient errors that vanish when run in isolation (issue #1373).

This is inherent to sharing one cluster across concurrent runs; a proper fix
(a dedicated cluster per run, or cross-process serialization the Makefile cannot
coordinate) is out of scope here and deliberately not built. If you hit it
locally, point the overlapping run at its own Postgres (a second container on a
different port) or re-run the affected test. CI is unaffected — each run gets its
own Postgres service.

## Running locally

Point at a *scratch* Postgres — never the live deployment database. For example:

```sh
docker run --rm -d --name mcd-test-pg --network host -e PGPORT=5544 \
  -e POSTGRES_USER=mcsd -e POSTGRES_PASSWORD=mcsd -e POSTGRES_DB=mcsd_test \
  postgres:18.6 -c listen_addresses=127.0.0.1 \
  -c synchronous_commit=off -c fsync=off -c full_page_writes=off

cd api
MCD_TEST_DATABASE_URL="postgresql+asyncpg://mcsd:mcsd@127.0.0.1:5544/mcsd_test" \
  uv run pytest tests/integration
```

The same variable, exported, enables these tests in `make api-test` and the
pre-push `make check`; without it the gate skips them.

The container shares the host's network instead of publishing a port, because a
published port (`-p 5544:5432`, including `-p 127.0.0.1:5544:5432`) carries
every byte between pytest and Postgres through Docker's userland `docker-proxy`
process. Under the gate's `-n auto` load on a busy host, that proxy was among the
top CPU consumers while DB-gated tests timed out (issue #2796). On the host
network Postgres listens on the host loopback directly, so no proxy is involved.
`PGPORT` moves it off the default 5432 so it cannot collide with a Postgres
already on the host. `listen_addresses` keeps the fixed-password server off the
host's external interfaces.

The three durability settings are off because nothing in a scratch cluster has
to survive a crash, and durability is what makes the suite's speed depend on the
host's disk (issue #3257). The migration tests run the Alembic chain, and with
`synchronous_commit` on each COMMIT waits for its WAL fsync. On a host under
writeback pressure -- several gates running at once -- that fsync queues behind
every other process's dirty pages: single commits were measured waiting 11-22 s,
so one test's chain could approach the 120 s per-test timeout.
`synchronous_commit=off` stops a commit waiting for the flush, `fsync=off` stops
the cluster forcing its writes (WAL, checkpoints, `CREATE` / `DROP DATABASE`) to
disk at all, and `full_page_writes=off` drops the torn-page protection that only
matters for crash recovery. **Never** copy these flags to a database whose data
matters; a crash can corrupt the cluster.

The suite also turns `synchronous_commit` off on the per-run database it creates
(`scratch_db.py`), which helps a cluster started without these flags but does
not replace them: a commit that drops a relation's files -- every `downgrade`
-- flushes synchronously whatever that setting says, and under the same load
such a cluster still ran into the per-test timeout. `fsync=off` is the flag that
removes the dependency on the disk, and it is a server-wide setting: no
database or session can turn it off for itself. If your scratch container
predates this recipe, recreate it with the flags.

Where Docker's host network is not your machine's own (Docker Desktop without
host networking enabled), publish the port instead and accept the proxy:

```sh
docker run --rm -d --name mcd-test-pg -p 127.0.0.1:5544:5432 \
  -e POSTGRES_USER=mcsd -e POSTGRES_PASSWORD=mcsd -e POSTGRES_DB=mcsd_test \
  postgres:18.6 \
  -c synchronous_commit=off -c fsync=off -c full_page_writes=off
```

The `MCD_TEST_DATABASE_URL` is the same. Leave `PGPORT` and `listen_addresses`
at the image defaults here: the published port forwards to container port 5432
over the container's bridge interface, which a loopback-only listener rejects.
Binding the published port to `127.0.0.1` is what keeps it off the external
interfaces.
