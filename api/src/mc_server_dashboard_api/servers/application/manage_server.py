"""CRUD use cases for servers (Section 6.5).

These run *after* the route's two-layer authorization dependency has admitted the
caller (non-member -> 404, member-without-permission -> 403; Section 6.4), so they
assume an authorized member and only do the data work.

- :class:`CreateServer` validates ``(server_type, mc_version)`` against the
  version catalog and stages a stopped server (desired=stopped, observed=stopped
  per DATABASE.md Section 7) with a fresh id.
- :class:`ReadServer` / :class:`ListServers` are community-scoped reads; a server
  whose ``community_id`` does not match the path community is reported as
  not-found (no cross-community existence signal, FR-COMM-3).
- :class:`UpdateServer` edits mutable server properties while the server is at rest
  (Section 6.9 spirit).
- :class:`DeleteServer` deletes a stopped server and sweeps its resource grants in
  the same transaction (Section 10).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Any

from mc_server_dashboard_api.servers.application.platform_properties import (
    assigned_resource_pack,
    read_properties,
    refuse_platform_key_change,
)
from mc_server_dashboard_api.servers.domain.backup_store import BackupArchiveStore
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import (
    BedrockTunnelCredentials,
    NullBedrockTunnelCredentials,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.config_bounds import check_config_size
from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    CPU_ALLOCATION_CONFIG_KEY,
    cpu_allocation_from_config,
)
from mc_server_dashboard_api.servers.domain.deleted_server_reclaim import (
    DeletedServerReclaim,
    NullDeletedServerReclaim,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    InvalidCpuAllocationError,
    InvalidMemoryLimitError,
    InvalidSnapshotIntervalError,
    LifecycleLockLostError,
    PermissionDeniedError,
    PortAlreadyTakenError,
    PortOutOfRangeError,
    RetiredConfigKeyError,
    ServerAssignedError,
    ServerDeleteIncompleteError,
    ServerNameAlreadyExistsError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPropertiesMissingError,
    SlugAlreadyTakenError,
    UnknownServerTypeError,
    UnsupportedEditionError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CONFIG_KEY,
    memory_limit_from_config,
)
from mc_server_dashboard_api.servers.domain.plugin import has_enabled_geyser
from mc_server_dashboard_api.servers.domain.ports import (
    PortRange,
    pick_lowest_free_port,
    validate_explicit_port,
)
from mc_server_dashboard_api.servers.domain.schedule import Schedule
from mc_server_dashboard_api.servers.domain.server_properties import (
    PLATFORM_MANAGED_KEYS,
    SERVER_PORT_KEY,
    apply_overrides,
    apply_platform_properties,
    new_rcon_password,
    new_server_properties,
    properties_fit,
    reads_properties_as_utf8,
    remove_keys,
    same_properties,
    set_server_port,
)
from mc_server_dashboard_api.servers.domain.slug import generate_slug, validate_slug
from mc_server_dashboard_api.servers.domain.snapshot_cadence import (
    SNAPSHOT_INTERVAL_CONFIG_KEY,
    override_from_config,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_DELIVERED_CONFIG_FIELD,
    JAR_KEY_CONFIG_FIELD,
    JAR_SOURCE_CONFIG_FIELD,
    SYSTEM_JAR_CONFIG_FIELDS,
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.servers.domain.version_validator import VersionValidator

# The only MC edition the version catalog can serve at M1 (Java-only; FR-VER-1).
_SUPPORTED_EDITION = "java"

# The EULA-acceptance file Mojang's server reads on start. Seeding it with
# ``eula=true`` at create time (when the operator accepts) records consent in the
# server's initial working set, so the first start does not crash on the default
# ``eula=false`` (issue #198). The trailing newline matches the file Mojang writes.
_EULA_REL_PATH = "eula.txt"
_EULA_ACCEPTED_CONTENT = b"eula=true\n"

# The server.properties Mojang's server reads on start. Create seeds it with the
# assigned game port (issue #243) and the RCON keys (enable-rcon / rcon.port /
# rcon.password, issue #335) into the initial working set, so the server boots on
# its tracked port AND RCON is on out of the box (the console / graceful-stop path
# needs it), plus a new server's ``sync-chunk-writes=false`` default (issue #3443).
# The trailing newline matches the line format Mojang writes.
_PROPERTIES_REL_PATH = "server.properties"

# The waits, in seconds, before each retry of the write that ends a creation
# after a transient failure (issue #4088): three attempts in all.
_END_CREATION_RETRY_DELAYS = (0.2, 0.5)

_logger = logging.getLogger(__name__)

# Config keys that are *operationally safe* to edit in any server state (issue
# #115). The criterion is narrow: a key qualifies only if it is read solely by an
# API-side scheduler that re-reads ``server.config`` each tick, and is never
# shipped into the running server's working set. Editing such a key changes only
# the cadence the next tick observes, so it is race-honest under a plain config
# UPDATE and needs no at-rest gate. Working-set-affecting keys (anything the
# Worker materialises into the live server) are NOT safe and keep the at-rest
# requirement. Keep this set minimal; add a key only when it provably meets the
# criterion.
_SAFE_CONFIG_KEYS = frozenset({SNAPSHOT_INTERVAL_CONFIG_KEY})

# Config keys retired by the general-scheduler cutover (epic #649, issue #1840).
# The FR-BAK-3 per-server backup cadence is now a first-class ``backup`` schedule
# (``schedule`` table, DATABASE.md Section 8), so the legacy
# ``backup_interval_hours`` config key carries no meaning. A create/update still
# sending it is rejected (422) rather than silently written into
# ``server.properties`` as a bogus override — the deliberate breaking change that
# tells a client the key is gone.
_RETIRED_CONFIG_KEYS = frozenset({"backup_interval_hours"})

# The errors :meth:`CreateServer._check_config` refuses a config value with.
_CONFIG_REFUSALS = (
    RetiredConfigKeyError,
    InvalidSnapshotIntervalError,
    InvalidMemoryLimitError,
    InvalidCpuAllocationError,
)

# Config keys consumed by the platform (resource limits, scheduler cadences)
# that are NOT server.properties overrides (issue #1209). Everything else in the
# config dict is treated as a server.properties key-value pair and written into
# the file on create and update.
_RESERVED_CONFIG_KEYS = (
    frozenset(
        {
            MEMORY_LIMIT_CONFIG_KEY,
            CPU_ALLOCATION_CONFIG_KEY,
            SNAPSHOT_INTERVAL_CONFIG_KEY,
            # System-written JAR keys (issues #118, #1676, #3891). Written by the
            # start path; never operator-settable, hidden from the overrides
            # editor.
            JAR_KEY_CONFIG_FIELD,
            JAR_SOURCE_CONFIG_FIELD,
            JAR_DELIVERED_CONFIG_FIELD,
        }
    )
    # Platform-managed server.properties keys (issues #1243, #1253): set by
    # _seed_initial_working_set (create), _sync_properties (update), and the
    # resource-pack path; user config must not override them via the properties
    # override path. The set itself lives in the domain (issue #2623) so every
    # write path to the file shares one definition.
    | PLATFORM_MANAGED_KEYS
)

# The permission code the update gate evaluates. Kept as a bare string so this
# application module stays free of community-context value objects; the edge maps
# a denial to the 403 ``permission`` member.
_SERVER_UPDATE_PERMISSION = "server:update"


# The system-managed JAR keys written by the start path (issue #1965) are a subset
# of ``_RESERVED_CONFIG_KEYS`` that is additionally stripped from client input
# (the other reserved keys are user-settable platform knobs or validated
# independently). A client-supplied value could pin an arbitrary pooled JAR,
# bypassing version validation; silently stripped following the
# Kubernetes/Stripe round-trip convention.
def _strip_system_jar_keys(config: dict[str, Any]) -> None:
    """Remove system-managed JAR keys from client-supplied config in place (#1965)."""

    for key in SYSTEM_JAR_CONFIG_FIELDS:
        config.pop(key, None)


def _reject_retired_config_keys(config: dict[str, Any]) -> None:
    """Reject a config that still carries a retired platform key (issue #1840).

    Raises :class:`RetiredConfigKeyError` naming the first offending key so a
    create/update carrying ``backup_interval_hours`` 422s instead of writing the
    dead key into ``server.properties``.
    """

    retired = sorted(_RETIRED_CONFIG_KEYS & config.keys())
    if retired:
        raise RetiredConfigKeyError(retired[0])


def _changed_config_keys(current: dict[str, Any], incoming: dict[str, Any]) -> set[str]:
    """Return the keys added, removed, or whose value changed between configs."""

    return {
        key
        for key in current.keys() | incoming.keys()
        if (key in current) != (key in incoming)
        or current.get(key) != incoming.get(key)
    }


def properties_overrides(config: dict[str, Any]) -> dict[str, str]:
    """Extract the server.properties key-value pairs from a config dict (#1209).

    Everything in the config dict that is not a reserved platform key is treated
    as a server.properties override. Values are stringified because
    ``server.properties`` is a plain-text key=value file. A boolean is written
    ``true`` / ``false``, as every server writes it back at its next start
    (issue #2825); ``str`` would write ``True``, which the next rewrite would
    then see as changed for nothing.
    """

    return {
        key: ("true" if value else "false") if isinstance(value, bool) else str(value)
        for key, value in config.items()
        if key not in _RESERVED_CONFIG_KEYS
    }


def _parse_server_type(value: str) -> ServerType:
    try:
        return ServerType(value)
    except ValueError as exc:
        raise UnknownServerTypeError(value) from exc


@dataclass(frozen=True)
class CreateServer:
    """Create a server within a community (server:create, FR-SRV-1).

    Create validates the requested ``(server_type, mc_version)`` against the global
    version catalog (cheap, no download — the JAR is fetched on first start, the
    ensure-on-start ruling). The check rejects an unsupported edition (the catalog
    is Java-only at M1), an uncatalogued type, and an unoffered version before
    the row is staged.

    Create assigns the server's **game port** (issue #243): the lowest free
    in-range port from ``port_range``, or an operator-supplied ``game_port``
    validated against the range (422 out of range) and the taken set (409 taken).
    The deployment-wide ``UNIQUE(game_port)`` constraint is the ultimate guard; the
    pre-read is the friendly check that turns the common case into a typed error
    rather than an IntegrityError. The assigned port is persisted on the row. A
    create that chose no port and loses its picked port to a racer's commit picks
    again once (issue #4544).

    After the row commits, an **initial working-set seeding** step writes any seed
    files into the server's first published version through the Storage write path
    (the #208 initialize-first-version behavior). It seeds ``server.properties``
    with ``server-port=<port>`` so the server boots on its tracked port (#243) plus
    the RCON keys (``enable-rcon=true`` / ``rcon.port`` / a fresh random
    ``rcon.password``) so the console / graceful-stop path works out of the box
    (issue #335), and ``eula.txt`` when ``accept_eula`` is true (issue #198); both
    files compose when both apply (sequential write_file calls on a fresh server
    publish correctly). A storage failure during seeding is caught, WARN-logged, and
    surfaced as a typed :class:`WorkingSetSeedFailedError` (mapped to 503 at the
    edge) rather than an unmapped 500. The committed row stays, and cannot start
    (below): the remedy is to delete it and create or import it again.

    The row is added with ``creation_incomplete`` set (issue #4065), and the
    creation ends, clearing it, once the last write of the working set has
    returned: the seed's, or ``populate``'s when one is given. A creation that
    fails, is cancelled or dies before then leaves it set, and
    :class:`StartServer` refuses the row, since its working set is only what was
    written. The clear is a single-column write of its own, retried after a
    transient failure (issue #4088); its failure is the seed failure too, with
    the flag left set.

    The server's **lifecycle lock** is held from before the row commits until the
    last create-time write (issue #4045). Each seed write publishes on its own, so
    a start admitted in between would hydrate the seed as far as it had got, and
    the rest would land under a running server. The id is minted first and the
    lock taken on it before the row is visible to anyone, so nothing else can hold
    it; a start racing the creation waits for it and then hydrates the whole seed,
    or is refused ``server_busy`` once its acquire budget runs out. ``populate`` is
    more of the working set, written inside the same hold after the seed: import
    passes the publish of its archive. ``after_creation`` is create-time work that
    is not the working set, run inside the same hold once the creation has ended:
    import passes the re-creation of its plugin rows, whose failure leaves the
    server startable. The held lock is confirmed before the row's commit and
    before each seed write (issue #3927). A loss before the commit raises
    :class:`LifecycleLockLostError` with no row created; a loss before a seed
    write is the seed failure above, as the row already stands.

    A delete can take a lost lock and remove the row before the creation ends.
    So a seed failure re-reads the row, and one that finds it gone says so
    (``server_deleted``), as there is no server left to open or delete (issue
    #4416). A re-read that fails leaves the error as it was.

    A new server's ``server.properties`` also gets ``sync-chunk-writes=false``
    (issue #3443), a default that the user's own value replaces. With
    ``new_server_defaults`` false it is left out: import passes that, so an
    imported server keeps the settings its archive carries.

    Import passes its archive's config and ``backup_retention`` too (issue
    #4988), the latter in the shape ``RetentionPolicy.to_json`` gives, and
    ``drop_refused_config``: a config value this deployment refuses is then
    dropped rather than refused (:meth:`_drop_refused_config`), as the archive
    may come from a deployment that takes it. It passes its archive's
    ``schedules`` as well, each already held to a schedule create's rules
    before this is called: they are added as the new row's, in the
    transaction that adds the row, so a failure leaves neither.

    The RCON password is generated via the injected ``token_generator`` (default a
    ``secrets``-backed random token), kept injectable so tests are deterministic;
    the secret lives only in ``server.properties`` (the worker's canonical source),
    never in the DB.
    """

    uow: UnitOfWork
    clock: Clock
    version_validator: VersionValidator
    file_store: FileStore
    port_range: PortRange
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # Operator-configurable memory-limit knobs (issue #1069). ``None`` preserves
    # the current behavior (no default / 1 TiB ceiling).
    default_memory_limit_mb: int | None = None
    max_memory_limit_mb: int | None = None
    # The floor a snapshot-interval override on config is validated against, as
    # on update (CONFIGURATION.md Section 5.4, issue #4940).
    min_interval_seconds: int = 0
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The wait between attempts to end the creation (issue #4088), injectable
    # so tests do not really sleep.
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        name: str,
        mc_edition: str,
        mc_version: str,
        server_type: str,
        config: dict[str, Any],
        accept_eula: bool = False,
        game_port: int | None = None,
        slug: str | None = None,
        new_server_defaults: bool = True,
        backup_retention: dict[str, Any] | None = None,
        drop_refused_config: bool = False,
        schedules: Sequence[Schedule] = (),
        populate: Callable[[Server, HeldLifecycleLock], Awaitable[None]] | None = None,
        after_creation: Callable[[Server, HeldLifecycleLock], Awaitable[Server]]
        | None = None,
    ) -> Server:
        # The name is refused before any other check, as an update refuses it
        # first (issue #3988).
        server_name = ServerName(name)
        if mc_edition != _SUPPORTED_EDITION:
            # The catalog is Java-only at M1 (FR-VER-1); reject other editions
            # before staging the row so an unprovisionable server is never created.
            raise UnsupportedEditionError(mc_edition)
        parsed_type = _parse_server_type(server_type)
        # System-managed JAR keys are silently stripped from client input (#1965):
        # a client-supplied value could pin an arbitrary pooled JAR.
        _strip_system_jar_keys(config)
        if drop_refused_config:
            self._drop_refused_config(config)
        # Apply the operator-configurable default when the request omits the key
        # (issue #1069). The default is injected into the config so it persists on
        # the row and is visible in responses. An explicit value takes precedence.
        if (
            self.default_memory_limit_mb is not None
            and MEMORY_LIMIT_CONFIG_KEY not in config
        ):
            config[MEMORY_LIMIT_CONFIG_KEY] = self.default_memory_limit_mb
        # The size bound is measured again once the default, and the alias the
        # edge merged, are in (issue #5082): the edge counts the memory limit
        # at 7 digits, and a wider one may pass that.
        check_config_size(config)
        self._check_config(config)
        await self.version_validator.validate(
            server_type=server_type, version=mc_version
        )
        now = self.clock.now()
        # Mint the id and take its lifecycle lock before the row is visible, and
        # hold it until the last create-time write (issue #4045): a start racing
        # the creation waits for the whole working set instead of hydrating it
        # half-written. Nothing else knows the id yet, so the lock is free.
        server_id = ServerId.new()
        async with self.lifecycle_lock.hold(server_id) as lock:
            # Two creates that both chose no port can read the same lowest free
            # port, and the second commit then loses it to UNIQUE(game_port). That
            # request chose no port, so it picks again from a fresh read, once
            # (issue #4544). A second loss is the 409 an explicit port gets.
            for attempt in (1, 2):
                try:
                    async with self.uow:
                        # Resolve the game port inside the transaction that adds the
                        # row, so the taken-set read and the insert are consistent; the
                        # UNIQUE constraint backstops a concurrent racer (raises on
                        # commit). An explicit port is validated (range -> 422, taken
                        # -> 409); otherwise pick the lowest free.
                        taken = await self.uow.servers.list_game_ports()
                        if game_port is None:
                            assigned_port = pick_lowest_free_port(
                                self.port_range, taken=taken
                            )
                        else:
                            assigned_port = validate_explicit_port(
                                game_port, self.port_range, taken=taken
                            )
                        # Assign the relay slug (issue #955, #981): if the caller
                        # supplied an explicit non-blank slug, validate it (422 invalid,
                        # 409 taken) and use it; otherwise auto-generate a 6-char random
                        # slug. Both paths run inside the same transaction that inserts
                        # the row so the taken-set read and insert are consistent; the
                        # UNIQUE constraint backstops a racer.
                        taken_slugs = await self.uow.servers.list_slugs()
                        explicit_slug = (
                            slug.strip() if slug is not None and slug.strip() else None
                        )
                        if explicit_slug is not None:
                            validate_slug(explicit_slug)
                            if explicit_slug in taken_slugs:
                                raise SlugAlreadyTakenError(explicit_slug)
                            assigned_slug = explicit_slug
                        else:
                            assigned_slug = generate_slug(taken=taken_slugs)
                        server = Server(
                            id=server_id,
                            community_id=community_id,
                            name=server_name,
                            mc_edition=mc_edition,
                            mc_version=mc_version,
                            server_type=parsed_type,
                            config=config,
                            game_port=assigned_port,
                            slug=assigned_slug,
                            backup_retention=backup_retention,
                            # A new server is at rest: the operator has not asked it to
                            # run, and no Worker has reported on it (DATABASE.md
                            # Section 7).
                            desired_state=DesiredState.STOPPED,
                            observed_state=ObservedState.STOPPED,
                            observed_at=None,
                            assigned_worker_id=None,
                            created_at=now,
                            updated_at=now,
                            # Unstartable until its working set is whole (issue #4065).
                            creation_incomplete=True,
                        )
                        await self.uow.servers.add(server)
                        # An import's schedules, in the row's transaction (issue
                        # #4988): a failure leaves neither the row nor them.
                        for schedule in schedules:
                            await self.uow.schedules.add(
                                replace(schedule, server_id=server_id)
                            )
                        # A start may take the lock once it is lost, so the row is not
                        # made visible without it (issues #3927, #4045): a loss here
                        # refuses with no row.
                        await lock.ensure_held()
                        await self.uow.commit()
                except PortAlreadyTakenError:
                    if game_port is not None or attempt == 2:
                        raise
                else:
                    break
            try:
                await self._seed_initial_working_set(
                    community_id=community_id,
                    server_id=server.id,
                    game_port=assigned_port,
                    accept_eula=accept_eula,
                    config=config,
                    new_server_defaults=new_server_defaults,
                    lock=lock,
                )
                if populate is not None:
                    await populate(server, lock)
                await self._end_creation(server)
                if after_creation is not None:
                    server = await after_creation(server, lock)
            except WorkingSetSeedFailedError as exc:
                if await self._row_gone(server.id):
                    raise WorkingSetSeedFailedError(
                        exc.server_id, server_deleted=True
                    ) from exc
                raise
        return server

    def _check_config(self, config: dict[str, Any]) -> None:
        """Refuse a ``config`` value this deployment does not take, before the row.

        Each check raises one of :data:`_CONFIG_REFUSALS`, which create answers
        with 422, and reads one key alone: a retired platform key
        (``backup_interval_hours``, #1840), never written into server.properties
        as a bogus override; a snapshot-interval override of a bad shape, or
        under the floor or over the maximum, as update validates it (issue
        #4940); a memory limit (#705) and a CPU allocation (#722) of a bad
        shape or out of range, the memory ceiling the operator-configurable max
        (issue #1069). Range only: host capacity is the deferred placement
        sub-issue #710.
        """

        _reject_retired_config_keys(config)
        override_from_config(config, floor=self.min_interval_seconds)
        memory_limit_from_config(config, ceiling_mb=self.max_memory_limit_mb)
        cpu_allocation_from_config(config)

    def _drop_refused_config(self, config: dict[str, Any]) -> None:
        """Drop each key of ``config`` :meth:`_check_config` refuses (issue #4988).

        An import's config is a server's of another deployment, which may take
        values this one refuses, such as a memory limit over its max. Each key
        is checked alone, and one refused is dropped, so this deployment's
        default applies to it as to a key never given, with a ``WARNING`` that
        names the key. Its value is the archive's, so it is not logged.
        """

        for key in list(config):
            try:
                self._check_config({key: config[key]})
            except _CONFIG_REFUSALS:
                del config[key]
                _logger.warning(
                    "dropped the config key %s, whose value this deployment "
                    "refuses: its default applies",
                    key,
                )

    async def _row_gone(self, server_id: ServerId) -> bool:
        """Whether the row a failed creation committed is gone (issue #4416).

        A failed read answers ``False``: the failure may be the database's, and
        the seed failure then answers as before rather than as this read's error.
        """

        try:
            async with self.uow:
                return await self.uow.servers.get_by_id(server_id) is None
        except Exception:
            _logger.warning(
                "could not read back the row of a failed creation",
                exc_info=True,
                extra={"server_id": str(server_id.value)},
            )
            return False

    async def _end_creation(self, server: Server) -> None:
        """Clear the row's ``creation_incomplete``: its working set is whole (#4065).

        Runs once the last write of the working set has returned. There is no
        ``ensure_held()`` before it, as there is before each of those writes: it
        writes nothing a start hydrates, and every write it vouches for is done.
        Were the lock lost by now, a start taking it would read the flag still
        set and be refused, which loses nothing, while refusing the clear would
        leave a whole working set unstartable. Any other operation taking a lost
        lock, such as a files write, could land during the last write, the one
        no check follows. Both stores take their per-server lock in
        ``write_file``, so within one process such a write composes with the
        last write instead of replacing it. That lock is in-process only, and
        across processes this is the window between a check and the writes it
        guards that issue #3927 leaves open (``adapters/lifecycle_lock.py``).

        A failure the unit of work calls transient, such as a pool wait running
        out, is retried in a new unit of work, still inside the hold, up to
        three attempts in all with a short wait between them (issue #4088).
        Each attempt is bounded only by the database bounds, so with the
        defaults the clear holds the lifecycle lock, and the request stays
        open, for about 30 s on a pool that stays exhausted, about 3 min on
        statement timeouts, and up to about 6 min on a connection gone silent,
        where a statement fails at twice its bound (issue #4114).
        There is no ``ensure_held()`` between attempts either, for the same
        reason: every write the clear vouches for is done. Any other failure of
        the write or its commit, or the last attempt's, is
        :class:`WorkingSetSeedFailedError`, the row still unstartable. A retry
        that succeeds logs one INFO with the attempts it took (issue #4216).
        """

        for attempt, delay in enumerate((*_END_CREATION_RETRY_DELAYS, None), 1):
            try:
                async with self.uow:
                    await self.uow.servers.clear_creation_incomplete(server.id)
                    await self.uow.commit()
            except Exception as exc:
                if delay is None or not self.uow.is_transient(exc):
                    _logger.warning(
                        "ending the server's creation failed; its working set is "
                        "whole but it cannot start (delete it and create or "
                        "import it again)",
                        extra={"server_id": str(server.id.value)},
                    )
                    raise WorkingSetSeedFailedError(str(server.id.value)) from exc
                await self.sleep(delay)
            else:
                server.creation_incomplete = False
                if attempt > 1:
                    _logger.info(
                        "ended the server's creation after %d attempts",
                        attempt,
                        extra={"server_id": str(server.id.value)},
                    )
                return

    async def _seed_initial_working_set(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        game_port: int,
        accept_eula: bool,
        config: dict[str, Any],
        new_server_defaults: bool,
        lock: HeldLifecycleLock,
    ) -> None:
        """Write the create-time seed files into the server's first version.

        Generic over a list of ``(rel_path, content)`` seeds. Each is written
        through :meth:`FileStore.write_file`, which initializes the first published
        version on a never-snapshotted server (the #208 behavior); sequential
        writes on a fresh server compose correctly (the #252 review finding), so
        ``server.properties`` and ``eula.txt`` may both be seeded in one create.
        ``server.properties`` is always seeded with the assigned game port (#243)
        and the RCON keys (#335: ``enable-rcon=true``, ``rcon.port``, and a fresh
        random ``rcon.password``), plus, with ``new_server_defaults``, a new
        server's ``sync-chunk-writes=false`` (#3443); user-supplied
        server.properties overrides from ``config`` are merged on top (#1209);
        ``eula.txt`` only when the operator accepted at create (issue #198).

        A storage failure, or a lifecycle lock ``lock`` lost before the writes, is
        caught and re-raised as :class:`WorkingSetSeedFailedError` (mapped to
        503): the row is already committed, so this never rolls back the server —
        it only signals that the creation did not finish. The row keeps
        ``creation_incomplete`` set, so it cannot start: delete it and create or
        import it again (issue #4065).
        """

        password = self.token_generator()
        properties = (
            new_server_properties(game_port=game_port, rcon_password=password)
            if new_server_defaults
            else apply_platform_properties(
                b"", game_port=game_port, rcon_password=password, resource_pack=None
            )
        )
        overrides = properties_overrides(config)
        if overrides:
            properties = apply_overrides(properties, overrides)
        seeds: list[tuple[str, bytes]] = [
            (_PROPERTIES_REL_PATH, properties),
        ]
        if accept_eula:
            seeds.append((_EULA_REL_PATH, _EULA_ACCEPTED_CONTENT))
        try:
            for rel_path, content in seeds:
                # Each seed write relies on the lifecycle lock (issues #3927,
                # #4045); a loss stops the rest.
                await lock.ensure_held()
                # server.properties and eula.txt: fixed root names the member-name rule
                # admits, so these writes do not ask it (issue #4008).
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    content=content,
                )
        except Exception as exc:
            # The committed row stays, unstartable (issue #4065); surface a
            # mapped 503 instead of an unmapped 500.
            _logger.warning(
                "initial working-set seeding failed; server row committed but "
                "working set is unseeded (delete it and create or import it "
                "again)",
                extra={"server_id": str(server_id.value)},
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc


@dataclass(frozen=True)
class ReadServer:
    """Return a server by id, scoped to its community (server:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        async with self.uow:
            server = await self.uow.servers.get_by_id(server_id)
        if server is None or server.community_id != community_id:
            raise ServerNotFoundError(str(server_id.value))
        return server


@dataclass(frozen=True)
class LookupServerCommunity:
    """Return the community a server belongs to, or ``None`` if it is unknown.

    The community-scoped events stream (#288) reads a firehose of every server's
    status events and must decide, per event, whether the server is in the
    stream's community. This is that lookup: a single indexed read by server id,
    returning the owning community id (no cross-community existence concern — the
    caller compares it to the path community before forwarding anything).
    """

    uow: UnitOfWork

    async def __call__(self, *, server_id: ServerId) -> CommunityId | None:
        async with self.uow:
            server = await self.uow.servers.get_by_id(server_id)
        return server.community_id if server is not None else None


@dataclass(frozen=True)
class ListServers:
    """List the servers in a community (server:read)."""

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId) -> list[Server]:
        async with self.uow:
            return await self.uow.servers.list_for_community(community_id)


@dataclass(frozen=True)
class CountRunningServers:
    """Count the servers observed ``running``, in every community (issue #4805).

    The admin Overview's figure. Only ``running`` counts: a server starting,
    stopping, restarting, crashed, stopped or ``unknown`` does not, whatever its
    desired state. Gated by the platform-admin axis at the edge, so no community
    scope applies.
    """

    uow: UnitOfWork

    async def __call__(self) -> int:
        async with self.uow:
            servers = await self.uow.servers.list_all()
        return sum(
            1 for server in servers if server.observed_state is ObservedState.RUNNING
        )


@dataclass(frozen=True)
class BedrockJoinability:
    """Whether a server's Bedrock response fields should be surfaced (issue #1555).

    ``ServerResponse.bedrock_address``/``bedrock_port`` are non-null only when the
    server ALSO carries at least one *enabled* Geyser copy -- a disabled Geyser is
    not listening on its RakNet port, so surfacing the address would advertise a
    join target nothing answers. This uses the same ``has_enabled_geyser``
    predicate as the Bedrock tunnel dispatch skip
    (``ServersServerStateSink._sync_bedrock_tunnel``, issue #1544), so the two
    never drift on what counts as "Bedrock enabled".

    Two entry points: :meth:`for_server` for the single-server response
    endpoints, :meth:`for_servers` batched for the servers list endpoint (so
    listing does not add one plugin query per server).
    """

    uow: UnitOfWork

    async def for_server(self, server_id: ServerId) -> bool:
        async with self.uow:
            plugins = await self.uow.plugins.list_for_server(server_id)
        return has_enabled_geyser(plugins)

    async def for_servers(
        self, server_ids: Sequence[ServerId]
    ) -> AbstractSet[ServerId]:
        async with self.uow:
            return await self.uow.plugins.enabled_geyser_server_ids(server_ids)


@dataclass(frozen=True)
class EnabledBackupSchedules:
    """Whether a server has an enabled ``backup`` schedule (issue #4167).

    The server read's ``has_enabled_backup_schedule`` and the status snapshot's:
    with no retention policy, such a server keeps every scheduled backup, so
    the WebUI warns any ``backup:read`` holder from it without reading the
    schedules, which need ``schedule:read``. Derived from the schedule rows at
    read time, so it never goes stale. :meth:`for_servers` is the batched form
    for the servers list and the community snapshot.
    """

    uow: UnitOfWork

    async def for_server(self, server_id: ServerId) -> bool:
        return server_id in await self.for_servers([server_id])

    async def for_servers(
        self, server_ids: Sequence[ServerId]
    ) -> AbstractSet[ServerId]:
        async with self.uow:
            return await self.uow.schedules.enabled_backup_server_ids(server_ids)


def _with_row(
    base: bytes,
    *,
    overrides: dict[str, str] | None,
    removed_overrides: AbstractSet[str],
    game_port: int | None,
) -> bytes:
    """``base`` with what the row says for an edit (:meth:`UpdateServer.
    _sync_properties`): ``overrides`` applied, ``removed_overrides`` taken out
    and the tracked ``game_port`` set."""

    updated = base if overrides is None else apply_overrides(base, overrides)
    if removed_overrides:
        updated = remove_keys(updated, removed_overrides)
    if game_port is not None:
        updated = set_server_port(updated, game_port)
    return updated


def _rewrite_of(
    current: bytes,
    *,
    overrides: dict[str, str] | None,
    removed_overrides: AbstractSet[str],
    game_port: int | None,
    utf8: bool,
) -> bytes | None:
    """The file the rewrite :func:`_with_row` makes of ``current`` writes, or
    ``None`` when it writes nothing, as the server would read the same file."""

    updated = _with_row(
        current,
        overrides=overrides,
        removed_overrides=removed_overrides,
        game_port=game_port,
    )
    return None if same_properties(current, updated, utf8=utf8) else updated


@dataclass(frozen=True)
class UpdateServer:
    """Edit a server's name/config/game port (server:update).

    The at-rest gate is split by config semantics (issue #115). A config update
    that touches **only** operationally-safe keys (``_SAFE_CONFIG_KEYS`` — the
    cadence knobs, read by API-side schedulers and never shipped into the working
    set) is allowed in any state: the change is a plain config UPDATE the next
    scheduler tick picks up, so it is race-honest without stopping the server. Any
    other config change — touching a working-set key, or adding/removing/modifying
    an unsafe key — keeps the at-rest requirement, as does a name change or a game
    port change.

    A per-server snapshot-interval override carried on ``config`` is validated
    against ``min_interval_seconds`` (the thrash floor, CONFIGURATION.md Section
    5.4) and a one-year maximum (issue #4940): a below-floor, above-maximum or
    non-integer value is rejected (FR-DATA-7), surfaced as 422 at the edge.
    Validation runs **before** the state gate, so a below-floor override on a
    running server is a 422, not a 409 (the precedence ruling).

    A **game port** change (issue #311) is at-rest only and validated like create:
    the new port must be in the configured range (422 out of range), free
    deployment-wide and not reserved (409 taken), the deployment-wide
    ``UNIQUE(game_port)`` the ultimate backstop (#261). It rewrites
    ``server-port=<port>`` in the at-rest ``server.properties`` through the file
    write seam so the DB ``game_port`` and
    the real bind port stay in sync; a server with no properties file is refused
    (#2623) rather than handed a file holding only the port line. The range check
    runs before the state gate (the same 422-before-409 precedence); the file
    rewrite happens after the DB commit (#1705) so a commit failure (e.g. a
    unique-violation race) does not leave the file and row out of step.

    The file is read before the commit too, and an edit whose rewrite would
    leave it past 4 MiB, as written or once the next start has written its
    seed over it, is :class:`FileTooLargeError`, with nothing committed (issue
    #5125, :meth:`_check_properties`).

    The inverse divergence, a committed row and a failed file write, is repaired
    by a retry (issue #2825), with the two exceptions below. An edit that finds
    the server quiescent brings the file to what the row says for what the edit
    carries, whether or not it changed the row: the retry finds the row already
    as it asks, so only the file can say what is still owed. A ``game_port`` or
    a ``config`` brings the tracked port. A ``config`` brings the overrides when
    it changes them or is the config the row already holds, as a retry's is;
    one that changes only other keys, such as the memory limit, leaves the
    file's overrides alone, so a value the console wrote there (``/whitelist``
    writes ``white-list``) is not taken back. Hence the first exception: once
    such an edit has come after the failed one, the retry's ``config`` is no
    longer the row's and writes no overrides; sending the row's own does.
    An edit of a server a Worker still holds, which only a safe-keys-only edit
    can be, leaves the file to a later one. An override the failed edit removed
    is the other exception: the row no longer names it, so its line stays in
    the file until it is removed there, which the files API allows for a key
    the platform does not manage.

    A **config-overrides** edit on a server whose ``server.properties`` is absent
    seeds the whole platform half before applying the overrides (issue #2810), so
    the published file is never overrides-only. That is the restore's posture
    (#2621), and it heals the very file the port rewrite above refuses to write
    over — the refusal is a transient state, not a dead end.
    """

    uow: UnitOfWork
    clock: Clock
    file_store: FileStore
    port_range: PortRange
    min_interval_seconds: int = 0
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # Operator-configurable ceiling for memory-limit validation (issue #1069).
    # ``None`` preserves the hardcoded 1 TiB ceiling.
    max_memory_limit_mb: int | None = None
    # The deployment's public base URL, which the ``resource-pack`` line of a
    # seeded platform half points at (the same value :class:`RestoreBackup` and
    # :class:`AssignResourcePack` write).
    public_base_url: str = ""
    # Fills in ``rcon.password`` when the platform half is seeded from scratch
    # (issue #2810). Injected so tests are deterministic.
    token_generator: Callable[[], str] = field(default=new_rcon_password)

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        game_port: int | None = None,
        slug: str | None = None,
        authorize: Callable[[str], Awaitable[bool]],
    ) -> Server:
        # Validate the slug format before any DB work (422 beats 409, same
        # precedence as the port range check).
        if slug is not None:
            validate_slug(slug)
        new_name = None if name is None else ServerName(name)
        if config is not None:
            # System-managed JAR keys are silently stripped from client input
            # (#1965): the existing on-row values are restored once the
            # server is read from the DB (before the config diff).
            _strip_system_jar_keys(config)
            # The size bound is measured again with the alias the edge merged,
            # whose memory limit may be wider than the 7 digits the edge counts,
            # and without the JAR keys, which only a start writes and an export
            # leaves out, so a config create takes is one this takes too (issue
            # #5082). It comes first, as on create.
            check_config_size(config)
            # A retired platform key (``backup_interval_hours``, #1840) 422s
            # before any write, so it is never written into server.properties.
            _reject_retired_config_keys(config)
            # Validate the overrides carried on config before any write; each
            # raises on a bad value. The snapshot interval (FR-DATA-7) is
            # validated the same way.
            override_from_config(config, floor=self.min_interval_seconds)
            # The per-server memory limit (#705) is validated the same way: a
            # bad shape/range 422s before any write. The ceiling is overridden
            # by the operator-configurable max (issue #1069). Range only — host
            # capacity is the deferred placement sub-issue #710.
            memory_limit_from_config(config, ceiling_mb=self.max_memory_limit_mb)
            # The per-server CPU allocation (#722) is validated the same way: a
            # bad shape/range 422s before any write. A soft relative share, not a
            # hard cap; range only — host capacity is the deferred placement
            # sub-issue #710.
            cpu_allocation_from_config(config)
        if game_port is not None and game_port not in self.port_range:
            # Range is a pure 422 that runs before the state gate (the precedence
            # ruling), so an out-of-range port on a running server is a 422.
            raise PortOutOfRangeError(str(game_port))
        # Another community's server is not found before the lock (issue #4220).
        async with self.uow:
            found = await self.uow.servers.get_by_id(server_id)
        if found is None or found.community_id != community_id:
            raise ServerNotFoundError(str(server_id.value))
        # Every edit — including a no-op PATCH that touches nothing — requires
        # ``server:update`` (the conservative default, so a PATCH cannot leak
        # server detail or act as a state oracle without any permission). It is
        # checked after existence (a missing server is 404, no existence signal)
        # and before the lock, so a held lock is no 409 to a caller without it
        # (issue #4510). The per-key ``backup:schedule`` branch (#458) is gone:
        # the backup cadence moved to the general scheduler (#1840).
        if not await authorize(_SERVER_UPDATE_PERMISSION):
            raise PermissionDeniedError(_SERVER_UPDATE_PERMISSION)
        # Hold the per-server lifecycle lock around the read-check-mutate-commit
        # transaction (issue #827): the at-rest gate and the same-transaction
        # server.properties rewrite must serialize against a concurrent start, so a
        # start cannot flip desired=running between the at-rest check and the commit.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await self.uow.servers.get_by_id(server_id)
                if server is None or server.community_id != community_id:
                    raise ServerNotFoundError(str(server_id.value))
                # Restore system-managed JAR keys from the existing config
                # into the (already-stripped) client config before the diff,
                # so they do not appear as "changed" (#1965). The write leaves
                # them as the row holds them then, so a start that records its
                # delivered JAR after this read keeps it (#4801).
                if config is not None:
                    for jar_key in SYSTEM_JAR_CONFIG_FIELDS:
                        if jar_key in server.config:
                            config[jar_key] = server.config[jar_key]
                # The config diff drives the at-rest gate (issue #115): it applies
                # unless this is a safe-keys-only config edit — a config update
                # whose changed keys are all in ``_SAFE_CONFIG_KEYS``, with no name
                # change and no port change, may run in any state.
                changed_keys = (
                    set()
                    if config is None
                    else _changed_config_keys(server.config, config)
                )
                # Slug rename is safe while running (routing is consulted only at
                # join time; RELAY.md Section 3). The at-rest gate fires only for
                # name/port changes and unsafe-key config edits.
                safe_only = (
                    new_name is None
                    and game_port is None
                    and (config is None or changed_keys <= _SAFE_CONFIG_KEYS)
                )
                # The gated edits rewrite server.properties, which a final
                # snapshot still in flight would publish over (issue #3998).
                if not safe_only and not server.is_quiescent():
                    raise server.not_quiescent_error(ServerNotStoppedError)
                if new_name is not None and new_name != server.name:
                    clash = await self.uow.servers.get_by_community_and_name(
                        community_id, new_name
                    )
                    if clash is not None and clash.id != server_id:
                        raise ServerNameAlreadyExistsError(new_name.value)
                    server.name = new_name
                # The file is written after the DB commit (#1705), so a commit
                # failure does not leave the file and row out of step.
                overrides: dict[str, str] | None = None
                removed_overrides: AbstractSet[str] = frozenset()
                if config is not None:
                    old_overrides = properties_overrides(server.config)
                    new_overrides = properties_overrides(config)
                    # The overrides are written when this edit changes them, or
                    # when it sends the config the row already holds, as the
                    # retry of a failed edit does (issue #2825). An edit that
                    # changes only other keys, such as the memory limit, leaves
                    # the file's values alone: one the console wrote there, as
                    # /whitelist writes white-list, is not taken back.
                    if new_overrides != old_overrides or not changed_keys:
                        overrides = new_overrides
                    # Overrides this edit drops leave the file too (#1242). The
                    # row keeps no trace of them, so only this request can say
                    # their lines go.
                    removed_overrides = old_overrides.keys() - new_overrides.keys()
                    server.config = config
                port_changed = False
                if game_port is not None and game_port != server.game_port:
                    # Uniqueness check excluding the server's own current port;
                    # the file rewrite is deferred to after commit (#1705). A
                    # reserved port (the relay binds, #1002, and the RCON port,
                    # #4543) is refused like a taken one, as create refuses it.
                    taken = await self.uow.servers.list_game_ports()
                    if server.game_port is not None:
                        taken.discard(server.game_port)
                    if game_port in taken or game_port in self.port_range.reserved:
                        raise PortAlreadyTakenError(str(game_port))
                    port_changed = True
                    server.game_port = game_port
                # Only a server no Worker holds has its file brought in line:
                # a final snapshot still in flight would publish over it
                # (#3998). A safe-keys-only edit passes the gate above in any
                # state, so it is asked here.
                sync_file = (
                    config is not None or game_port is not None
                ) and server.is_quiescent()
                if sync_file:
                    # Before the commit, so a refusal leaves the row as it was.
                    await self._check_properties(
                        server,
                        overrides=overrides,
                        removed_overrides=removed_overrides,
                        port_changed=port_changed,
                    )
                if slug is not None and slug != server.slug:
                    # Uniqueness check excluding the server's own current slug
                    # (a server renaming to its own slug is a no-op, not a conflict).
                    # The deployment-wide UNIQUE(slug) constraint backstops a racer.
                    clash = await self.uow.servers.get_by_slug(slug)
                    if clash is not None and clash.id != server_id:
                        raise SlugAlreadyTakenError(slug)
                    server.slug = slug
                server.updated_at = self.clock.now()
                # The row is written as gated above only while the lock still
                # holds (issue #3927).
                await lock.ensure_held()
                await self.uow.servers.update(server)
                await self.uow.commit()
            if sync_file:
                await self._sync_properties(
                    server,
                    overrides=overrides,
                    removed_overrides=removed_overrides,
                    port_changed=port_changed,
                    lock=lock,
                )
            return server

    async def _check_properties(
        self,
        server: Server,
        *,
        overrides: dict[str, str] | None,
        removed_overrides: AbstractSet[str],
        port_changed: bool,
    ) -> None:
        """Refuse, before the commit, an edit :meth:`_sync_properties` could not
        write.

        A port change needs the file: the rewrite keeps its other keys, and
        treating an absent one as empty republishes only the keys being written,
        without ``rcon.password``, the credential the control plane quiesces,
        stops, queries and sends console commands with (issue #2623). That is
        :class:`ServerPropertiesMissingError`. Any other edit seeds an absent
        file, with the overrides a config of at most 64 KiB holds.

        The rewrite of a file that exists must leave it at most 4 MiB, the most
        the Worker reads at start, as written and once the next start has
        written its seed over it, before and after the file's other lines with a
        43-character password (:func:`properties_fit`, issues #5050, #5125). It
        is measured with the row's port, the new one for a port change. A
        rewrite the server would read as the same file writes nothing, so it is
        not refused. Otherwise it is :class:`FileTooLargeError`. The measure
        parses the whole file, which takes seconds at 4 MiB of short lines, so
        it runs on a thread. A store failure reading the file propagates:
        nothing has committed.

        Nor may the rewrite leave a file in which a Java the server may run on
        reads the ``server-port`` it writes otherwise than written, or another
        platform-managed key otherwise than before (issue #5128). Java 7 and 8
        read some crafted lines otherwise than later Javas do, so rewriting or
        removing an override's line can change which line they read as a key.
        The file is read as the files guard reads a write
        (:func:`refuse_platform_key_change`), and such a rewrite is
        :class:`PlatformManagedKeyError`.
        """

        current = await read_properties(
            self.file_store, community_id=server.community_id, server_id=server.id
        )
        if current is None:
            if port_changed:
                raise ServerPropertiesMissingError(
                    str(server.id.value), committed=False
                )
            return
        updated = await asyncio.to_thread(
            _rewrite_of,
            current,
            overrides=overrides,
            removed_overrides=removed_overrides,
            game_port=server.game_port,
            utf8=reads_properties_as_utf8(server.mc_version),
        )
        if updated is None:
            return
        if not await asyncio.to_thread(
            properties_fit, updated, game_port=server.game_port
        ):
            raise FileTooLargeError(str(server.id.value))
        await refuse_platform_key_change(
            current,
            updated,
            at_rest=True,
            seeded=server.game_port is not None,
            written=frozenset() if server.game_port is None else {SERVER_PORT_KEY},
        )

    async def _sync_properties(
        self,
        server: Server,
        *,
        overrides: dict[str, str] | None,
        removed_overrides: AbstractSet[str],
        port_changed: bool,
        lock: HeldLifecycleLock,
    ) -> None:
        """Make the at-rest ``server.properties`` say what the committed row says.

        The row's tracked port, ``server-port=<game_port>`` (#311), is applied to
        the current file, and so are *overrides*, the config's overrides when
        ``__call__`` found them owed (#1209); ``removed_overrides``, the
        overrides this edit dropped, are taken out (#1242). The file is written
        only when the server would read something else from the result
        (:func:`same_properties`, decoding the file as the server's
        ``mc_version`` does), as each write retains a version and advances the
        generation.

        The comparison is with the file, not with what the row held before this
        edit (issue #2825). The row commits first (#1705), so a write that fails
        leaves the row changed and the file not, and a retry finds the row
        already as it asks. The retry then writes what the failed edit did not,
        and for the tracked port so does any other edit that carries a
        ``game_port`` or a ``config``, whatever split the row and the file
        apart. The overrides are the exception: they reach here only when
        ``__call__`` finds them owed, and a ``config`` edit that changed only
        other keys, such as the memory limit, leaves them unwritten. A retry
        sent after such an edit leaves them unwritten too, as its ``config``
        neither changes them nor equals the row's; a ``config`` equal to the
        row's writes them. A removal is the one thing no retry can write
        again: the row no longer names the dropped key, so a retry leaves its
        line in the file.

        An absent file is never treated as empty (issue #2623): that would
        publish a file holding only the keys written here, without
        ``rcon.password``, the credential the control plane quiesces, stops,
        queries and sends console commands with. With overrides to write or
        remove, they are written onto a seeded platform half instead (issue
        #2810), the values a restore re-applies (#2621): the tracked
        ``game_port`` (a legacy ``None`` row owns none, so no port line), a fresh
        RCON password and the assignment row's pack. Otherwise a port change raises
        :class:`ServerPropertiesMissingError`; ``__call__`` checks for the file
        before it commits, so reaching that raise means the file went away in
        between. Any other edit leaves an absent file alone.

        A storage failure of the read or the write, or a lifecycle lock found lost
        before the write, is :class:`WorkingSetSeedFailedError` (mapped to 503):
        the row is committed by then, so the edit stands and only the file may be
        behind it.
        """

        community_id, server_id = server.community_id, server.id
        try:
            current = await read_properties(
                self.file_store, community_id=community_id, server_id=server_id
            )
        except Exception as exc:
            _logger.warning(
                "reading server.properties for a server update failed; the "
                "update is committed and the file may be behind it",
                extra={"server_id": str(server_id.value)},
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
        if current is not None:
            base = current
        elif overrides or removed_overrides:
            base = apply_platform_properties(
                b"",
                game_port=server.game_port,
                rcon_password=self.token_generator(),
                resource_pack=await assigned_resource_pack(
                    self.uow,
                    server_id=server_id,
                    public_base_url=self.public_base_url,
                ),
            )
        elif port_changed:
            raise ServerPropertiesMissingError(str(server_id.value), committed=True)
        else:
            return
        updated = _with_row(
            base,
            overrides=overrides,
            removed_overrides=removed_overrides,
            game_port=server.game_port,
        )
        if current is not None and same_properties(
            current, updated, utf8=reads_properties_as_utf8(server.mc_version)
        ):
            return
        # An in-place working-set write (issue #3927). The row is committed by
        # now, so a lost lock is the post-commit failure a failed write is: 503
        # seed_failed, audited as the change that stands, not lifecycle_lock_lost.
        try:
            await lock.ensure_held()
        except LifecycleLockLostError as exc:
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
        try:
            # server.properties: a fixed root name the member-name rule admits, so this
            # write does not ask it (issue #4008).
            await self.file_store.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=_PROPERTIES_REL_PATH,
                content=updated,
            )
        except Exception as exc:
            _logger.warning(
                "rewriting server.properties for a server update failed; the "
                "update is committed and the file may not carry it",
                extra={"server_id": str(server_id.value)},
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc


@dataclass(frozen=True)
class DeleteServer:
    """Delete a stopped server, prune its Storage, and sweep its grants (server:delete).

    Storage retention (issue #777): a deleted server keeps exactly two artifacts,
    neither with a DB row (rows cascade with the server delete):

    1. **The latest backup archive, if any** — the newest backup by ``created_at``
       whose archive the store lists is retained; every other archive is deleted
       (archive-first per the DeleteBackup convention, so an archive is never
       orphaned with a live row). A newer row whose archive is gone (a dangling
       row) is passed over (issue #4815). Selection is otherwise the literal
       latest-by-``created_at`` regardless of ``health`` (owner ruling on #777:
       "latest existing"): a QUARANTINED newest archive is still the one kept.
       The mandatory working-set tar.gz below is the safety net — it is strictly
       newer and always healthy enough to re-import.
    2. **The current working set, packed as a final tar.gz** — mandatory and
       fail-closed: the pack runs through the backup seam BEFORE the row delete, so
       a pack failure aborts the whole delete and the working set is never silently
       lost. A server with no published snapshot has nothing to pack (no-op).

    Once the other archives are deleted, and before the row is, it records which
    archive it kept, or that it kept none, at the server root (issue #4165). An
    archive that lands under the server after the delete is then told apart from
    the kept one, and the row-less archive reclaim deletes it past its grace.

    The pack and the archive prune happen before the row delete so a crash between
    the Storage work and the commit leaves the server row intact (the delete is
    simply retried), never a server whose Storage is pruned but row survives with a
    dangling backup index.

    Once the pack is durable and before the prune removes anything, it marks the
    row ``deletion_incomplete`` in a transaction of its own (issue #4813). A row
    that survives a failed delete then refuses every write to its working set and
    every start, so the retry finds no new working set to pack over the
    ``final.tar.gz`` the first attempt kept.

    Two-transaction shape (the DeleteBackup pattern): the at-rest check and the
    destructive prune live in separate transactions with a potentially minutes-long
    pack between them. The whole sequence runs under the per-server lifecycle lock
    (#827): ``StartServer`` takes the same lock for its desired-state flip, so a
    start cannot flip ``desired=running`` between the at-rest check and the commit —
    it blocks until this delete releases, then 409s on the now-deleted (or still
    at-rest) row. The final transaction still re-checks ``is_at_rest()`` as
    belt-and-suspenders — redundant while the real lock is wired, but it keeps the
    never-delete-a-running-server invariant if the lock is ever a no-op.

    The backups list is read in that SAME final transaction (not before the pack):
    a backup created during the pack window would otherwise be neither the head nor
    in the deletable tail and would survive as a third orphan archive. Reading it
    fresh keeps the "latest existing at delete time" head and prunes every other
    archive before the rows cascade.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # Forget the server's in-memory Bedrock tunnel credential on delete (issue
    # #1544), or a stale entry lingers and keeps validating for a gone server.
    # Defaults to a no-op so non-relay construction sites need not wire it.
    bedrock_tunnel: BedrockTunnelCredentials = NullBedrockTunnelCredentials()
    # Report the committed delete to the connected Workers (issue #3679), so one
    # that stays connected reclaims the server's leftover container and scratch
    # instead of keeping them until it next registers. Defaults to a no-op so
    # construction sites without a control plane need not wire it.
    deleted_server_reclaim: DeletedServerReclaim = NullDeletedServerReclaim()

    async def __call__(self, *, community_id: CommunityId, server_id: ServerId) -> None:
        # Another community's server is not found before the lock (issue #4220).
        async with self.uow:
            found = await self.uow.servers.get_by_id(server_id)
        if found is None or found.community_id != community_id:
            raise ServerNotFoundError(str(server_id.value))
        # Hold the per-server lifecycle lock across the at-rest check, the
        # (possibly minutes-long) pack, and the final row-delete commit (issue
        # #827): a start cannot flip desired=running anywhere in this window, since
        # StartServer takes the same lock for its desired-state flip and blocks
        # until this delete releases. This closes the check-then-pack TOCTOU; the
        # second-transaction re-check below is now belt-and-suspenders (it only
        # fires if the lock is ever a no-op), kept rather than removed.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await self.uow.servers.get_by_id(server_id)
                if server is None or server.community_id != community_id:
                    raise ServerNotFoundError(str(server_id.value))
                if not server.is_at_rest():
                    raise ServerNotStoppedError(str(server_id.value))
                if server.assigned_worker_id is not None:
                    raise ServerAssignedError(str(server_id.value))
            # What this delete has changed in Storage, for a failure before its row
            # delete commits (issue #3961). The audit row has no column for it, so
            # the steps are logged.
            done: list[str] = []

            async def fence() -> None:
                await lock.ensure_held()
                # The store calls this after the pack and before it removes
                # anything, so a row that survives a later failure is marked
                # (issue #4813). Its own transaction: the row delete's may fail.
                async with self.uow:
                    await self.uow.servers.mark_deletion_incomplete(server_id)
                    await self.uow.commit()
                done.append("working-set prune started")

            try:
                # Pack the working set into the retained final tar.gz first. This is
                # mandatory and fail-closed (#777): if it raises, the row is untouched
                # and the whole delete fails rather than dropping the latest state. The
                # prune advances the store generation, never lowers it (#3434; the
                # adapters' prune_to_final_snapshot guarantees it), so if the commit
                # below fails the surviving row's next publish still mints a generation
                # above any scratch a Worker holds.
                #
                # The store confirms the lock after the pack and before it removes
                # anything, under its own per-server lock (issue #3927): a check here
                # would leave the whole pack unguarded.
                await self.backup_store.prune_to_final_snapshot(
                    community_id=community_id,
                    server_id=server_id,
                    fence=fence,
                )
                done.append("working-set prune finished")
                async with self.uow:
                    # Re-check at-rest in the final transaction as belt-and-suspenders:
                    # the lifecycle lock already blocks a concurrent start for the whole
                    # delete, so this cannot fire in normal operation, but it keeps the
                    # never-delete-a-running-server invariant if the lock is ever
                    # mis-wired (e.g. a NullLifecycleLock), independent of the lock.
                    server = await self.uow.servers.get_by_id(server_id)
                    if server is None or server.community_id != community_id:
                        raise ServerNotFoundError(str(server_id.value))
                    if not server.is_at_rest():
                        raise ServerNotStoppedError(str(server_id.value))
                    if server.assigned_worker_id is not None:
                        raise ServerAssignedError(str(server_id.value))
                    # Filesystem-driven archive prune (#1707): list every archive
                    # ref that physically exists on storage, regardless of whether a
                    # metadata row tracks it. This catches both row-tracked archives
                    # and orphans (archives written before their row committed, or
                    # whose row commit failed). The newest DB row whose archive is
                    # listed is the retained head (a newer row may be dangling,
                    # issue #4815); every other physical archive is deleted.
                    backups = await self.uow.backups.list_for_server(server_id)
                    all_refs = await self.backup_store.list_archive_refs(
                        community_id=community_id, server_id=server_id
                    )
                    head_ref = next(
                        (b.storage_ref for b in backups if b.storage_ref in all_refs),
                        None,
                    )
                    # Each archive delete, and the record and the row delete below,
                    # rely on the lock (issue #3927).
                    for ref in all_refs:
                        if ref != head_ref:
                            await lock.ensure_held()
                            await self.backup_store.delete(
                                community_id=community_id,
                                server_id=server_id,
                                storage_ref=ref,
                            )
                            done.append(f"archive {ref} deleted")
                    await lock.ensure_held()
                    # Record the archive this delete kept before the row goes
                    # (issue #4165): the row-less archive reclaim deletes every
                    # other archive under the deleted server, and once the rows
                    # cascade nothing else names it. Written on every attempt, so
                    # a retry whose head changed records its own.
                    await self.backup_store.record_kept_archive(
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=head_ref,
                    )
                    done.append("kept-archive record written")
                    # The server's resource grants cascade from the row (Section 10).
                    await self.uow.servers.delete(server_id)
                    await self.uow.commit()
            except Exception as exc:
                if not done:
                    # Nothing was removed: the delete failed as it always did.
                    raise
                # The prune got past its lock check, so Storage changed while the
                # row stays: the edge audits the attempt (issue #3961).
                _logger.warning(
                    "deleting the server failed before its row delete, after: %s; "
                    "the row stays",
                    ", ".join(done),
                    extra={"server_id": str(server_id.value)},
                )
                raise ServerDeleteIncompleteError(
                    str(server_id.value), cause=exc
                ) from exc
        # Forget the deleted server's Bedrock tunnel credential (issue #1544).
        # After the commit and outside the lock: the row is gone, so an at-rest
        # server that had a lingering entry (e.g. left at observed=unknown) can
        # never re-mint it, and evicting before a failed commit would drop a
        # still-live server's credential. Idempotent when none is held.
        self.bedrock_tunnel.close(server_id)
        # Only after the commit, for the same reason: a Worker's scratch may be the
        # latest copy of a server whose delete did not commit. Server ids are minted
        # once (uuid4) and never reused, so the report cannot reach a later server.
        await self.deleted_server_reclaim.reclaim(server_id)
