"""Use-case tests for backup retention.

Pins :class:`SetBackupRetention` (validate -> persist -> prune in the background),
:class:`ClearBackupRetention`, and :class:`PruneScheduledBackups`: the prune runs under
the per-server lifecycle lock, reuses the DeleteBackup semantics (archive first,
metadata row last), audits each deletion as ``backup:delete`` with actor ``None``, and
never touches manual / uploaded / event rows. A prune failure never fails the policy
write that triggered it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    BACKUP_DELETE,
    TARGET_BACKUP,
)
from mc_server_dashboard_api.servers.application.backups import (
    ClearBackupRetention,
    PruneScheduledBackups,
    RetentionPrunes,
    ServerBackupStatistics,
    SetBackupRetention,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupNotFoundError,
    BackupStorageUnavailableError,
    InvalidRetentionPolicyError,
    LifecycleLockLostError,
    ServerBusyError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import HeldLifecycleLock
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.servers.fakes import (
    DatabaseOutageError,
    FakeBackupArchiveStore,
    FakeLifecycleLock,
    FakeUnitOfWork,
    SessionTrackingUnitOfWork,
)

_NOW = dt.datetime(2026, 7, 10, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())


def _server() -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=_COMMUNITY,
        name=ServerName("srv"),
        mc_edition="java",
        mc_version="1.21",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _backup(
    server_id: ServerId,
    created_at: dt.datetime,
    *,
    source: BackupSource = BackupSource.SCHEDULED,
) -> Backup:
    return Backup(
        id=BackupId.new(),
        server_id=server_id,
        storage_ref=f"ref-{uuid.uuid4().hex}",
        size_bytes=10,
        source=source,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=created_at,
    )


class _Env:
    def __init__(
        self,
        *,
        store: FakeBackupArchiveStore | None = None,
        uow: FakeUnitOfWork | None = None,
        lock: FakeLifecycleLock | None = None,
    ) -> None:
        self.uow = uow or FakeUnitOfWork()
        self.store = store or FakeBackupArchiveStore()
        self.audit = RecordingAuditRecorder()
        self.lock = lock or FakeLifecycleLock()
        self.prune = PruneScheduledBackups(
            uow=self.uow,
            backup_store=self.store,
            audit=self.audit,
            lifecycle_lock=self.lock,
        )
        self.prunes = RetentionPrunes()
        self.set_retention = SetBackupRetention(
            uow=self.uow, prune=self.prune, prunes=self.prunes
        )
        self.clear_retention = ClearBackupRetention(uow=self.uow)
        self.server = _server()
        self.uow.servers.seed(self.server)
        # One ordered log for the lock, the archive store and the backup repository, so
        # "the deletions fall between acquire and release" is assertable. Aliasing
        # (rather than injecting) covers a caller-supplied store too.
        self.events: list[tuple[ServerId, str]] = []
        self.lock.events = self.events
        self.store.events = self.events
        self.uow.backups.events = self.events

    async def seed_retention(self, retention: dict[str, Any]) -> None:
        # Arrange the PERSISTED policy through the repository's own narrow write: the
        # fake stores a detached copy of the seeded entity, as the adapter does, so
        # assigning to ``self.server`` reaches no row.
        await self.uow.servers.update_backup_retention(self.server.id, retention)

    def seed_backup(self, backup: Backup) -> None:
        self.uow.backups.seed(backup)
        self.store.archives.add(backup.storage_ref)
        self.store.bytes_by_ref[backup.storage_ref] = b"x" * 10


class _SlowDeleteStore(FakeBackupArchiveStore):
    """Holds every archive delete until ``gate`` opens: a slow store."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        await self.gate.wait()
        await super().delete(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


class _ExclusiveLifecycleLock(FakeLifecycleLock):
    """Refuses a hold while another is in progress.

    The advisory lock refuses with :class:`ServerBusyError` once its holder
    keeps it past the bounded wait, as a prune on a slow store does.
    ``acquired`` is set by the first hold; ``holds`` counts the holds granted.
    """

    def __init__(self) -> None:
        super().__init__()
        self.acquired = asyncio.Event()
        self.holds = 0
        self._held = False

    @asynccontextmanager
    async def hold(self, server_id: ServerId) -> AsyncIterator[HeldLifecycleLock]:
        if self._held:
            raise ServerBusyError(str(server_id.value))
        self._held = True
        self.holds += 1
        self.acquired.set()
        try:
            async with super().hold(server_id) as held:
                yield held
        finally:
            self._held = False


async def _background_prunes_done() -> None:
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))


