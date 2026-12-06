"""Async-SQLAlchemy implementation of the ``RowlessArchiveRepository`` Port.

Works on an ``AsyncSession`` owned by the enclosing ``UnitOfWork``; it runs its
statements but never commits (DATABASE.md Section 1).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mc_server_dashboard_api.servers.adapters.backup_models import (
    RowlessBackupArchiveModel,
)
from mc_server_dashboard_api.servers.domain.rowless_archive_repository import (
    RowlessArchiveRepository,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId


class SqlAlchemyRowlessArchiveRepository(RowlessArchiveRepository):
    """:class:`RowlessArchiveRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self, server_id: ServerId, storage_refs: Collection[str], now: dt.datetime
    ) -> dict[str, dt.datetime]:
        refs = set(storage_refs)
        await self._session.execute(
            delete(RowlessBackupArchiveModel).where(
                RowlessBackupArchiveModel.server_id == server_id.value,
                RowlessBackupArchiveModel.storage_ref.not_in(refs),
            )
        )
        if not refs:
            return {}
        await self._session.execute(
            pg_insert(RowlessBackupArchiveModel)
            .values(
                [
                    {
                        "storage_ref": ref,
                        "server_id": server_id.value,
                        "first_seen_at": now,
                    }
                    for ref in sorted(refs)
                ]
            )
            .on_conflict_do_nothing(
                index_elements=[RowlessBackupArchiveModel.storage_ref]
            )
        )
        rows = await self._session.execute(
            select(
                RowlessBackupArchiveModel.storage_ref,
                RowlessBackupArchiveModel.first_seen_at,
            ).where(RowlessBackupArchiveModel.storage_ref.in_(refs))
        )
        return {ref: first_seen_at for ref, first_seen_at in rows}
