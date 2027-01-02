"""Storage-backed adapter for the servers :class:`StoreOwnership` Port.

A restore, a server delete and the steps an interrupted restore or plugin change
left ask the owner marker, on the request path too, where a store outage is
answered as one: a marker read that fails raises the storage
``StorageUnavailableError``, translated here to
:class:`BackupStorageUnavailableError` as the backup seam translates its own
reads.
"""

from __future__ import annotations

from mc_server_dashboard_api.servers.domain.errors import (
    BackupStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.store_ownership import StoreOwnership
from mc_server_dashboard_api.storage.domain.errors import StorageUnavailableError


class StorageStoreOwnership(StoreOwnership):
    """The store owner marker, with a failed read as a store outage."""

    def __init__(self, ownership: StoreOwnership) -> None:
        self._ownership = ownership

    async def refusal(self) -> str | None:
        try:
            return await self._ownership.refusal()
        except StorageUnavailableError as exc:
            raise BackupStorageUnavailableError("the store owner marker") from exc