async def test_set_retention_persists_canonical_keep_last_shape() -> None:
    env = _Env()

    policy = await env.set_retention(
        community_id=_COMMUNITY, server_id=env.server.id, keep_last=3
    )

    assert policy.to_json() == {"keep_last": 3}
    assert env.uow.servers.by_id[env.server.id].backup_retention == {"keep_last": 3}


async def test_set_retention_persists_canonical_tiered_shape() -> None:
    env = _Env()

    await env.set_retention(
        community_id=_COMMUNITY, server_id=env.server.id, daily=7, weekly=4
    )

    assert env.uow.servers.by_id[env.server.id].backup_retention == {
        "daily": 7,
        "weekly": 4,
        "monthly": 0,
    }


async def test_set_retention_rejects_invalid_policy_and_stores_nothing() -> None:
    env = _Env()

    with pytest.raises(InvalidRetentionPolicyError):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=0
        )

    assert env.uow.servers.by_id[env.server.id].backup_retention is None


async def test_set_retention_unknown_server_is_not_found() -> None:
    env = _Env()

    with pytest.raises(ServerNotFoundError):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=ServerId(uuid.uuid4()), keep_last=3
        )


async def test_set_retention_cross_community_is_not_found() -> None:
    env = _Env()

    with pytest.raises(ServerNotFoundError):
        await env.set_retention(
            community_id=CommunityId(uuid.uuid4()),
            server_id=env.server.id,
            keep_last=3,
        )


async def test_set_retention_answers_before_the_prune_finishes() -> None:
    # The policy is committed before the prune runs, so the write
    # answers then. A prune of a long backlog on a slow store must not hold
    # the answer past a proxy's timeout.
    store = _SlowDeleteStore()
    env = _Env(store=store)
    env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=1)))
    env.seed_backup(_backup(env.server.id, _NOW))

    async with asyncio.timeout(10):
        policy = await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=1
        )

    assert policy.to_json() == {"keep_last": 1}
    assert env.uow.servers.by_id[env.server.id].backup_retention == {"keep_last": 1}
    assert store.deleted == []
    assert len(env.uow.backups.by_id) == 2
    await env.prunes.aclose()


async def test_set_retention_prunes_in_the_background() -> None:
    # With keep-3, a 4th scheduled backup is pruned once the write has
    # answered, while the manual row survives.
    store = _SlowDeleteStore()
    env = _Env(store=store)
    oldest = _backup(env.server.id, _NOW - dt.timedelta(days=4))
    manual = _backup(
        env.server.id, _NOW - dt.timedelta(days=9), source=BackupSource.MANUAL
    )
    survivors = [_backup(env.server.id, _NOW - dt.timedelta(days=i)) for i in range(3)]
    for backup in (oldest, manual, *survivors):
        env.seed_backup(backup)

    async with asyncio.timeout(10):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=3
        )
        store.gate.set()
        await _background_prunes_done()

    remaining = {b.id.value for b in env.uow.backups.by_id.values()}
    assert oldest.id.value not in remaining
    assert manual.id.value in remaining
    assert all(s.id.value in remaining for s in survivors)
    # The archive went first (idempotent), then the metadata row.
    assert (env.server.id, oldest.storage_ref) in store.deleted


