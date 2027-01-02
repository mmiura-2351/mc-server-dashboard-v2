"""Storage-backed adapter for the servers :class:`StoreGenerationReader` seam.

Binds the skip-hydrate threshold to Storage's authoritative generation — the single
source of truth that advances atomically with the published working set — and the
publisher and declared base stamped with it, and whether the commit that stamped it
flipped the store to its upload, read as ``settled_stamp``, so it waits for a publish in
progress. It maps the servers value objects onto the storage value objects
at the bounded-context boundary (the lifecycle layer never imports the storage domain).

The wait for a Worker's snapshot uploads before a hydrate waits in the data plane's
count of the uploads in flight.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)


@dataclass(frozen=True)
class StorageGenerationReader(StoreGenerationReader):
    """Read Storage's authoritative working-set stamp."""

    storage: Storage
    uploads: SnapshotUploads

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        stamp = await self.storage.settled_stamp(
            StorageCommunityId(community_id.value),
            StorageServerId(server_id.value),
        )
        return StoreStamp(
            stamp.generation, stamp.publisher, stamp.base, flipped=stamp.flipped
        )

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return await self.uploads.settled(
            server_id.value, str(worker_id.value), timeout=timeout
        )
