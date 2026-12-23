"""Integrity-constraint -> domain-error translation for the servers adapters.

Unique and foreign-key violations from PostgreSQL are translated to the same
typed domain error the use-case pre-checks raise, so a concurrent racer that
slips past a pre-read gets the same HTTP mapping instead of a raw
``IntegrityError`` (500).

A *duplicate* racer conflicts (409); a *deleted* racer is gone, so an FK naming the
vanished parent row translates to that parent's not-found error (404) -- the very error
the use case's own pre-read would have raised had the delete landed a moment earlier.

``fk_player_group_community_id_community`` and ``fk_server_community_id_community`` are
that shape with the pre-read one layer up: neither the group nor the server create use
case reads the community, so the read a concurrent community delete invalidates is the
request's own authorization gate (Layer-1 membership,
``dependencies.authorize_two_layer``), which answers 404 with no existence signal.
:class:`CommunityNotFoundError` is the servers context's name for that vanished parent,
and the create routes map it to the identical 404.

``uq_group_player_group_uuid`` is left out: ``SqlAlchemyGroupRepository.save`` locks the
group row before its wholesale DELETE, so of two player edits on one group the second
waits for the first to commit, its DELETE sees those rows, and the violation cannot
form.

The map below is **deliberately partial**: a constraint's absence is not evidence that
violating it is unreachable.

*When* a violation surfaces depends on the statement shape, so there are three kinds of
call site. An INSERT staged via ``session.add`` (a server create, for one) flushes at
commit, so :class:`SqlAlchemyUnitOfWork` translates in ``commit``. An UPDATE executes --
and violates -- immediately inside the transaction, so the server, schedule and plugin
repositories translate at their ``update`` execute sites. The group write paths are a
special case: ``SqlAlchemyGroupRepository.add`` flushes explicitly (the parent row must
exist before child rows) and ``save`` flushes its replacement player rows rather than
leave them for whichever autoflush the caller happens to trigger next, so the violation
surfaces at those ``flush()`` calls, not at commit -- the repository wraps both with the
same try/translate. ``attach`` executes its INSERT for the same reason.

A DELETE is the third shape, and the one a map entry alone does not cover:
``fk_srv_rp_assignments_resource_pack_id_resource_packs`` is this context's only
non-``ON DELETE CASCADE`` FK whose parent it deletes, and is not ``DEFERRABLE``, so
PostgreSQL refuses ``SqlAlchemyResourcePackRepository.delete`` at *statement* end --
before the translating ``commit`` ever runs. Being in the map below is therefore not
evidence that a constraint is handled; the wrap has to sit on the statement that raises.

That one constraint also fires in the opposite direction, where it means the opposite
thing: the *assignment INSERT* is refused because the ``resource_packs`` row it names is
gone -- the not-found (404) every other missing-parent FK in the map translates to, not
"in use" (409). One name, two conditions, and only the statement site tells them apart,
so ``SqlAlchemyResourcePackRepository.add_assignment`` flushes its own staged row and
translates it through :func:`translate_assignment_insert_error`. The map entry below
therefore carries the DELETE direction's meaning, for ``delete``'s wrap to read.

That row's *other* parent needs none of this:
``fk_server_resource_pack_assignments_server_id_server`` is ``ON DELETE CASCADE``, so a
server delete sweeps the assignment instead of being refused and the constraint only
ever fires on the INSERT -- one name, one meaning, the server is gone (404). It is an
ordinary map entry, which the same ``add_assignment`` flush reaches through
:func:`translate_assignment_insert_error`'s fall-through.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

from mc_server_dashboard_api.servers.domain.errors import (
    CommunityNotFoundError,
    GroupNameAlreadyExistsError,
    GroupNotFoundError,
    PluginAlreadyExistsError,
    PortAlreadyTakenError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ScheduleNameAlreadyExistsError,
    ServerNameAlreadyExistsError,
    ServerNotFoundError,
    SlugAlreadyTakenError,
)

_SERVER_NAME_CONSTRAINTS = frozenset({"uq_server_community_name"})
_PORT_CONSTRAINTS = frozenset({"uq_server_game_port", "uq_server_bedrock_port"})
_SLUG_CONSTRAINTS = frozenset({"uq_server_slug"})
_SCHEDULE_NAME_CONSTRAINTS = frozenset({"uq_schedule_server_id_name"})
_GROUP_NAME_CONSTRAINTS = frozenset({"uq_player_group_community_kind_name"})
_GROUP_MISSING_CONSTRAINTS = frozenset(
    {
        "fk_group_player_group_id_player_group",
        "fk_server_group_group_id_player_group",
    }
)
_SERVER_MISSING_CONSTRAINTS = frozenset(
    {
        "fk_server_group_server_id_server",
        "fk_server_resource_pack_assignments_server_id_server",
        "fk_schedule_server_id_server",
    }
)
_COMMUNITY_MISSING_CONSTRAINTS = frozenset(
    {
        "fk_player_group_community_id_community",
        "fk_server_community_id_community",
    }
)
_PLUGIN_PATH_CONSTRAINTS = frozenset({"uq_server_plugin_server_rel"})
_RESOURCE_PACK_FK_CONSTRAINTS = frozenset(
    {"fk_srv_rp_assignments_resource_pack_id_resource_packs"}
)


def translate_integrity_error(exc: IntegrityError) -> None:
    """Raise the matching domain error for a known constraint violation, else return."""

    constraint = _constraint_name(exc)
    if constraint in _SERVER_NAME_CONSTRAINTS:
        raise ServerNameAlreadyExistsError(str(constraint)) from exc
    if constraint in _PORT_CONSTRAINTS:
        raise PortAlreadyTakenError(str(constraint)) from exc
    if constraint in _SLUG_CONSTRAINTS:
        raise SlugAlreadyTakenError(str(constraint)) from exc
    if constraint in _SCHEDULE_NAME_CONSTRAINTS:
        raise ScheduleNameAlreadyExistsError(str(constraint)) from exc
    if constraint in _GROUP_NAME_CONSTRAINTS:
        raise GroupNameAlreadyExistsError(str(constraint)) from exc
    if constraint in _GROUP_MISSING_CONSTRAINTS:
        raise GroupNotFoundError(str(constraint)) from exc
    if constraint in _SERVER_MISSING_CONSTRAINTS:
        raise ServerNotFoundError(str(constraint)) from exc
    if constraint in _COMMUNITY_MISSING_CONSTRAINTS:
        raise CommunityNotFoundError(str(constraint)) from exc
    if constraint in _PLUGIN_PATH_CONSTRAINTS:
        raise PluginAlreadyExistsError(str(constraint)) from exc
    if constraint in _RESOURCE_PACK_FK_CONSTRAINTS:
        raise ResourcePackInUseError(str(constraint)) from exc


def translate_assignment_insert_error(exc: IntegrityError) -> None:
    """Translate a violation raised by the resource-pack *assignment* INSERT.

    Same constraint as the map's, opposite direction: here the pack the row names is
    gone, so it is not-found (404) rather than in use (409). Anything else falls through
    to the shared translation.
    """

    constraint = _constraint_name(exc)
    if constraint in _RESOURCE_PACK_FK_CONSTRAINTS:
        raise ResourcePackNotFoundError(str(constraint)) from exc
    translate_integrity_error(exc)


def _constraint_name(exc: IntegrityError) -> str | None:
    """Extract the violated constraint name from the driver's error.

    SQLAlchemy documents the driver's error as ``driver_exception``. asyncpg's carries
    the name as ``constraint_name``, which asyncpg does not document.
    """

    name = getattr(exc.driver_exception, "constraint_name", None)
    if name:
        return str(name)
    return None