async def test_set_retention_only_if_unset_sets_a_policy_none_was_set_for() -> None:
    # On a server with no policy the precondition holds, so the
    # policy is set and its prune runs in the background as any write's does.
    store = _SlowDeleteStore()
    env = _Env(store=store)
    oldest = _backup(env.server.id, _NOW - dt.timedelta(days=1))
    newest = _backup(env.server.id, _NOW)
    for backup in (oldest, newest):
        env.seed_backup(backup)

    async with asyncio.timeout(10):
        policy = await env.set_retention(
            community_id=_COMMUNITY,
            server_id=env.server.id,
            keep_last=1,
            only_if_unset=True,
        )
        assert store.deleted == []
        store.gate.set()
        await _background_prunes_done()

    assert policy.to_json() == {"keep_last": 1}
    assert env.uow.servers.by_id[env.server.id].backup_retention == {"keep_last": 1}
    assert set(env.uow.backups.by_id) == {newest.id}


async def test_set_retention_survives_a_prune_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The policy write is the operation; the prune is best-effort (the next
    # successful scheduled backup re-prunes). A prune that fails after the
    # write has answered is logged with its server.
    store = _SlowDeleteStore()
    env = _Env(store=store)
    for days in (0, 1, 2):
        env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=days)))
    # The lock is lost after the first deletion, which stops the prune.
    env.lock.checks_before_loss = 1

    with caplog.at_level(logging.ERROR):
        async with asyncio.timeout(10):
            await env.set_retention(
                community_id=_COMMUNITY, server_id=env.server.id, keep_last=1
            )
            store.gate.set()
            await _background_prunes_done()

    assert env.uow.servers.by_id[env.server.id].backup_retention == {"keep_last": 1}
    assert len(store.deleted) == 1
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == (
        f"retention prune after policy write failed for server {env.server.id.value}"
    )
    assert record.exc_info
    assert record.exc_info[0] is LifecycleLockLostError


async def test_policy_writes_during_a_prune_coalesce_into_one_more_prune() -> None:
    # The writes made while a prune runs coalesce into one more prune after it, which
    # applies the newest policy: a prune of their own would find the lock held and be
    # lost.
    store = _SlowDeleteStore()
    lock = _ExclusiveLifecycleLock()
    env = _Env(store=store, lock=lock)
    newest, *older = [
        _backup(env.server.id, _NOW - dt.timedelta(days=days)) for days in range(6)
    ]
    for backup in (newest, *older):
        env.seed_backup(backup)

    async with asyncio.timeout(10):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=4
        )
        await lock.acquired.wait()
        for keep_last in (3, 2, 1):
            await env.set_retention(
                community_id=_COMMUNITY, server_id=env.server.id, keep_last=keep_last
            )
        store.gate.set()
        await _background_prunes_done()

    assert lock.holds == 2
    assert set(env.uow.backups.by_id) == {newest.id}


class _HoldAfterFirstDeleteStore(FakeBackupArchiveStore):
    """Deletes the first archive, then holds the prune until ``release`` opens."""

    def __init__(self) -> None:
        super().__init__()
        self.held = asyncio.Event()
        self.release = asyncio.Event()

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        await super().delete(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )
        if not self.held.is_set():
            self.held.set()
            await self.release.wait()


async def test_clearing_the_policy_during_a_prune_keeps_every_backup_left() -> None:
    # A policy cleared while the prune of a wrong one runs stops that prune before
    # its next deletion.
    store = _HoldAfterFirstDeleteStore()
    env = _Env(store=store)
    backups = [_backup(env.server.id, _NOW - dt.timedelta(days=d)) for d in range(6)]
    for backup in backups:
        env.seed_backup(backup)

    async with asyncio.timeout(10):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=1
        )
        await store.held.wait()
        await env.clear_retention(community_id=_COMMUNITY, server_id=env.server.id)
        store.release.set()
        await _background_prunes_done()

    # The selection is newest-first, so the one deletion took the second-newest.
    assert store.deleted == [(env.server.id, backups[1].storage_ref)]
    assert set(env.uow.backups.by_id) == {b.id for b in backups} - {backups[1].id}
    assert [e.target_id for e in env.audit.events] == [backups[1].id.value]


