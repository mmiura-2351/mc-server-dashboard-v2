"""The servers-side store-generation seam (the reconciler's view of Storage).

The same-worker skip-hydrate decision (``StartServer`` and ``redispatch_start``,
issue #763) compares the generation a Worker reports holding against the
AUTHORITATIVE working-set stamp: Storage's own generation counter, which
``commit_snapshot`` bumps atomically with publishing the new working set, read
with the Worker that published it and the base that Worker declared.

The lifecycle reads Storage directly (this Port) — the single authoritative
source — so there is no lag window. The generation advances atomically with the
working set it names on ``commit_snapshot``, so a Worker holding the prior
generation can never satisfy ``held >= store`` and wrongly SKIP a hydrate it
needs, which would roll the world back (#696-class data loss). The one held
generation below the store that may skip is the one the store's stamp names as
the base of that Worker's own publish, recorded in the Worker's current
registration (:func:`may_skip_hydrate`, issue #4005).

The servers domain/application may not import the storage context (import-linter
contract), so they depend on this narrow Port; the wiring binds it to a
Storage-backed adapter that calls ``Storage.settled_stamp``.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)


@dataclass(frozen=True)
class StoreStamp:
    """The store's working-set generation, who published it, and from what base.

    ``publisher`` is the id of the Worker whose snapshot made ``generation``, or
    an API sentinel for a restore or an at-rest edit. ``base`` is the generation
    that Worker declared its scratch was at when it packed (issue #4005); only a
    snapshot publish records one.
    """

    generation: int
    publisher: str | None = None
    base: int | None = None


def may_skip_hydrate(
    held: int | None, store: StoreStamp, worker_id: WorkerId, *, held_recorded: bool
) -> bool:
    """Whether a start on ``worker_id`` may run on the working set it holds.

    True when the Worker holds a generation at least the store's (issue #763),
    or when the store's generation is that Worker's own publish from the
    generation it holds (issue #4005): its scratch is the tree it packed, or
    newer, and only the answer that would have advanced its marker was lost.
    Anything else hydrates, including a held generation the stamp does not name
    (a scratch a hydrate replaced since the pack), another Worker's publish, and a
    restore's or an edit's, which record no base.

    The second case needs ``held_recorded``: the API recorded the held
    generation in the Worker's current registration, so the process that packed
    the tree still runs and the tree is still on its disk. A generation the
    Worker advertised at registration never takes it. The Worker makes the
    packed tree durable only once the publish's answer reaches it (#3999), so
    after a restart, a host power loss among them, its scratch may be older than
    the tree the store committed.

    A held 0 never matches a base: the Worker sends no base for its 0, so no
    stamp records one, and a held 0 is that unknown generation (issue #3349).
    """

    if held is None:
        return False
    if held >= store.generation:
        return True
    if not held_recorded:
        return False
    return store.publisher == str(worker_id.value) and store.base == held


class StoreGenerationReader(abc.ABC):
    """Port: read Storage's authoritative working-set stamp (issues #763, #4005)."""

    @abc.abstractmethod
    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        """Return the authoritative store stamp for ``(community, server)``.

        Generation 0 with no publisher when no snapshot has ever been published
        (no working set to skip a hydrate for), matching the Worker's "nothing
        held" / generation-0 default.

        Waits for a publish that has passed its assignment fence (issue #3552).
        Read after the caller's assignment commits, it therefore sees every
        publish that fence lets through, so a late publish of the previous
        Worker's final snapshot cannot land after a skip-hydrate decision.
        """

    @abc.abstractmethod
    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        """Wait for the server's snapshot uploads from ``worker_id`` (issue #3950).

        Returns once none of them is still being received or committed, and so
        once each one that lands has published. False if one still is after
        ``timeout`` seconds. A hydrate of ``worker_id`` sent after a True
        therefore serves at least what those uploads publish. The wait holds no
        lock an upload needs.
        """
