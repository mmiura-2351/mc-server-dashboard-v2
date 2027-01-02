"""The servers-side store-generation seam (the reconciler's view of Storage).

The same-worker skip-hydrate decision (``StartServer`` and ``redispatch_start``)
compares the generation a Worker reports holding against the AUTHORITATIVE working-set
stamp: Storage's own generation counter, which every publish and every at-rest write
advances, read with its publisher and, for a Worker's publish, the base that Worker
declared.

The lifecycle reads Storage directly (this Port), the single authoritative source. The
generation advances before the working set changes, so a Worker holding the prior
generation can never satisfy ``held >= store`` and wrongly SKIP a hydrate it needs,
which would roll the world back. The one held generation below the store that may skip
is the one the store's stamp names as the base of that Worker's own publish, recorded in
the Worker's current registration (:func:`may_skip_hydrate`).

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
    that Worker declared its scratch was at when it packed; only a
    snapshot publish records one. ``flipped`` is true when the snapshot commit
    that wrote the stamp flipped the store's current working set to its upload:
    one whose flip failed names its Worker over the working set from before.
    """

    generation: int
    publisher: str | None = None
    base: int | None = None
    flipped: bool = False


def may_skip_hydrate(
    held: int | None, store: StoreStamp, worker_id: WorkerId, *, held_recorded: bool
) -> bool:
    """Whether a start on ``worker_id`` may run on the working set it holds.

    True when the Worker holds a generation at least the store's,
    or when the store's generation is that Worker's own publish from the
    generation it holds: its scratch is the tree it packed, or
    newer, and only the answer that would have advanced its marker was lost.
    Anything else hydrates, including a held generation the stamp does not name
    (a scratch a hydrate replaced since the pack), another Worker's publish, and a
    restore's or an edit's, which record no base.

    The second case needs ``held_recorded``: the API recorded the held
    generation in the Worker's current registration, so the process that packed
    the tree still runs and the tree is still on its disk. A generation the
    Worker advertised at registration never takes it. The Worker makes the
    packed tree durable only once the publish's answer reaches it, so
    after a restart, a host power loss among them, its scratch may be older than
    the tree the store committed.

    A held 0 never matches a base: the Worker sends no base for its 0, so no
    stamp records one, and a held 0 is that unknown generation.
    """

    if held is None:
        return False
    if held >= store.generation:
        return True
    if not held_recorded:
        return False
    return store.publisher == str(worker_id.value) and store.base == held


class StoreGenerationReader(abc.ABC):
    """Port: read Storage's authoritative working-set stamp."""

    @abc.abstractmethod
    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        """Return the authoritative store stamp for ``(community, server)``.

        Generation 0 with no publisher when no snapshot has ever been published
        (no working set to skip a hydrate for), matching the Worker's "nothing
        held" / generation-0 default.

        Waits for a publish that has passed its assignment fence.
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
        """Wait for the server's snapshot uploads from ``worker_id``.

        Returns once none of them is still being received or committed, and so
        once each one that lands has published. False if one still is after
        ``timeout`` seconds. A hydrate of ``worker_id`` sent after a True
        therefore serves at least what those uploads publish. The wait holds no
        lock an upload needs.
        """