async def test_raising_the_policy_during_a_prune_keeps_what_it_keeps() -> None:
    # A policy raised while the prune of a wrong one runs applies from that prune's
    # next deletion, to the backups left then.
    store = _HoldAfterFirstDeleteStore()
    env = _Env(store=store)
    backups = [_backup(env.server.id, _NOW - dt.timedelta(days=d)) for d in range(6)]
    for backup in backups:
        env.seed_backup(backup)

    async with asyncio.timeout(10):
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=1
        )
        await store.held.wait()
        await env.set_retention(
            community_id=_COMMUNITY, server_id=env.server.id, keep_last=3
        )
        store.release.set()
        await _background_prunes_done()

    # The first deletion took the second-newest; keep-3 keeps the three newest left.
    assert set(env.uow.backups.by_id) == {b.id for b in backups[0:1] + backups[2:4]}


async def test_clear_retention_nulls_the_policy() -> None:
    env = _Env()
    await env.seed_retention({"keep_last": 3})

    await env.clear_retention(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.uow.servers.by_id[env.server.id].backup_retention is None


async def test_clear_retention_unknown_server_is_not_found() -> None:
    env = _Env()

    with pytest.raises(ServerNotFoundError):
        await env.clear_retention(
            community_id=_COMMUNITY, server_id=ServerId(uuid.uuid4())
        )


async def test_prune_without_policy_is_a_noop() -> None:
    env = _Env()
    env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=1)))

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert pruned == []
    assert env.store.deleted == []
    assert env.audit.events == []


async def test_prune_with_malformed_persisted_policy_is_a_noop() -> None:
    # A persisted policy that fails validation should be impossible (writes
    # validate), but if one slips in the prune skips rather than guesses.
    env = _Env()
    await env.seed_retention({"bogus": 1})
    env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=1)))

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert pruned == []
    assert env.store.deleted == []


async def test_prune_unknown_server_is_not_found() -> None:
    env = _Env()

    with pytest.raises(ServerNotFoundError):
        await env.prune(community_id=_COMMUNITY, server_id=ServerId(uuid.uuid4()))


async def test_prune_keep_n_deletes_archive_then_row_and_audits() -> None:
    env = _Env()
    await env.seed_retention({"keep_last": 2})
    oldest = _backup(env.server.id, _NOW - dt.timedelta(days=3))
    kept = [
        _backup(env.server.id, _NOW - dt.timedelta(days=1)),
        _backup(env.server.id, _NOW),
    ]
    for backup in (oldest, *kept):
        env.seed_backup(backup)

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert [b.id.value for b in pruned] == [oldest.id.value]
    # Archive removed and row gone, in that order: the shared timeline shows the order,
    # which the end state does not.
    assert (env.server.id, oldest.storage_ref) in env.store.deleted
    assert oldest.storage_ref not in env.store.archives
    assert oldest.id not in env.uow.backups.by_id
    assert env.events.index((env.server.id, "delete-archive")) < env.events.index(
        (env.server.id, "delete-row")
    )
    # Each deletion is audited: backup:delete, SUCCESS, actor None (retention
    # prune has no operator behind it), scoped to the community, targeting the
    # pruned backup.
    assert len(env.audit.events) == 1
    event = env.audit.events[0]
    assert event.operation == BACKUP_DELETE
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id is None
    assert event.community_id == _COMMUNITY.value
    assert event.target_type == TARGET_BACKUP
    assert event.target_id == oldest.id.value


async def test_prune_tiered_policy_applies_bucket_selection() -> None:
    env = _Env()
    await env.seed_retention({"daily": 1, "weekly": 0, "monthly": 0})
    today_new = _backup(env.server.id, _NOW)
    today_old = _backup(env.server.id, _NOW - dt.timedelta(hours=3))
    for backup in (today_new, today_old):
        env.seed_backup(backup)

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert [b.id.value for b in pruned] == [today_old.id.value]
    assert today_new.id in env.uow.backups.by_id


async def test_a_pause_in_backups_keeps_the_tiered_restore_points_before_it() -> None:
    # A week of daily backups, three weeks with the server stopped, then the
    # first scheduled backup after the pause, which the schedule runner follows
    # with this prune.
    env = _Env()
    await env.seed_retention({"daily": 7, "weekly": 0, "monthly": 0})
    after_pause = _backup(env.server.id, _NOW)
    before_pause = [
        _backup(env.server.id, _NOW - dt.timedelta(days=i)) for i in range(22, 29)
    ]
    for backup in (after_pause, *before_pause):
        env.seed_backup(backup)

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    # The new backup's day is the 7th, so only the oldest day goes.
    assert [b.id for b in pruned] == [before_pause[-1].id]


