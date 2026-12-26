"""Admin command to fsck/quarantine existing backups & snapshots.

A one-shot maintenance pass over stored artifacts, which the integrity gates check
only when a backup is created or restored. This command
explicitly runs the :class:`IntegritySweep` use case — it is *not* run on boot (an
extract-per-archive scan is heavy).

It wires the same adapters the app composes (config-selected ``Storage``, the
servers ``UnitOfWork``, the audit recorder) against the live database and store,
enumerates every server (or one with ``--server <uuid>``), and prints the summary.

Usage::

    cd api && uv run python -m mc_server_dashboard_api.integrity_sweep_cli
    cd api && uv run python -m mc_server_dashboard_api.integrity_sweep_cli \
        --server <server-uuid>

Configuration (database URL, storage backend, log level and format) is read from
the environment, the same ``MCD_API_*`` settings the API server uses, and the
command logs through the API's handler.

The sweep runs only while the store owner marker names this database's installation
(STORAGE.md Section 4.3), since a store that is not this database's, or an fs root
whose mount dropped, answers NotFound for every archive, and the sweep would mark
every backup unreadable. The marker is checked before the pass and again before a
missing archive marks its backup.

Exit status: 0 when the pass completed; 1 when the object store could not serve an
archive read or the store owner marker could not be read; 2 on a bad argument or
configuration, or when the store is not marked for this database, with one line; 3
when the database failed or a server's lifecycle lock was lost. The database fails
when it refuses a connection, at the start or mid-pass, when it does not answer
within ``database.connect_timeout_seconds`` or
``database.statement_timeout_seconds``, or when the driver raises an error
(SQLAlchemy ``DBAPIError``, such as a dropped connection or a terminated backend).
A 1 or a 3 stops the pass with a one-line message: verdicts already written this
run are committed, and the sweep is safe to re-run.
``log.level=debug`` logs the traceback of a 3. Any other error, a full disk on
the store for one, ends in a traceback, and Python exits 1 for it too, so a 1
alone does not prove a store outage.

``--delete-dangling`` runs :class:`DeleteDanglingBackups` instead of the sweep: it lists
the backup rows whose archive the store reports missing,
with a HEAD per row rather than a full read, and deletes nothing. ``--apply``
deletes the rows it lists, each audited as ``backup:delete_dangling``. It deletes
the row only and sends the store no archive delete, so a NotFound
that was false leaves the archive in the store, with no row. It runs only while
the store owner marker names this database's installation (STORAGE.md Section
4.3), since a store that is not this database's answers NotFound for every row.
The marker is checked before the pass and again before each deletion.
``--server`` scopes it the same way::

    cd api && uv run python -m mc_server_dashboard_api.integrity_sweep_cli \
        --delete-dangling [--apply] [--server <server-uuid>]

The marker check does not catch three cases, in which a HEAD answers NotFound
for an archive that exists while the marker names this installation: a subtree below the
fs root that goes missing while the root's marker
still reads, such as a mount or a symlink of its own under ``communities/``; a
store that is away for a row's HEAD and back for the marker read; and a store
that carries this installation's marker but is not the API's, such as the old fs
root after a move to the object backend, which needs a configuration other than
the API's. The row is then deleted and its archive kept. Review the dry run's
list before ``--apply``.

Its exit status keeps the meanings above: 0 when the pass completed; 1 when it
completed but skipped a row the store could not answer for (an outage, a
timeout), or when ``--apply`` stopped because the store owner marker could not
be read, before the pass or before a deletion; 2 on a bad argument, ``--apply``
without ``--delete-dangling`` among them, on a bad configuration, or when
``--apply`` refuses a store not marked for this database, before the pass or
mid-pass; 3 when the database failed or a lifecycle lock was lost. A stop says
so in one line. Rows already deleted stay deleted, so a re-run is safe.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.app import _build_storage, _resolve_config_file
from mc_server_dashboard_api.audit.adapters.clock import SystemClock as AuditSystemClock
from mc_server_dashboard_api.audit.adapters.recorder import LoggingAuditRecorder
from mc_server_dashboard_api.audit.adapters.writer import SqlAlchemyAuditWriter
from mc_server_dashboard_api.config import (
    DatabaseSettings,
    Settings,
    describe_settings_error,
    load_settings,
)
from mc_server_dashboard_api.core.adapters.database import (
    DatabaseConnectError,
    create_engine,
    create_session_factory,
    is_transient_database_error,
    translate_connect_outages,
)
from mc_server_dashboard_api.core.adapters.installation import read_installation_id
from mc_server_dashboard_api.logging import configure_logging
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.servers.application.backups import (
    DanglingBackups,
    DeleteDanglingBackups,
)
from mc_server_dashboard_api.servers.application.integrity_sweep import (
    IntegritySweep,
    SweepSummary,
)
from mc_server_dashboard_api.servers.domain.backup import Backup
from mc_server_dashboard_api.servers.domain.errors import (
    BackupStorageUnavailableError,
    LifecycleLockLostError,
    StoreNotOwnedError,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.adapters.ownership import (
    FsStoreOwnership,
    ObjectStoreOwnership,
)

_LOG = logging.getLogger(__name__)


def _engine(
    database: DatabaseSettings, *, pool_size: int, max_overflow: int
) -> AsyncEngine:
    """An engine whose connect outage is a :class:`DatabaseConnectError`.

    asyncpg raises a refused connect as the raw ``OSError`` a store read can also
    raise, so ``main`` could not tell a database outage from a disk fault by type. Both
    of the sweep's engines are built here, held to the
    configured connect and statement bounds and pool wait.
    """

    engine = create_engine(
        database.url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=database.pool_timeout_seconds,
        connect_timeout=database.connect_timeout_seconds,
        statement_timeout=database.statement_timeout_seconds,
    )
    translate_connect_outages(engine)
    return engine


def _is_database_failure(exc: Exception) -> bool:
    """Whether ``exc`` means the database failed, which ends the sweep with 3.

    A bare ``OSError`` never does: the fs adapter keeps a full disk or a permission
    fault raw (STORAGE.md Section 7.3), and the database's own connect failure
    and timeout arrive typed (``_engine``). The rest of what the app counts as a
    database outage, and every ``DBAPIError``, can only be the database's.
    """

    if isinstance(exc, OSError):
        return False
    return isinstance(
        exc, DBAPIError | DatabaseConnectError
    ) or is_transient_database_error(exc)


def _database_failure_reason(exc: Exception) -> str:
    """The one-line ``Class: reason`` a database failure is reported with.

    A :class:`DatabaseConnectError` only types the driver's connect error for
    :func:`_is_database_failure`, so the line names that error, one class, as the
    store claim, whose engine leaves it raw, does. ``exc.orig`` is
    the driver's one-line reason; a DBAPIError's own message adds the statement
    and a URL over several lines.
    """

    shown = exc.__cause__ if isinstance(exc, DatabaseConnectError) else exc
    detail = shown.orig if isinstance(shown, DBAPIError) else shown
    return f"{type(shown).__name__}: {detail}"


async def run(settings: Settings, *, server_id: ServerId | None) -> SweepSummary:
    engine = _engine(
        settings.database,
        pool_size=settings.database.pool_size,
        max_overflow=settings.database.max_overflow,
    )
    # The lifecycle lock pins its connection for the whole hold while the sweep's
    # unit of work and audit writer need one of their own, so the lock gets its
    # own engine rather than a slot in the configured pool, leaving that pool
    # whole for the sweep's work. One connection is enough: the sweep holds one
    # lock at a time.
    lock_engine = _engine(settings.database, pool_size=1, max_overflow=0)
    try:
        session_factory = create_session_factory(engine)
        storage, ownership = _build_storage(settings)
        marked = _MarkedForThisDatabase(
            ownership, await read_installation_id(session_factory)
        )
        refusal = await marked.refusal()
        if refusal is not None:
            raise StoreNotOwnedError(refusal)
        sweep = IntegritySweep(
            uow=SqlAlchemyUnitOfWork(session_factory),
            backup_store=StorageBackupStoreAdapter(storage=storage),
            audit=LoggingAuditRecorder(
                SqlAlchemyAuditWriter(session_factory, clock=AuditSystemClock())
            ),
            ownership=marked,
            # The same per-server advisory lock the API's backup delete holds
            # across its two removals: keyed on the server id in
            # PostgreSQL, so it serializes this process against the API's.
            lifecycle_lock=PgLifecycleLock(engine=lock_engine),
        )
        return await sweep(server_id=server_id)
    finally:
        await lock_engine.dispose()
        await engine.dispose()


class _OwnerMarkerUnreadableError(Exception):
    """The store owner marker could not be read, so whose store it is is unknown.

    The message names the read's error.
    """


@dataclass(frozen=True)
class _MarkedForThisDatabase:
    """The ``StoreOwnership`` port for a command that never claims the store.

    The store's own ``refusal`` always refuses in a process that never called
    ``claim``, so this asks whether the marker names ``installation_id``, the
    installation of the database the command was pointed at.
    A marker read that fails, however it fails, raises
    :class:`_OwnerMarkerUnreadableError`: the pass cannot tell whether the
    store is this database's, so it deletes or condemns nothing more.
    """

    ownership: FsStoreOwnership | ObjectStoreOwnership
    installation_id: uuid.UUID

    async def refusal(self) -> str | None:
        try:
            return await self.ownership.refusal_for(self.installation_id)
        except Exception as exc:
            raise _OwnerMarkerUnreadableError(f"{type(exc).__name__}: {exc}") from exc


async def run_delete_dangling(
    settings: Settings, *, server_id: ServerId | None, apply: bool
) -> DanglingBackups:
    """List, and with ``apply`` delete, the dangling backup rows.

    Wired as :func:`run` wires the sweep, the lock on its own engine. An applied
    pass first checks that the store owner marker names this database's
    installation (STORAGE.md Section 4.3), and raises
    :class:`StoreNotOwnedError` otherwise: a store that is not this database's,
    a wrong bucket or fs root, answers NotFound for every row, so the pass
    would delete them all. The pass checks it again before each deletion
    (:class:`DeleteDanglingBackups`). A dry run deletes nothing, so it runs
    without the check.
    """

    engine = _engine(
        settings.database,
        pool_size=settings.database.pool_size,
        max_overflow=settings.database.max_overflow,
    )
    lock_engine = _engine(settings.database, pool_size=1, max_overflow=0)
    try:
        session_factory = create_session_factory(engine)
        storage, ownership = _build_storage(settings)
        marked = _MarkedForThisDatabase(
            ownership, await read_installation_id(session_factory)
        )
        if apply:
            refusal = await marked.refusal()
            if refusal is not None:
                raise StoreNotOwnedError(refusal)
        delete_dangling = DeleteDanglingBackups(
            uow=SqlAlchemyUnitOfWork(session_factory),
            backup_store=StorageBackupStoreAdapter(storage=storage),
            audit=LoggingAuditRecorder(
                SqlAlchemyAuditWriter(session_factory, clock=AuditSystemClock())
            ),
            ownership=marked,
            lifecycle_lock=PgLifecycleLock(engine=lock_engine),
        )
        return await delete_dangling(apply=apply, server_id=server_id)
    finally:
        await lock_engine.dispose()
        await engine.dispose()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mc_server_dashboard_api.integrity_sweep_cli",
        description="Fsck and quarantine existing backups & snapshots (issue #744).",
    )
    parser.add_argument(
        "--server",
        metavar="UUID",
        help="scope the sweep to a single server id (default: every server)",
    )
    parser.add_argument(
        "--delete-dangling",
        action="store_true",
        help=(
            "instead of the sweep, list the backup rows whose archive the store "
            "reports missing; a dry run unless --apply is given (issue #4107)"
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="with --delete-dangling, delete the rows it lists",
    )
    args = parser.parse_args(argv)
    if args.apply and not args.delete_dangling:
        sys.stderr.write("--apply needs --delete-dangling\n")
        return 2

    server_id: ServerId | None = None
    if args.server is not None:
        try:
            server_id = ServerId(uuid.UUID(args.server))
        except ValueError:
            sys.stderr.write(f"invalid --server uuid: {args.server!r}\n")
            return 2

    try:
        settings = load_settings(_resolve_config_file())
    except (ValueError, OSError) as exc:
        # Settings that do not validate, or a config file that cannot be read: one
        # line and the bad-argument status, not a traceback.
        sys.stderr.write(
            f"integrity sweep: invalid configuration: {describe_settings_error(exc)}\n"
        )
        return 2
    # The API's handler, level and format, so the sweep's lines are
    # escaped as the API's are.
    configure_logging(settings.log.level, settings.log.format)
    if args.delete_dangling:
        return _delete_dangling(settings, server_id=server_id, apply=args.apply)
    try:
        summary = asyncio.run(run(settings, server_id=server_id))
    except StoreNotOwnedError as exc:
        sys.stderr.write(
            f"integrity sweep: refusing to judge backups against this store: {exc}. "
            f"Check that the storage settings name the API's store and that it is "
            f"mounted. Verdicts already written this run are committed.\n"
        )
        return 2
    except _OwnerMarkerUnreadableError as exc:
        _LOG.debug("integrity sweep: the owner marker read failed", exc_info=True)
        sys.stderr.write(
            f"integrity sweep aborted: the store owner marker could not be read "
            f"({exc}), so the sweep stopped. Backups already classified this run "
            f"keep their verdict, and it is safe to re-run the sweep.\n"
        )
        return 1
    except BackupStorageUnavailableError as exc:
        # The store could not serve an archive read. The pass stops
        # rather than misclassify — an outage is no verdict about a backup — so this
        # is an expected operator-facing outcome, not a crash. The aborting backup is
        # named in the preceding ERROR log line; the ref is repeated here so the
        # message stands alone.
        sys.stderr.write(
            f"integrity sweep aborted: the object store could not serve the archive "
            f"read for backup ref {exc}. No health verdict was written for it, and "
            f"verdicts already written this run are committed. Re-run the sweep once "
            f"the store is healthy.\n"
        )
        return 1
    except LifecycleLockLostError as exc:
        # The server's lifecycle lock was lost mid-pass, so the pass
        # stopped before the verdict write the lock guarded. Like a store outage
        # this is an operator-facing outcome, not a crash: one line,
        # with the traceback at DEBUG only.
        _LOG.debug("integrity sweep: the lifecycle lock was lost", exc_info=True)
        sys.stderr.write(
            f"integrity sweep aborted: the lifecycle lock on server {exc} was lost, "
            f"so the sweep stopped. Backups already classified this run keep their "
            f"verdict, and it is safe to re-run the sweep.\n"
        )
        return 3
    except Exception as exc:
        # The database failed: it refused a connection, at the start or mid-pass,
        # or dropped one, or a backend was terminated. The asyncpg
        # dialect raises each as the class of its SQLSTATE's class, a backend
        # terminated in flight as OperationalError and an unknown database as
        # ProgrammingError, so no one class covers them and every DBAPIError
        # counts. Any other error is a bug or a standing fault and keeps its
        # traceback.
        if not _is_database_failure(exc):
            raise
        _LOG.debug("integrity sweep: the database failed", exc_info=True)
        sys.stderr.write(
            f"integrity sweep aborted: the database failed "
            f"({_database_failure_reason(exc)}), so the sweep stopped. Backups "
            f"already classified this run keep their verdict, and it is safe to "
            f"re-run the sweep.\n"
        )
        return 3
    print(
        f"servers scanned: {summary.servers_scanned}\n"
        f"backups healthy: {summary.backups_healthy}\n"
        f"backups quarantined (corrupt world): {summary.backups_quarantined}\n"
        f"backups unreadable (archive bytes unproducible): "
        f"{summary.backups_unreadable}\n"
        f"backups dangling: {summary.backups_dangling}\n"
        f"backups skipped (server busy; re-run the sweep to check them): "
        f"{summary.backups_skipped_busy}\n"
        f"snapshots scanned: {summary.snapshots_scanned}\n"
        f"snapshots flagged: {summary.snapshots_flagged}\n"
        f"snapshots not examined (backend does not fsck snapshots at rest): "
        f"{summary.snapshots_not_examined}"
    )
    return 0


def _delete_dangling(
    settings: Settings, *, server_id: ServerId | None, apply: bool
) -> int:
    """Run ``--delete-dangling`` and print what it found; the exit status."""

    stopped = "so the pass stopped. Rows already deleted this run stay deleted, and"
    try:
        found = asyncio.run(
            run_delete_dangling(settings, server_id=server_id, apply=apply)
        )
    except StoreNotOwnedError as exc:
        sys.stderr.write(f"dangling backups: refusing to delete: {exc}\n")
        return 2
    except _OwnerMarkerUnreadableError as exc:
        _LOG.debug("dangling backups: the owner marker read failed", exc_info=True)
        sys.stderr.write(
            f"dangling backups aborted: the store owner marker could not be read "
            f"({exc}), {stopped} it is safe to re-run.\n"
        )
        return 1
    except LifecycleLockLostError as exc:
        _LOG.debug("dangling backups: the lifecycle lock was lost", exc_info=True)
        sys.stderr.write(
            f"dangling backups aborted: the lifecycle lock on server {exc} was "
            f"lost, {stopped} it is safe to re-run.\n"
        )
        return 3
    except Exception as exc:
        if not _is_database_failure(exc):
            raise
        _LOG.debug("dangling backups: the database failed", exc_info=True)
        sys.stderr.write(
            f"dangling backups aborted: the database failed "
            f"({_database_failure_reason(exc)}), {stopped} it is safe to re-run.\n"
        )
        return 3
    print(f"servers scanned: {found.servers_scanned}")
    communities = found.communities
    _print_rows(
        "dangling backup rows (the store reports no archive)",
        found.dangling,
        communities,
    )
    _print_rows(
        "skipped (the store could not say whether the archive exists; re-run "
        "once it is healthy)",
        found.skipped_store_error,
        communities,
    )
    _print_rows(
        "skipped (server busy; re-run to check them)", found.skipped_busy, communities
    )
    if apply:
        print(
            f"deleted: {len(found.dangling)} (each audited as backup:delete_dangling)"
        )
    else:
        print(
            "dry run: nothing was deleted. Re-run with --apply to delete the "
            "dangling rows listed above."
        )
    return 1 if found.skipped_store_error else 0


def _print_rows(
    heading: str,
    rows: tuple[Backup, ...],
    communities: Mapping[ServerId, CommunityId],
) -> None:
    # The community and the storage_ref locate a row's archive without a
    # database query.
    print(f"{heading}: {len(rows)}")
    for row in rows:
        print(
            f"  backup {row.id.value} of server {row.server_id.value}, created "
            f"{row.created_at.isoformat()}, source {row.source.value}, community "
            f"{communities[row.server_id].value}, storage_ref {row.storage_ref}"
        )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
