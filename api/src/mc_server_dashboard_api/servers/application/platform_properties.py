"""Shared pieces behind the platform-managed keys of ``server.properties``.

The backup restore, a config edit that finds no file, and the resource-pack
changes write what the database says about a server into its
``server.properties``. Each composes its own write; what they share lives here.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from mc_server_dashboard_api.servers.domain.errors import (
    PlatformManagedKeyError,
    ServerFileNotFoundError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.resource_pack import ResourcePackId
from mc_server_dashboard_api.servers.domain.server_properties import (
    ResourcePackProperties,
    changed_platform_managed_keys,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId

_PROPERTIES_REL_PATH = "server.properties"

# The two threads :func:`refuse_platform_key_change` compares on, picked by the
# size of the two files together. Each is a pool of its own, so a storm of crafted
# files, each seconds of parsing for every Java the guard reads it as, never fills
# asyncio's default executor, which the fs Storage and the sweep run on.
#
# - Up to 32 KiB together is an ordinary save: a real pair is about 4 KB. Its
#   thread never waits for a large compare, so a crafted 4 MiB file on one server
#   does not delay another server's ordinary save by more than about a second. A
#   server whose two files pass 32 KiB together compares on the large thread, and
#   can wait there behind a crafted file for tens of seconds.
# - One thread each, so no two compares of large files run together. Each takes a
#   share of the GIL from the event loop, and two or three at once lag it by over
#   a second. It also bounds the guard's memory, as only one large compare runs at
#   a time. The most measured is about 235 MiB beyond two crafted 4 MiB files; that
#   is measured, not proven, and the largest was not searched for.
_SMALL_COMPARE_BYTES = 32 * 1024
_SMALL_GUARD_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="properties-guard-small"
)
_LARGE_GUARD_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="properties-guard-large"
)


async def refuse_platform_key_change(
    current: bytes,
    incoming: bytes,
    *,
    at_rest: bool,
    seeded: bool,
    current_pack: ResourcePackProperties | None,
    incoming_pack: ResourcePackProperties | None,
    written: AbstractSet[str] = frozenset(),
    as_written: bool = False,
) -> None:
    """Raise :class:`PlatformManagedKeyError` when *incoming*, the
    ``server.properties`` a write leaves in place of *current*, changes a
    platform-managed key (:func:`changed_platform_managed_keys`).

    The first offending key (sorted) names the refusal so the edge can say
    which one is off limits. *at_rest* says *current* is the Storage copy,
    *seeded* that the server has an assigned port, so each of its starts
    writes its seed over the file first, *current_pack* and *incoming_pack* the
    packs whose lines the next start's seed begins with, without the write and
    with it, each the assigned one or ``None``, and *written* names the keys a
    settings edit or a resource-pack change sets or clears, which every Java
    must read as written: in *incoming* itself too with *as_written*. The
    comparison parses both files, seconds at 4 MiB of short lines, so it runs
    on a thread of its own, one for ordinary files and one for large ones
    (:data:`_SMALL_COMPARE_BYTES`).
    """

    small = len(current) + len(incoming) <= _SMALL_COMPARE_BYTES
    changed = await asyncio.get_running_loop().run_in_executor(
        _SMALL_GUARD_EXECUTOR if small else _LARGE_GUARD_EXECUTOR,
        functools.partial(
            changed_platform_managed_keys,
            current,
            incoming,
            at_rest=at_rest,
            seeded=seeded,
            written=written,
            current_pack=current_pack,
            incoming_pack=incoming_pack,
            as_written=as_written,
        ),
    )
    if changed:
        raise PlatformManagedKeyError(changed[0])


def pack_download_url(
    public_base_url: str, pack_id: ResourcePackId, filename: str
) -> str:
    return (
        f"{public_base_url}/api/public/resource-packs/"
        f"{pack_id.value}/{quote(filename, safe='')}"
    )


async def read_properties(
    file_store: FileStore, *, community_id: CommunityId, server_id: ServerId
) -> bytes | None:
    """Return the at-rest ``server.properties``, or ``None`` when it is absent.

    Absent is kept distinct from empty. A caller that rewrites keys in an existing
    file must instead write the whole platform half when there is no file: one
    holding only that caller's keys has no ``rcon.password`` for the Worker to
    reach the server with and no ``server-port``, so the server would bind 25565.

    Only a genuinely missing file is reported as ``None``; every other storage
    failure propagates, so each caller keeps its own posture on those.
    """

    try:
        return await file_store.read_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=_PROPERTIES_REL_PATH,
        )
    except ServerFileNotFoundError:
        return None


async def assigned_resource_pack(
    uow: UnitOfWork, *, server_id: ServerId, public_base_url: str
) -> ResourcePackProperties | None:
    """The server's currently assigned pack as properties values, or ``None``.

    ``None`` (no assignment row, or a row whose pack has gone) means the server
    has no pack, which :func:`apply_platform_properties` writes by clearing all
    four resource-pack keys.
    """

    async with uow:
        return await read_assigned_resource_pack(
            uow, server_id=server_id, public_base_url=public_base_url
        )


async def read_assigned_resource_pack(
    uow: UnitOfWork, *, server_id: ServerId, public_base_url: str
) -> ResourcePackProperties | None:
    """:func:`assigned_resource_pack`, read in *uow*, which the caller has
    entered."""

    assignment = await uow.resource_packs.get_assignment_by_server(server_id)
    if assignment is None:
        return None
    pack = await uow.resource_packs.get_by_id(assignment.resource_pack_id)
    if pack is None:
        return None
    return ResourcePackProperties(
        url=pack_download_url(public_base_url, pack.id, pack.filename),
        sha1=pack.sha1_hash,
        require=assignment.require_resource_pack,
        prompt=assignment.resource_pack_prompt,
    )