async def test_a_tiered_policy_set_after_a_pause_keeps_scheduled_backups() -> None:
    env = _Env()
    scheduled = [
        _backup(env.server.id, _NOW - dt.timedelta(days=i)) for i in range(60, 75)
    ]
    for backup in scheduled:
        env.seed_backup(backup)

    await env.set_retention(community_id=_COMMUNITY, server_id=env.server.id, daily=7)
    await _background_prunes_done()

    assert set(env.uow.backups.by_id) == {b.id for b in scheduled[:7]}


async def test_prune_statistics_reflect_the_pruned_state() -> None:
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    for i in range(3):
        env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=i)))

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    stats = await ServerBackupStatistics(uow=env.uow, backup_store=env.store)(
        community_id=_COMMUNITY, server_id=env.server.id
    )
    assert stats.count == 1
    assert stats.total_bytes == 10


async def test_prune_holds_the_lifecycle_lock_around_its_work() -> None:
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    env.seed_backup(_backup(env.server.id, _NOW - dt.timedelta(days=1)))
    env.seed_backup(_backup(env.server.id, _NOW))

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    # The whole sequence, not the two endpoints: a prune that deleted outside the lock
    # would still acquire and release.
    assert env.events == [
        (env.server.id, "acquire"),
        (env.server.id, "check"),
        (env.server.id, "delete-archive"),
        (env.server.id, "delete-row"),
        (env.server.id, "release"),
    ]


async def test_prune_confirms_the_lock_before_each_deletion_and_stops_once_lost() -> (
    None
):
    # The lifecycle lock can be lost mid-prune; each deletion is
    # preceded by a check, and the first failed check stops the rest.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    first, second = (
        _backup(env.server.id, _NOW - dt.timedelta(days=3)),
        _backup(env.server.id, _NOW - dt.timedelta(days=2)),
    )
    for backup in (first, second, _backup(env.server.id, _NOW)):
        env.seed_backup(backup)
    env.lock.checks_before_loss = 1

    with pytest.raises(LifecycleLockLostError):
        await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert len(env.store.deleted) == 1
    deletion = env.events.index((env.server.id, "delete-archive"))
    assert env.events[deletion - 1] == (env.server.id, "check")
    assert env.events[-2:] == [(env.server.id, "check"), (env.server.id, "release")]


