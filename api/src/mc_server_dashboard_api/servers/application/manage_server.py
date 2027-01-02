"""Use cases that create, read, edit and delete servers.

They run after the route's authorization dependency has admitted the caller
(REQUIREMENTS.md Section 6.4) and do only the data work, except
:class:`UpdateServer`, which asks for ``server:update`` itself.

A community-scoped use case reports a server of another community as not found, so it
gives no cross-community existence signal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Any

from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.log_cause import log_cause
from mc_server_dashboard_api.servers.application.platform_properties import (
    assigned_resource_pack,
    read_assigned_resource_pack,
    read_properties,
    refuse_platform_key_change,
)
from mc_server_dashboard_api.servers.application.storable import storable
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    finish_first,
    refuse_owed_steps,
)
from mc_server_dashboard_api.servers.domain.backup_store import BackupArchiveStore
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import (
    BedrockTunnelCredentials,
    NullBedrockTunnelCredentials,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.config_bounds import (
    ConfigTooLargeError,
    check_config_size,
    overrides_as_text,
)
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
    BackupStorageUnavailableError,
    FileTooLargeError,
    InvalidCpuAllocationError,
    InvalidMemoryLimitError,
    InvalidSnapshotIntervalError,
    LifecycleLockLostError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    PortAlreadyTakenError,
    PortOutOfRangeError,
    RetiredConfigKeyError,
    ServerAssignedError,
    ServerConfigChangedError,
    ServerDeleteIncompleteError,
    ServerNameAlreadyExistsError,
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
    read_values,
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
from mc_server_dashboard_api.servers.domain.store_ownership import StoreOwnership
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

# The only edition the version catalog serves (FR-VER-1).
_SUPPORTED_EDITION = "java"

# The EULA-acceptance file Mojang's server reads on start. Seeding it with
# ``eula=true`` at create, when the operator accepts, lets the first start through the
# EULA check. The trailing newline matches the file Mojang writes.
_EULA_REL_PATH = "eula.txt"
_EULA_ACCEPTED_CONTENT = b"eula=true\n"

# The server.properties Mojang's server reads on start.
_PROPERTIES_REL_PATH = "server.properties"

# The waits, in seconds, before each retry of the write that ends a creation after a
# transient failure: three attempts in all.
_END_CREATION_RETRY_DELAYS = (0.2, 0.5)

_logger = logging.getLogger(__name__)

# Config keys safe to edit in any server state. A key qualifies only if it is read
# solely by an API-side scheduler that re-reads ``server.config`` each tick, and never
# shipped into the running server's working set: editing it changes only what the next
# tick observes. A key the Worker materialises into the live server is not safe and
# needs the server at rest.
_SAFE_CONFIG_KEYS = frozenset({SNAPSHOT_INTERVAL_CONFIG_KEY})

# Config keys that carry no meaning any more: the backup cadence is a ``backup``
# schedule (DATABASE.md Section 8). A create or update that sends one is refused (422)
# rather than writing it into ``server.properties`` as an override; an import drops it.
_RETIRED_CONFIG_KEYS = frozenset({"backup_interval_hours"})

# The errors :meth:`CreateServer._check_config` refuses a config value with.
_CONFIG_REFUSALS = (
    RetiredConfigKeyError,
    PlatformManagedKeyError,
    InvalidSnapshotIntervalError,
    InvalidMemoryLimitError,
    InvalidCpuAllocationError,
)

# Config keys that are not server.properties overrides. Every other key of the config is
# treated as a server.properties key-value pair and written into the file on create and
# update.
_RESERVED_CONFIG_KEYS = (
    frozenset(
        {
            MEMORY_LIMIT_CONFIG_KEY,
            CPU_ALLOCATION_CONFIG_KEY,
            SNAPSHOT_INTERVAL_CONFIG_KEY,
            # System-written JAR keys: only the start path writes them.
            JAR_KEY_CONFIG_FIELD,
            JAR_SOURCE_CONFIG_FIELD,
            JAR_DELIVERED_CONFIG_FIELD,
        }
    )
    # Platform-managed server.properties keys: the platform sets them, and user config
    # must not override them.
    | PLATFORM_MANAGED_KEYS
)

# The permission code the update gate evaluates. A bare string keeps this module free of
# community-context value objects; the edge maps a denial to the 403 ``permission``
# member.
_SERVER_UPDATE_PERMISSION = "server:update"


def _strip_system_jar_keys(config: dict[str, Any]) -> None:
    """Remove the system-written JAR keys from client-supplied config, in place.

    A client-supplied value could pin an arbitrary pooled JAR, bypassing version
    validation. They are dropped silently rather than refused, as a client may send back
    the config it read.
    """

    for key in SYSTEM_JAR_CONFIG_FIELDS:
        config.pop(key, None)


def _reject_unsettable_config_keys(config: dict[str, Any]) -> None:
    """Refuse a config that carries a retired platform key, or a ``server.properties``
    key the platform manages.

    Raises :class:`RetiredConfigKeyError` or :class:`PlatformManagedKeyError`, naming
    the first offending key.
    """

    retired = sorted(_RETIRED_CONFIG_KEYS & config.keys())
    if retired:
        raise RetiredConfigKeyError(retired[0])
    managed = sorted(PLATFORM_MANAGED_KEYS & config.keys())
    if managed:
        raise PlatformManagedKeyError(managed[0])


def _changed_config_keys(current: dict[str, Any], incoming: dict[str, Any]) -> set[str]:
    """Return the keys added, removed, or whose value changed between configs."""

    return {
        key
        for key in current.keys() | incoming.keys()
        if (key in current) != (key in incoming)
        or current.get(key) != incoming.get(key)
    }


def properties_overrides(config: dict[str, Any]) -> dict[str, str]:
    """Extract the server.properties key-value pairs from a config dict.

    Every key that is not reserved. Each value is text (``overrides_as_text``).
    """

    return {
        key: value for key, value in config.items() if key not in _RESERVED_CONFIG_KEYS
    }


def _overrides_to_write(
    held: dict[str, Any], config: dict[str, Any]
) -> dict[str, str] | None:
    """The overrides an edit from ``held``, the row's config, to ``config`` writes into
    ``server.properties``, or ``None`` when it writes none.

    They are written when the edit changes them, or when it sends the config the row
    already holds, as the retry of a failed edit does (:class:`UpdateServer`). The
    system-written JAR keys are left out of that comparison.
    """

    overrides = properties_overrides(config)
    held, sent = dict(held), dict(config)
    _strip_system_jar_keys(held)
    _strip_system_jar_keys(sent)
    if overrides != properties_overrides(held) or held == sent:
        return overrides
    return None


def config_after_restore(
    config: dict[str, Any], properties: bytes, *, mc_version: str
) -> dict[str, Any]:
    """``config`` with its overrides as ``properties``, the restored file, has them.

    Each override takes the file's value, as a save stores one
    (:func:`~..domain.config_bounds.overrides_as_text`), and one the file does not set
    is dropped. So is one that cannot be stored: a value with a NUL or a lone
    surrogate, and the longest ones while the config is past its cap. The other keys
    stay. A key that only the file has is not taken: the file does not tell an override
    from a line the server wrote.
    """

    values = read_values(properties, utf8=reads_properties_as_utf8(mc_version))
    overrides = overrides_as_text(
        {
            key: values[key]
            for key in properties_overrides(config)
            if key in values and storable(values[key])
        }
    )
    restored = {
        key: overrides.get(key, value)
        for key, value in config.items()
        if key in overrides or key in _RESERVED_CONFIG_KEYS
    }
    for key in sorted(overrides, key=lambda key: len(overrides[key]), reverse=True):
        try:
            check_config_size(restored)
            break
        except ConfigTooLargeError:
            _logger.warning("a restored override does not fit the config: %r", key[:64])
            del restored[key]
    return restored


def _parse_server_type(value: str) -> ServerType:
    try:
        return ServerType(value)
    except ValueError as exc:
        raise UnknownServerTypeError(value) from exc


@dataclass(frozen=True)
class CreateServer:
    """Create a server within a community (server:create, FR-SRV-1).

    The requested ``(server_type, mc_version)`` is validated against the global version
    catalog before the row is staged; the JAR is fetched on first start.

    The server gets a **game port**: the lowest free in-range port of ``port_range``, or
    an operator-supplied ``game_port`` validated against the range (422) and the taken
    set (409). ``UNIQUE(game_port)`` is the ultimate guard; the pre-read turns the
    common case into a typed error. A create that chose no port and loses its picked
    port to a racer's commit picks again once.

    After the row commits, the **initial working set** is seeded through
    :meth:`FileStore.write_file`: ``server.properties``
    (:meth:`_seed_initial_working_set`), and ``eula.txt`` when ``accept_eula`` is true.
    A storage failure there is :class:`WorkingSetSeedFailedError` (503). The committed
    row stays, and cannot start: the remedy is to delete it and create or import it
    again.

    The row is added with ``creation_incomplete`` set, and the creation ends, clearing
    it, once its last step has returned: the seed, or ``populate`` and
    ``add_plugin_rows`` when they are given. A creation that fails, is cancelled or dies
    before then leaves it set, and :class:`StartServer` refuses the row, since its
    working set is only what was written, or holds jars that no plugin row describes.

    The server's **lifecycle lock** is held from before the row commits until the last
    create-time write. Each seed write publishes on its own, so a start admitted in
    between would hydrate the seed as far as it had got, and the rest would land under a
    running server. The lock is taken before the row is visible, so nothing else can
    hold it; a start racing the creation waits for it and then hydrates the whole seed,
    or is refused ``server_busy`` once its acquire budget runs out. ``populate`` writes
    more of the working set inside the same hold after the seed: import and modpack
    creation publish theirs there. ``add_plugin_rows`` then gives the jars among
    it their rows, inside the same hold. The held
    lock is confirmed before the row's commit and before each seed write. A loss before
    the commit raises :class:`LifecycleLockLostError` with no row created; a loss before
    a seed write is the seed failure above, as the row already stands.

    A delete can take a lost lock and remove the row before the creation ends. So a seed
    failure re-reads the row, and one that finds it gone says so (``server_deleted``),
    as there is no server left to open or delete. A re-read that fails leaves the error
    as it was.

    With ``new_server_defaults``, ``server.properties`` also gets
    ``sync-chunk-writes=false``, a default that the user's own value replaces. Import
    passes false, so an imported server keeps the settings its archive carries.

    Import passes its archive's config and ``backup_retention`` too, the latter in the
    shape ``RetentionPolicy.to_json`` gives, and ``drop_refused_config``: a config value
    this deployment refuses is then dropped rather than refused, as the archive may come
    from a deployment that takes it. It passes its archive's ``schedules`` as well, each
    already held to a schedule create's rules: they are added in the transaction that
    adds the row, so a failure leaves neither.

    The RCON password comes from ``token_generator``, injectable so tests are
    deterministic. It is written only to ``server.properties``, never to the DB.
    """

    uow: UnitOfWork
    clock: Clock
    version_validator: VersionValidator
    file_store: FileStore
    port_range: PortRange
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # Operator-configurable memory-limit knobs. ``None``: no default, and the built-in
    # 1 TiB ceiling.
    default_memory_limit_mb: int | None = None
    max_memory_limit_mb: int | None = None
    # The floor a snapshot-interval override on config is validated against, as on
    # update (CONFIGURATION.md Section 5.4).
    min_interval_seconds: int = 0
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The wait between attempts to end the creation, injectable so tests do not really
    # sleep.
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
        add_plugin_rows: Callable[[Server, HeldLifecycleLock], Awaitable[Server]]
        | None = None,
    ) -> Server:
        # The name is refused before any other check, as an update refuses it first.
        server_name = ServerName(name)
        if mc_edition != _SUPPORTED_EDITION:
            raise UnsupportedEditionError(mc_edition)
        parsed_type = _parse_server_type(server_type)
        _strip_system_jar_keys(config)
        if drop_refused_config:
            self._drop_refused_config(config)
        # The default goes into the config, so it persists on the row and is visible in
        # responses.
        if (
            self.default_memory_limit_mb is not None
            and MEMORY_LIMIT_CONFIG_KEY not in config
        ):
            config[MEMORY_LIMIT_CONFIG_KEY] = self.default_memory_limit_mb
        # The size bound is measured again once the default, and the alias the edge
        # merged, are in: the edge counts the memory limit at 7 digits, and a wider one
        # may pass that.
        check_config_size(config)
        self._check_config(config)
        await self.version_validator.validate(
            server_type=server_type, version=mc_version
        )
        now = self.clock.now()
        # Before the row is visible, and held until the last create-time write (class
        # docstring). Nothing else knows the id yet, so the lock is free.
        server_id = ServerId.new()
        async with self.lifecycle_lock.hold(server_id) as lock:
            # Two creates that both chose no port can read the same lowest free port,
            # and the second commit then loses it to UNIQUE(game_port). That request
            # chose no port, so it picks again from a fresh read, once. A second loss is
            # the 409 an explicit port gets.
            for attempt in (1, 2):
                try:
                    async with self.uow:
                        # The taken sets are read in the transaction that adds the row;
                        # the UNIQUE constraints catch a concurrent racer on commit.
                        taken = await self.uow.servers.list_game_ports()
                        if game_port is None:
                            assigned_port = pick_lowest_free_port(
                                self.port_range, taken=taken
                            )
                        else:
                            assigned_port = validate_explicit_port(
                                game_port, self.port_range, taken=taken
                            )
                        # An explicit slug is validated (422 invalid, 409 taken); a
                        # blank or absent one is generated.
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
                            # At rest: the operator has not asked it to run, and no
                            # Worker has reported on it.
                            desired_state=DesiredState.STOPPED,
                            observed_state=ObservedState.STOPPED,
                            observed_at=None,
                            assigned_worker_id=None,
                            created_at=now,
                            updated_at=now,
                            # Unstartable until its working set is whole.
                            creation_incomplete=True,
                        )
                        await self.uow.servers.add(server)
                        # In the row's transaction: a failure leaves neither the row
                        # nor its schedules.
                        for schedule in schedules:
                            await self.uow.schedules.add(
                                replace(schedule, server_id=server_id)
                            )
                        # A start may take the lock once it is lost, so the row is not
                        # made visible without it: a loss here refuses with no row.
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
                if add_plugin_rows is not None:
                    server = await add_plugin_rows(server, lock)
                await self._end_creation(server)
            except WorkingSetSeedFailedError as exc:
                if await self._row_gone(server.id):
                    raise WorkingSetSeedFailedError(
                        exc.server_id, server_deleted=True
                    ) from exc
                raise
        return server

    def _check_config(self, config: dict[str, Any]) -> None:
        """Refuse a ``config`` value this deployment does not take, before the row.

        Each check raises one of :data:`_CONFIG_REFUSALS`, which create answers with
        422, and reads one key alone: a retired platform key; a key the platform
        manages; a snapshot-interval override of a bad shape, or under the floor or over
        the maximum; a memory limit and a CPU allocation of a bad shape or out of range,
        the memory ceiling the operator-configurable max. Host capacity is not checked
        here.
        """

        _reject_unsettable_config_keys(config)
        override_from_config(config, floor=self.min_interval_seconds)
        memory_limit_from_config(config, ceiling_mb=self.max_memory_limit_mb)
        cpu_allocation_from_config(config)

    def _drop_refused_config(self, config: dict[str, Any]) -> None:
        """Drop each key of ``config`` :meth:`_check_config` refuses.

        An import's config is a server's of another deployment, which may take values
        this one refuses, such as a memory limit over its max. Each key is checked
        alone, and this deployment's default applies to a dropped one as to a key never
        given. The ``WARNING`` names the key but not its value, which is the archive's.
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
        """Whether the row a failed creation committed is gone.

        A failed read answers ``False``, so the seed failure answers as it is rather
        than as this read's error.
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
        """Clear the row's ``creation_incomplete``: its working set is whole.

        Runs once the last write of the working set, and the plugin rows of an import or
        a modpack, are done. There is no
        ``ensure_held()`` before it, or between its attempts: it writes nothing a start
        hydrates, and every write it vouches for is done. Were the lock lost by now, a
        start taking it would read the flag still set and be refused, which loses
        nothing, while refusing the clear would leave a whole working set unstartable.
        Another operation taking a lost lock, such as a files write, could land during
        the last write: the window between a check and the writes it guards that
        ``adapters/lifecycle_lock.py`` leaves open. Both stores take their per-server
        lock in ``write_file``, so within one process such a write composes with the
        last write instead of replacing it.

        A failure the unit of work calls transient, such as a pool wait running out, is
        retried in a new unit of work, still inside the hold, up to three attempts in
        all. Each attempt is bounded only by the database bounds, so with the defaults
        the clear holds the lifecycle lock, and the request stays open, for about 30 s
        on a pool that stays exhausted, about 3 min on statement timeouts, and up to
        about 6 min on a connection gone silent, where a statement fails at twice its
        bound. Any other failure of the write or its commit, or the last attempt's, is
        :class:`WorkingSetSeedFailedError`, the row still unstartable.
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

        ``server.properties`` always: the assigned game port and the RCON keys
        (``enable-rcon=true``, ``rcon.port``, and a fresh random ``rcon.password``),
        plus, with ``new_server_defaults``, ``sync-chunk-writes=false``, with the
        server.properties overrides from ``config`` merged on top. ``eula.txt`` only
        when the operator accepted at create. :meth:`FileStore.write_file` initializes
        the first published version, and sequential writes compose.

        A storage failure, or a lifecycle lock ``lock`` lost before the writes, is
        :class:`WorkingSetSeedFailedError` (503): the row is already committed and is
        not rolled back, so this only signals that the creation did not finish.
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
                # Each seed write relies on the lifecycle lock; a loss stops the rest.
                await lock.ensure_held()
                # Fixed root names the member-name rule admits, so these writes do not
                # ask it.
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    content=content,
                )
        except Exception as exc:
            # The committed row stays, unstartable.
            _logger.warning(
                "initial working-set seeding failed (%s); server row committed "
                "but working set is unseeded (delete it and create or import it "
                "again)",
                log_cause(exc),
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
            return await load_server(self.uow, community_id, server_id)


@dataclass(frozen=True)
class LookupServerCommunity:
    """Return the community a server belongs to, or ``None`` if it is unknown.

    The community-scoped events stream reads every server's status events and decides,
    per event, whether the server is in the stream's community. The caller compares the
    returned id to the path community before it forwards anything, so an id of another
    community is not hidden here.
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
    """Count the servers observed ``running``, in every community.

    The admin Overview's figure. A server in any other observed state does not count,
    whatever its desired state. Gated by the platform-admin axis at the edge, so no
    community scope applies.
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
    """Whether a server's Bedrock response fields may be surfaced.

    ``ServerResponse.bedrock_address`` / ``bedrock_port`` need, besides a port and the
    deployment's Bedrock gate, a Geyser copy the server loads: any other does not listen
    on its RakNet port, so the address would be a join target nothing answers. The
    ``has_enabled_geyser`` predicate is the one the Bedrock tunnel dispatch asks
    (``BedrockTunnelSyncer``), so the two do not drift.

    :meth:`for_servers` is the batched form for the servers list endpoint, so listing
    does not add one plugin query per server.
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
    """Whether a server has an enabled ``backup`` schedule.

    The server read's ``has_enabled_backup_schedule`` and the status snapshot's: with no
    retention policy, such a server keeps every scheduled backup, so the WebUI warns any
    ``backup:read`` holder from it without reading the schedules, which need
    ``schedule:read``. Derived from the schedule rows at read time. :meth:`for_servers`
    is the batched form for the servers list and the community snapshot.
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
    """Edit a server's name, slug, config and game port (server:update).

    A config update that touches **only** the keys of ``_SAFE_CONFIG_KEYS``, and a slug
    change, are allowed in any state. Any other config change, a name change and a game
    port change need the server at rest and released by its Worker.

    The values of ``config`` are validated as on create, **before** the state gate, so a
    below-floor snapshot-interval override (CONFIGURATION.md Section 5.4) on a running
    server is a 422, not a 409.

    A **game port** change is validated like create: in the configured range (422), free
    deployment-wide and not reserved (409), with ``UNIQUE(game_port)`` the ultimate
    guard. The range check runs before the state gate too. The edit rewrites
    ``server-port=<port>`` in the at-rest ``server.properties``, so the DB ``game_port``
    and the real bind port stay in sync; a server with no properties file is refused
    rather than handed a file holding only the port line. The rewrite happens after the
    DB commit, so a commit failure, such as a unique-violation race, does not leave the
    file and row out of step.

    ``expected_config`` is the config the caller's ``config`` started from. When the row
    holds another one by now, and not the one asked for either, the edit is refused
    (:class:`ServerConfigChangedError`) rather than undo the edit that made it so. The
    system-written JAR keys are left out of the comparison. ``None``: the config is
    replaced whatever it holds.

    The file is read before the commit too, and an edit whose rewrite would leave it
    past 4 MiB, as written or once the next start has written its seed over it, is
    :class:`FileTooLargeError`, with nothing committed (:meth:`_check_properties`).

    The inverse divergence, a committed row and a failed file write, is repaired by a
    retry, with the two exceptions below. An edit that finds the server quiescent brings
    the file to what the row says for what the edit carries, whether or not it changed
    the row: the retry finds the row already as it asks, so only the file can say what
    is still owed. A ``game_port`` or a ``config`` brings the tracked port. A ``config``
    brings the overrides when it changes them or is the config the row already holds, as
    a retry's is; one that changes only other keys, such as the memory limit, leaves the
    file's overrides alone, so a value the console wrote there (``/whitelist`` writes
    ``white-list``) is not taken back. Hence the first exception: once such an edit has
    come after the failed one, the retry's ``config`` is no longer the row's and writes
    no overrides; sending the row's own does. An override the failed edit removed is the
    other exception: the row no longer names it, so its line stays in the file until it
    is removed there, which the files API allows for a key the platform does not manage.
    An edit allowed on a server that is not quiescent leaves the file to a later one.

    An edit that writes overrides first finishes the steps an interrupted restore or
    plugin change left (``finish``): a restored file whose values the row does not hold
    yet would lose them to the row's. The overrides then follow that file, so an
    ``expected_config`` from before the restore is refused as above. A step that fails
    is refused with nothing changed (:func:`~.unfinished.finish_owed_steps`). Any other
    edit, such as one of the memory limit, leaves the file's overrides alone, and the
    steps to a later operation.

    A **config-overrides** edit on a server whose ``server.properties`` is absent seeds
    the whole platform half before applying the overrides, as a restore does, so the
    published file is never overrides-only. That also heals the file the port rewrite
    above refuses to write over.
    """

    uow: UnitOfWork
    clock: Clock
    file_store: FileStore
    port_range: PortRange
    min_interval_seconds: int = 0
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # Operator-configurable ceiling for memory-limit validation. ``None``: the built-in
    # 1 TiB ceiling.
    max_memory_limit_mb: int | None = None
    # The deployment's public base URL, which the ``resource-pack`` line of a
    # seeded platform half points at (the same value :class:`RestoreBackup` and
    # :class:`AssignResourcePack` write).
    public_base_url: str = ""
    # Fills in ``rcon.password`` when the platform half is seeded from scratch, injected
    # so tests are deterministic.
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # Runs the steps an interrupted restore or plugin change left
    # (``RestoreBackup.finish``). ``None`` only at the call sites (unit tests) with no
    # restore.
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        expected_config: dict[str, Any] | None = None,
        game_port: int | None = None,
        slug: str | None = None,
        authorize: Callable[[str], Awaitable[bool]],
    ) -> Server:
        # Before any DB work, so a bad slug is a 422 rather than a 409.
        if slug is not None:
            validate_slug(slug)
        new_name = None if name is None else ServerName(name)
        if config is not None:
            # The row's own values are restored once the server is read, before the
            # config diff.
            _strip_system_jar_keys(config)
            # The size bound is measured again with the alias the edge merged, whose
            # memory limit may be wider than the 7 digits the edge counts, and without
            # the JAR keys, which only a start writes and an export leaves out, so a
            # config create takes is one this takes too. It comes first, as on create.
            check_config_size(config)
            _reject_unsettable_config_keys(config)
            # Each raises on a bad value, before any write. Range only: host capacity is
            # not checked here.
            override_from_config(config, floor=self.min_interval_seconds)
            memory_limit_from_config(config, ceiling_mb=self.max_memory_limit_mb)
            cpu_allocation_from_config(config)
        if game_port is not None and game_port not in self.port_range:
            # Before the state gate, so an out-of-range port on a running server is a
            # 422.
            raise PortOutOfRangeError(str(game_port))
        # Another community's server is not found before the lock.
        async with self.uow:
            found = await load_server(self.uow, community_id, server_id)
        # Every edit, a no-op PATCH included, requires ``server:update``, so a PATCH
        # cannot leak server detail or act as a state oracle. Checked after existence (a
        # missing server is 404) and before the lock, so a held lock is no 409 to a
        # caller without it.
        if not await authorize(_SERVER_UPDATE_PERMISSION):
            raise PermissionDeniedError(_SERVER_UPDATE_PERMISSION)
        if config is not None and _overrides_to_write(found.config, config) is not None:
            await finish_first(
                self.uow, self.finish, community_id=community_id, server_id=server_id
            )
        # Held from the at-rest check to the server.properties rewrite, so a start
        # cannot flip desired=running in between.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                # Restore the system-written JAR keys before the diff, so they do not
                # appear as "changed". The write leaves them as the row holds them then,
                # so a start that records its delivered JAR after this read keeps it.
                if config is not None:
                    for jar_key in SYSTEM_JAR_CONFIG_FIELDS:
                        if jar_key in server.config:
                            config[jar_key] = server.config[jar_key]
                changed_keys = (
                    set()
                    if config is None
                    else _changed_config_keys(server.config, config)
                )
                if expected_config is not None and changed_keys:
                    held, read = dict(server.config), dict(expected_config)
                    _strip_system_jar_keys(held)
                    _strip_system_jar_keys(read)
                    if held != read:
                        raise ServerConfigChangedError(str(server_id.value))
                # A slug rename is safe while running: routing is consulted only at join
                # time (RELAY.md Section 4).
                safe_only = (
                    new_name is None
                    and game_port is None
                    and (config is None or changed_keys <= _SAFE_CONFIG_KEYS)
                )
                # The gated edits rewrite server.properties, which a final snapshot
                # still in flight would publish over.
                if not safe_only and not server.is_quiescent():
                    raise server.not_quiescent_error(ServerNotStoppedError)
                overrides = (
                    None
                    if config is None
                    else _overrides_to_write(server.config, config)
                )
                if overrides is not None:
                    await refuse_owed_steps(self.uow, server)
                if new_name is not None and new_name != server.name:
                    clash = await self.uow.servers.get_by_community_and_name(
                        community_id, new_name
                    )
                    if clash is not None and clash.id != server_id:
                        raise ServerNameAlreadyExistsError(new_name.value)
                    server.name = new_name
                removed_overrides: AbstractSet[str] = frozenset()
                if config is not None:
                    old_overrides = properties_overrides(server.config)
                    new_overrides = properties_overrides(config)
                    # Overrides this edit drops leave the file too. The row keeps no
                    # trace of them, so only this request can say their lines go.
                    removed_overrides = old_overrides.keys() - new_overrides.keys()
                    server.config = config
                port_changed = False
                if game_port is not None and game_port != server.game_port:
                    # Excluding the server's own current port. A reserved port (the
                    # relay binds and the RCON port) is refused like a taken one, as
                    # create refuses it.
                    taken = await self.uow.servers.list_game_ports()
                    if server.game_port is not None:
                        taken.discard(server.game_port)
                    if game_port in taken or game_port in self.port_range.reserved:
                        raise PortAlreadyTakenError(str(game_port))
                    port_changed = True
                    server.game_port = game_port
                # Only a quiescent server has its file brought in line: a final snapshot
                # still in flight would publish over it. A safe-keys-only edit passes
                # the gate above in any state, so it is asked here.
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
                    # Excluding the server's own current slug: a rename to it is a
                    # no-op, not a conflict. UNIQUE(slug) catches a concurrent racer.
                    clash = await self.uow.servers.get_by_slug(slug)
                    if clash is not None and clash.id != server_id:
                        raise SlugAlreadyTakenError(slug)
                    server.slug = slug
                server.updated_at = self.clock.now()
                # The row is written as gated above only while the lock still holds.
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

        A port change needs the file: treating an absent one as empty would publish only
        the keys being written, without ``rcon.password``, the credential the control
        plane quiesces, stops, queries and sends console commands with. That is
        :class:`ServerPropertiesMissingError`. No other edit is refused over an absent
        file: one with overrides to write or remove seeds it, and a config of at most 64
        KiB keeps the seed under the bound below.

        The rewrite of a file that exists must leave it at most 4 MiB, the most the
        Worker reads at start, as written and once the next start has written its seed
        over it, before and after the file's other lines with a 43-character password
        (:func:`properties_fit`). It is measured with the row's port, the new one for a
        port change. A rewrite the server would read as the same file writes nothing, so
        it is not refused. Otherwise it is :class:`FileTooLargeError`. The measure
        parses the whole file, which takes seconds at 4 MiB of short lines, so it runs
        on a thread. A store failure reading the file propagates: nothing has committed.

        Nor may the rewrite leave a file in which a Java the server may run on reads the
        ``server-port`` it writes otherwise than written, or another platform-managed
        key otherwise than before. Java 7 and 8 read some crafted lines otherwise than
        later Javas do, so rewriting or removing an override's line can change which
        line they read as a key. The file is read as the files guard reads a write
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
        # A settings edit changes no assignment.
        pack = await read_assigned_resource_pack(
            self.uow, server_id=server.id, public_base_url=self.public_base_url
        )
        await refuse_platform_key_change(
            current,
            updated,
            at_rest=True,
            seeded=server.game_port is not None,
            current_pack=pack,
            incoming_pack=pack,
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

        The row's tracked port, ``server-port=<game_port>``, is applied to the current
        file, and so are *overrides*, the config's overrides when ``__call__`` found
        them owed; ``removed_overrides``, the overrides this edit dropped, are taken
        out. The file is written only when the server would read something else from the
        result (:func:`same_properties`, decoding the file as the server's
        ``mc_version`` does), as each write retains a version and advances the
        generation.

        The comparison is with the file, not with what the row held before this edit.
        The row commits first, so a write that fails leaves the row changed and the file
        not, and a retry finds the row already as it asks. The class docstring says what
        a retry repairs and the two cases it does not.

        With overrides to write or remove, an absent file is seeded with the platform
        half first, the values a restore re-applies: the tracked ``game_port`` (a legacy
        ``None`` row owns none, so no port line), a fresh RCON password and the
        assignment row's pack. Otherwise a port change raises
        :class:`ServerPropertiesMissingError`; ``__call__`` checks for the file before
        it commits, so reaching that raise means the file went away in between. Any
        other edit leaves an absent file alone.

        A storage failure of the read or the write, or a lifecycle lock found lost
        before the write, is :class:`WorkingSetSeedFailedError` (503): the row is
        committed by then, so the edit stands and only the file may be behind it.
        """

        community_id, server_id = server.community_id, server.id
        try:
            current = await read_properties(
                self.file_store, community_id=community_id, server_id=server_id
            )
        except Exception as exc:
            _logger.warning(
                "reading server.properties for a server update failed (%s); "
                "the update is committed and the file may be behind it",
                log_cause(exc),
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
        # The row is committed by now, so a lost lock is the post-commit failure a
        # failed write is: 503 seed_failed, audited as the change that stands, not
        # lifecycle_lock_lost.
        try:
            await lock.ensure_held()
        except LifecycleLockLostError as exc:
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
        try:
            # A fixed root name the member-name rule admits, so this write does not ask
            # it.
            await self.file_store.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=_PROPERTIES_REL_PATH,
                content=updated,
            )
        except Exception as exc:
            _logger.warning(
                "rewriting server.properties for a server update failed (%s); "
                "the update is committed and the file may not carry it",
                log_cause(exc),
                extra={"server_id": str(server_id.value)},
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc


@dataclass(frozen=True)
class DeleteServer:
    """Delete a stopped server, but keep its last state in Storage (server:delete).

    The rows cascade with the server's. Two recovery artifacts stay in Storage, neither
    with a DB row (STORAGE.md Section 2.1):

    1. **The latest backup archive, if any**: the newest backup by ``created_at`` whose
       archive the store lists, whatever its ``health``. A newer row whose archive is
       gone (a dangling row) is passed over. Every other archive is deleted.
    2. **The current working set, packed as a final tar.gz**: mandatory and fail-closed.
       The pack runs before anything is removed, so a pack failure aborts the whole
       delete. A server with no published snapshot has nothing to pack.

    Once the other archives are deleted, and before the row is, it records at the server
    root which archive it kept, or that it kept none. An archive that lands under the
    server after the delete is then told apart from the kept one, and the row-less
    archive reclaim deletes it past its grace.

    A store that is not this database's holds no world and no archive of the server,
    as for a server that never published, and neither does one that goes away, as an
    fs root whose mount drops or a bucket that is gone. So once the server is found at
    rest, and before the prune, the delete asks ``ownership`` whether the store is this
    database's (STORAGE.md Section 4.3). A refusal raises
    :class:`BackupStorageUnavailableError`, with nothing changed.

    The Storage work happens before the row delete, so a failure or crash in between
    leaves the row with its Storage pruned, and the delete is retried. For that, once
    the pack is durable and before the prune removes anything, the row is marked
    ``deletion_incomplete`` in a transaction of its own. A row that survives a failed
    delete then refuses every write to its working set and every start, so the retry
    finds no new working set to pack over the ``final.tar.gz`` the first attempt kept.

    The at-rest check and the row delete are separate transactions with a potentially
    minutes-long pack between them, so the whole sequence runs under the per-server
    lifecycle lock. ``StartServer`` takes the same lock for its desired-state flip, so a
    start waits until this delete releases it, or gives up as ``server_busy``. The final
    transaction checks the server again, in case the lock is a no-op or was lost.

    The backups list is read in that final transaction, after the pack.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    ownership: StoreOwnership
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # Forgets the server's in-memory Bedrock tunnel credential on delete: a stale entry
    # would keep validating for a server that is gone. A no-op by default, so non-relay
    # construction sites need not wire it.
    bedrock_tunnel: BedrockTunnelCredentials = NullBedrockTunnelCredentials()
    # Reports the committed delete to the connected Workers, so one that stays connected
    # reclaims the server's leftover container and scratch instead of keeping them until
    # it next registers. A no-op by default, so construction sites without a control
    # plane need not wire it.
    deleted_server_reclaim: DeletedServerReclaim = NullDeletedServerReclaim()

    async def __call__(self, *, community_id: CommunityId, server_id: ServerId) -> None:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Held across the at-rest check, the pack and the row-delete commit (class
        # docstring).
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                if not server.is_at_rest():
                    raise ServerNotStoppedError(str(server_id.value))
                if server.assigned_worker_id is not None:
                    raise ServerAssignedError(str(server_id.value))
            # A store that is not this database's has nothing to pack either, so the
            # delete asks before the prune. Not in the fence: the fs prune holds a
            # worker thread while it awaits it, and the fs marker read needs another.
            refusal = await self.ownership.refusal()
            if refusal is not None:
                _logger.warning(
                    "deleting the server refused, with nothing changed, since %s",
                    refusal,
                    extra={"server_id": str(server_id.value)},
                )
                raise BackupStorageUnavailableError(str(server_id.value))
            # What this delete has changed in Storage, for a failure before its row
            # delete commits. The audit row has no column for it, so the steps are
            # logged.
            done: list[str] = []

            async def fence() -> None:
                await lock.ensure_held()
                # The store calls this after the pack and before it removes anything, so
                # a row that survives a later failure is marked. Its own transaction:
                # the row delete's may fail.
                async with self.uow:
                    await self.uow.servers.mark_deletion_incomplete(server_id)
                    await self.uow.commit()
                done.append("working-set prune started")

            try:
                # If the pack raises, nothing is removed and the whole delete fails. The
                # prune advances the store generation, never lowers it, so a row that
                # survives a failed commit below still publishes above any scratch a
                # Worker holds.
                #
                # The store confirms the lock through ``fence``, after the pack and
                # under its own per-server lock: a check here would leave the whole pack
                # unguarded.
                await self.backup_store.prune_to_final_snapshot(
                    community_id=community_id,
                    server_id=server_id,
                    fence=fence,
                )
                done.append("working-set prune finished")
                async with self.uow:
                    # The lifecycle lock blocks a start for the whole delete; checked
                    # again so that a running server is not deleted if the lock is a
                    # no-op or was lost.
                    server = await load_server(self.uow, community_id, server_id)
                    if not server.is_at_rest():
                        raise ServerNotStoppedError(str(server_id.value))
                    if server.assigned_worker_id is not None:
                        raise ServerAssignedError(str(server_id.value))
                    # List every archive that exists on storage, whether or not a row
                    # tracks it, so orphans (written before their row committed, or
                    # whose row commit failed) go too. The newest row whose archive is
                    # listed is the retained head.
                    backups = await self.uow.backups.list_for_server(server_id)
                    all_refs = await self.backup_store.list_archive_refs(
                        community_id=community_id, server_id=server_id
                    )
                    head_ref = next(
                        (b.storage_ref for b in backups if b.storage_ref in all_refs),
                        None,
                    )
                    # Each archive delete, and the record and the row delete below, rely
                    # on the lock.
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
                    # Before the row goes: once the rows cascade nothing else names the
                    # kept archive, and the row-less archive reclaim deletes every other
                    # one. Written on every attempt, so a retry whose head changed
                    # records its own.
                    await self.backup_store.record_kept_archive(
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=head_ref,
                    )
                    done.append("kept-archive record written")
                    # The server's resource grants cascade from the row.
                    await self.uow.servers.delete(server_id)
                    await self.uow.commit()
            except Exception as exc:
                if not done:
                    # Nothing was removed: the error goes out as it is.
                    raise
                # The prune got past its lock check, so Storage may have changed while
                # the row stays: the edge audits the attempt.
                _logger.warning(
                    "deleting the server failed before its row delete, after: %s; "
                    "the row stays",
                    ", ".join(done),
                    extra={"server_id": str(server_id.value)},
                )
                raise ServerDeleteIncompleteError(
                    str(server_id.value), cause=exc
                ) from exc
        # After the commit: evicting before a commit that then failed would drop a
        # still-live server's credential. Idempotent when none is held.
        self.bedrock_tunnel.close(server_id)
        # Only after the commit too: a Worker's scratch may be the latest copy of a
        # server whose delete did not commit. Server ids are never reused, so the report
        # cannot reach a later server.
        await self.deleted_server_reclaim.reclaim(server_id)
