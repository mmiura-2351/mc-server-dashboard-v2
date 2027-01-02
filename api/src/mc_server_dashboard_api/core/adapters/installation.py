"""The database's installation id (DATABASE.md Section 1.1).

One row, minted by the 0045 migration; its id never changes afterwards. The store
owner marker records it, so an API can tell whether the bucket (or fs root) it is
configured with belongs to its own database before a GC diffs one against the
other (STORAGE.md Section 4.3). The row also records when this installation first
had a store that carried its marker: from then on an API start never claims a
store without one.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import Boolean, CheckConstraint, DateTime, func, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from mc_server_dashboard_api.core.adapters.database import Base


class InstallationModel(Base):
    """The one row of the ``installation`` table."""

    __tablename__ = "installation"
    # ``singleton`` is the primary key and may only be true, so the table holds at
    # most one row.
    __table_args__ = (CheckConstraint("singleton", name="ck_installation_singleton"),)

    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    store_marked_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


async def read_installation_id(
    session_factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """Return this database's installation id.

    Raises when the row is missing, which only a schema not built by the
    migrations can be.
    """

    async with session_factory() as session:
        return (await session.execute(select(InstallationModel.id))).scalar_one()


async def read_store_marked(
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    """Whether this installation has had a store that carried its marker."""

    async with session_factory() as session:
        marked_at = (
            await session.execute(select(InstallationModel.store_marked_at))
        ).scalar_one()
    return marked_at is not None


async def record_store_marked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Record that this installation's store carries its marker.

    Only the first call sets the time; later ones change nothing.
    """

    async with session_factory() as session:
        await session.execute(
            update(InstallationModel)
            .where(InstallationModel.store_marked_at.is_(None))
            .values(store_marked_at=func.now())
        )
        await session.commit()