class _FirstDeleteFailsStore(FakeBackupArchiveStore):
    """Fails the first archive delete with a store outage, then deletes normally.

    By call count rather than by ref, so the failure comes before the other
    deletions whatever order the selection returns; ``failed_refs`` names it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1
        self.failed_refs: list[str] = []

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        if self.failures > 0:
            self.failures -= 1
            self.failed_refs.append(storage_ref)
            raise BackupStorageUnavailableError(str(server_id.value))
        await super().delete(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


async def test_a_failed_deletion_does_not_stop_the_rest_of_the_prune(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # One row's failed delete is logged and audited as an error
    # for that row, and the prune goes on to delete the other selected rows.
    store = _FirstDeleteFailsStore()
    env = _Env(store=store)
    await env.seed_retention({"keep_last": 1})
    prunable = [_backup(env.server.id, _NOW - dt.timedelta(days=i)) for i in (1, 2, 3)]
    for backup in (_backup(env.server.id, _NOW), *prunable):
        env.seed_backup(backup)

    with caplog.at_level(logging.WARNING):
        pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    [failed] = [b for b in prunable if b.storage_ref in store.failed_refs]
    others = [b for b in prunable if b is not failed]
    assert {b.id for b in pruned} == {b.id for b in others}
    assert all(b.id not in env.uow.backups.by_id for b in others)
    assert {(e.target_id, e.outcome) for e in env.audit.events} == {
        (failed.id.value, Outcome.ERROR),
        *((b.id.value, Outcome.SUCCESS) for b in others),
    }
    assert len(env.audit.events) == 3
    assert all(e.operation == BACKUP_DELETE for e in env.audit.events)
    [warning] = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and str(failed.id.value) in r.getMessage()
    ]
    assert str(env.server.id.value) in warning
    # The run as a whole reports that it was partial.
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "partial" in r.getMessage()
    ] == [
        f"retention prune of server {env.server.id.value} was partial: deleted 2 "
        "of the 3 scheduled backups it selected; the next run retries the rest"
    ]


async def test_a_row_whose_deletion_failed_is_left_for_the_next_prune() -> None:
    # The failed row keeps both its archive and its row, so the
    # next prune, once the store is healthy, deletes it.
    store = _FirstDeleteFailsStore()
    env = _Env(store=store)
    await env.seed_retention({"keep_last": 1})
    for backup in (
        _backup(env.server.id, _NOW),
        _backup(env.server.id, _NOW - dt.timedelta(days=1)),
        _backup(env.server.id, _NOW - dt.timedelta(days=2)),
    ):
        env.seed_backup(backup)

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    [failed] = [
        b for b in env.uow.backups.by_id.values() if b.storage_ref in store.failed_refs
    ]
    assert failed.storage_ref in store.archives
    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)
    assert [b.id for b in pruned] == [failed.id]
    assert failed.id not in env.uow.backups.by_id


class _SessionObservingStore(FakeBackupArchiveStore):
    """Records, at each size probe, whether a unit-of-work block is open."""

    def __init__(self, uow: SessionTrackingUnitOfWork) -> None:
        super().__init__()
        self._uow = uow
        self.open_at_size: list[bool] = []

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        self.open_at_size.append(self._uow.open)
        return await super().size(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


def _unsized(backup: Backup) -> Backup:
    return replace(backup, size_bytes=None)


async def test_prune_sizes_null_size_rows_with_no_unit_of_work_open() -> None:
    # The size probe is a storage HEAD; the prune makes it with its unit of work
    # closed, as the listing does, so a hanging HEAD holds no session. Only the
    # lifecycle lock's own connection stays held across it. The size is written
    # in a short unit of work of its own.
    uow = SessionTrackingUnitOfWork()
    store = _SessionObservingStore(uow)
    env = _Env(store=store, uow=uow)
    await env.seed_retention({"keep_last": 1})
    legacy = _unsized(_backup(env.server.id, _NOW))
    env.seed_backup(legacy)

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert store.open_at_size == [False]
    persisted = env.uow.backups.by_id[legacy.id]
    assert persisted.size_bytes == 10


async def test_prune_ranks_a_sized_legacy_row_by_its_health() -> None:
    # A legacy scheduled row that has an archive but no recorded size is sized
    # before the ranking, so it competes for the slot as the healthy backup it
    # is: the newest row keeps keep_last=1 and the older one is pruned.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    legacy = _unsized(_backup(env.server.id, _NOW))
    older = _backup(env.server.id, _NOW - dt.timedelta(days=1))
    for backup in (legacy, older):
        env.seed_backup(backup)

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert [b.id for b in pruned] == [older.id]
    assert env.uow.backups.by_id[legacy.id].size_bytes == 10


async def test_a_row_the_store_reports_missing_is_left_for_the_next_prune() -> None:
    # A HEAD that answers NotFound leaves the row NULL, so it ranks last: the
    # older sized row keeps keep_last=1. The NotFound can be false, from a store
    # that flapped, so the pass deletes neither the row nor its archive.
    # The next pass HEADs it again and, once the store answers, prunes
    # it as the policy says.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    flapped = _unsized(_backup(env.server.id, _NOW - dt.timedelta(days=1)))
    older = _backup(env.server.id, _NOW - dt.timedelta(days=2))
    for backup in (flapped, older):
        env.seed_backup(backup)
    env.store.size_error = BackupNotFoundError(flapped.storage_ref)

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.store.size_calls == [flapped.storage_ref]
    assert pruned == []
    assert env.store.deleted == []
    assert flapped.storage_ref in env.store.archives
    assert set(env.uow.backups.by_id) == {flapped.id, older.id}
    assert env.audit.events == []

    env.store.size_error = None
    env.seed_backup(_backup(env.server.id, _NOW))

    pruned = await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert [b.id for b in pruned] == [flapped.id, older.id]
    assert (env.server.id, flapped.storage_ref) in env.store.deleted
    assert flapped.id not in env.uow.backups.by_id


async def test_a_store_error_while_sizing_fails_the_prune_before_any_deletion(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ranking a row the store could not size would rank it on partial
    # information, so the prune stops before it selects or deletes anything,
    # and says so at WARNING; the next run retries.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    legacy = _unsized(_backup(env.server.id, _NOW))
    for backup in (
        legacy,
        _backup(env.server.id, _NOW - dt.timedelta(days=1)),
        _backup(env.server.id, _NOW - dt.timedelta(days=2)),
    ):
        env.seed_backup(backup)
    env.store.size_error = BackupStorageUnavailableError(str(env.server.id.value))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(BackupStorageUnavailableError):
            await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.store.deleted == []
    assert len(env.uow.backups.by_id) == 3
    assert env.audit.events == []
    assert env.uow.backups.by_id[legacy.id].size_bytes is None
    warned = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and str(env.server.id.value) in r.getMessage()
    ]
    assert warned


class _DeniedStore(FakeBackupArchiveStore):
    """Answers a HEAD of a ref in ``denied`` with S3's 403, which names no key."""

    def __init__(self) -> None:
        super().__init__()
        self.denied: set[str] = set()

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        if storage_ref in self.denied:
            self.size_calls.append(storage_ref)
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}},
                "HeadObject",
            )
        return await super().size(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


async def test_the_sizing_warning_names_the_backup_the_store_failed_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The HEADs stop at the first failure, whose error may name no key, so the
    # WARNING names the backup that failed: its server, id and storage ref. A
    # HEAD that fails partway records no size, not even the one an earlier HEAD
    # read.
    store = _DeniedStore()
    env = _Env(store=store)
    await env.seed_retention({"keep_last": 1})
    sized = _unsized(_backup(env.server.id, _NOW))
    failed = _unsized(_backup(env.server.id, _NOW - dt.timedelta(days=1)))
    for backup in (sized, failed):
        env.seed_backup(backup)
    store.denied.add(failed.storage_ref)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ClientError):
            await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert store.size_calls == [sized.storage_ref, failed.storage_ref]
    assert env.uow.backups.by_id[sized.id].size_bytes is None
    [warning] = [
        r.getMessage() for r in caplog.records if "could not be sized" in r.getMessage()
    ]
    assert str(env.server.id.value) in warning
    assert str(failed.id.value) in warning
    assert failed.storage_ref in warning
    assert str(sized.id.value) not in warning
    assert sized.storage_ref not in warning


