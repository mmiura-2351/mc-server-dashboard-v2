"""Manual catalog refresh: invalidate the in-process manifest cache.

The shared :class:`RetryCachingFetcher` keys its manifest cache by URL. The app wiring
supplies one URL prefix per server type, and this use case drops the cached last-good
payloads under the prefix of a type (or of every type) through the
:class:`CacheInvalidator` seam. A listing answers from a fresh entry, so the practical
effect is that the next listing asks the source, and fails if the source is down rather
than serving data the admin knows is stale.

``server_type=None`` invalidates every catalogued type; ``server_type=X`` only X. A type
absent from the prefix map is :class:`UnknownServerTypeError`. The return value lists
which types were invalidated, for the endpoint's response.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.versions.domain.cache import CacheInvalidator
from mc_server_dashboard_api.versions.domain.errors import UnknownServerTypeError
from mc_server_dashboard_api.versions.domain.value_objects import ServerType


@dataclass(frozen=True)
class CatalogRefresh:
    """Invalidate the manifest cache for one catalogued type or all of them."""

    invalidator: CacheInvalidator
    prefixes: dict[ServerType, str]

    async def __call__(self, *, server_type: ServerType | None) -> list[ServerType]:
        if server_type is None:
            targets = list(self.prefixes)
        else:
            if server_type not in self.prefixes:
                raise UnknownServerTypeError(server_type.value)
            targets = [server_type]
        prefixes = tuple(self.prefixes[t] for t in targets)
        self.invalidator.invalidate(lambda url: url.startswith(prefixes))
        return targets