async def test_a_database_failure_writing_a_size_is_not_logged_as_unsized(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The HEAD answered; the size write failed. That is a database failure, so
    # it fails the prune without the WARNING that blames the sizing.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    env.seed_backup(_unsized(_backup(env.server.id, _NOW)))

    async def _down(_backup_id: BackupId, _size_bytes: int) -> None:
        raise DatabaseOutageError("the database is down")

    monkeypatch.setattr(env.uow.backups, "update_size", _down)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(DatabaseOutageError):
            await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.store.deleted == []
    assert not [r for r in caplog.records if "could not be sized" in r.getMessage()]


async def test_prune_without_policy_sizes_nothing() -> None:
    # The policy is checked before any HEAD: a server without retention costs
    # the store nothing.
    env = _Env()
    env.seed_backup(_unsized(_backup(env.server.id, _NOW)))

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.store.size_calls == []


async def test_prune_sizes_only_scheduled_rows() -> None:
    # Only scheduled rows are ranked, so only they are sized: a NULL-size manual
    # row the store cannot size does not stop the prune.
    env = _Env()
    await env.seed_retention({"keep_last": 1})
    manual = _unsized(_backup(env.server.id, _NOW, source=BackupSource.MANUAL))
    env.seed_backup(manual)
    env.seed_backup(_backup(env.server.id, _NOW))

    await env.prune(community_id=_COMMUNITY, server_id=env.server.id)

    assert env.store.size_calls == []
