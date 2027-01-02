"""Domain for player groups (OP / whitelist) attached to servers.

A :class:`PlayerGroup` is a community-scoped, reusable list of players of one
:class:`GroupKind` (``op`` or ``whitelist``). A group is attached to many servers
and a server may carry many groups; attaching a group makes its players part of
the authoritative ``ops.json`` (kind ``op``) or ``whitelist.json`` (kind
``whitelist``) the next time that server's files are regenerated.

Pure data + the file-rendering rules (the servers domain imports no framework,
ARCHITECTURE.md Section 2.1, and no other context, DEVELOPMENT.md Section 5). The ids
mirror DATABASE.md's uuid PKs; ``CommunityId`` is the existing by-id-value foreign
reference from :mod:`~mc_server_dashboard_api.servers.domain.value_objects`.

The rendered JSON schemas are exactly Minecraft's:

- ``ops.json``: a list of ``{"uuid", "name", "level", "bypassesPlayerLimit"}``
  objects (operator level defaults to :data:`DEFAULT_OP_LEVEL` = 4).
- ``whitelist.json``: a list of ``{"uuid", "name"}`` objects.

Across several groups attached to one server, the player sets are **union-merged**
and rendered in a deterministic order (sorted by uuid) so the generated file is
stable diff-to-diff regardless of attach order or group iteration order.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from uuid import UUID

from mc_server_dashboard_api.name_characters import (
    MAX_NAME_LENGTH,
    has_visible_character,
    is_refused_name_character,
)
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidGroupNameError,
    InvalidPlayerError,
)
from mc_server_dashboard_api.servers.domain.store_generation import StoreStamp
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, WorkerId

# Minecraft's default operator level for a newly opped player. Written in every ops.json
# entry; there is no per-player level.
DEFAULT_OP_LEVEL = 4

# The authoritative working-set file each group kind regenerates.
OPS_FILE = "ops.json"
WHITELIST_FILE = "whitelist.json"


class GroupKind(enum.Enum):
    """Whether a group feeds ops.json or whitelist.json (DATABASE.md CHECK enum)."""

    OP = "op"
    WHITELIST = "whitelist"

    @property
    def target_file(self) -> str:
        """The working-set file this kind regenerates."""

        return OPS_FILE if self is GroupKind.OP else WHITELIST_FILE


@dataclass(frozen=True)
class GroupId:
    """The identity of a :class:`PlayerGroup` (a uuid primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> GroupId:
        """Generate a fresh, random group id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class GroupName:
    """A group's name, unique within its community + kind (DATABASE.md).

    It follows the server-name rule: surrounding whitespace is
    trimmed, and a name that is blank or shows as empty, that carries a control
    character, a line or paragraph separator or a lone surrogate, or that is
    longer than :data:`~mc_server_dashboard_api.name_characters.MAX_NAME_LENGTH`
    characters, is rejected (:class:`~.value_objects.ServerName`).
    Uniqueness is enforced by the schema's ``UNIQUE(community_id, kind, name)``.

    A name read back from a row is built with :meth:`stored` instead, which
    checks nothing, so a row stored before the rule keeps its name.
    """

    value: str

    def __init__(self, value: str) -> None:
        trimmed = value.strip()
        if not has_visible_character(trimmed):
            raise InvalidGroupNameError("group name must not be blank")
        if len(trimmed) > MAX_NAME_LENGTH:
            raise InvalidGroupNameError(
                f"group name must be at most {MAX_NAME_LENGTH} characters"
            )
        if any(is_refused_name_character(c) for c in trimmed):
            raise InvalidGroupNameError(
                "group name must carry no control character, line separator "
                "or lone surrogate"
            )
        object.__setattr__(self, "value", trimmed)

    @classmethod
    def stored(cls, value: str) -> GroupName:
        """The name a group row holds, exactly as it holds it."""

        name = object.__new__(cls)
        object.__setattr__(name, "value", value)
        return name


@dataclass(frozen=True)
class Player:
    """One player in a group: a Minecraft uuid + username.

    The ``uuid`` is the player's account uuid (the stable key Minecraft's
    ops.json / whitelist.json record); ``username`` is the display name. A blank
    username is rejected. Membership is keyed by ``uuid`` (the upsert key), so two
    players with the same uuid are the same player regardless of username.
    """

    uuid: UUID
    username: str

    def __init__(self, player_uuid: UUID, username: str) -> None:
        trimmed = username.strip()
        if not trimmed:
            raise InvalidPlayerError("player username must not be blank")
        object.__setattr__(self, "uuid", player_uuid)
        object.__setattr__(self, "username", trimmed)


def _listing_order(player: Player) -> tuple[str, str]:
    """A group's player order: by username, case-insensitively, then by uuid."""

    return (player.username.casefold(), str(player.uuid))


@dataclass
class PlayerGroup:
    """A reusable, community-scoped player list of one kind.

    ``players`` is keyed by uuid: :meth:`upsert_player` adds a new player or
    updates an existing one's username, and :meth:`remove_player` deletes by uuid.
    The kind is immutable for the group's lifetime (it determines which file the
    group feeds); name and players are mutable.

    ``players`` is kept in :func:`_listing_order`, so an edit moves no other
    player and a group reads back in the order its last edit answered with.
    """

    id: GroupId
    community_id: CommunityId
    name: GroupName
    kind: GroupKind
    players: list[Player]

    def __post_init__(self) -> None:
        self.players = sorted(self.players, key=_listing_order)

    def upsert_player(self, player: Player) -> None:
        """Add ``player`` or replace the username of an existing same-uuid entry."""

        for index, existing in enumerate(self.players):
            if existing.uuid == player.uuid:
                self.players[index] = player
                break
        else:
            self.players.append(player)
        self.players.sort(key=_listing_order)

    def remove_player(self, player_uuid: uuid.UUID) -> bool:
        """Remove the player with ``player_uuid``; return whether one was removed."""

        for index, existing in enumerate(self.players):
            if existing.uuid == player_uuid:
                del self.players[index]
                return True
        return False


@dataclass(frozen=True)
class PendingGroupSync:
    """A server's ``kind`` file is owed a regeneration from its attached groups.

    Recorded in the transaction of every group change that affects the server's
    file and applied by the server's next start, because a change
    made while the server runs cannot be written to the authoritative copy: the
    Worker's live working set, and the final snapshot taken from it at stop,
    would overwrite it.

    ``token`` changes every time the mark is recorded again, so whoever applied
    the mark clears exactly the one it read: a change committed after that read
    keeps its own mark for the start after this one.
    """

    kind: GroupKind
    token: uuid.UUID


@dataclass(frozen=True)
class UnpublishedGroupFile:
    """A launch wrote the server's ``kind`` file into a Worker's working set only.

    Recorded once the Worker answers that a launch carrying the file succeeded:
    a restart, or the reconciler's re-dispatch. The store gets the file only with
    a snapshot of that working set, so until one publishes, a launch carries the
    file again over any working set that may not hold it.

    ``worker_id`` names the Worker whose working set holds the file as the last
    launch there wrote or kept it, or is ``None`` when no Worker's set is known to:
    a hydrate replaces a set with the store's, which hold the older copy. A launch
    names its Worker once it is answered, or, when it hydrated and its answer never
    came, once that Worker reports the server running. Only a snapshot of that
    Worker's set publishes the file, so only its snapshot clears the record.

    ``generation`` is the store's generation read once the launch that named
    ``worker_id`` succeeded, or ``None`` with no holder, when the store could not
    be read, when an upload of the server from ``worker_id`` was still in flight
    then, or when a ``running`` report named ``worker_id``. A publish from
    ``worker_id`` above it took a set packed after that launch, which holds the
    file, so a start drops the record when the store's stamp shows one whose commit
    flipped the store to it, as after a snapshot whose answer was lost.

    ``token`` changes every time the record is made again, so a snapshot of a
    running server clears only the record it read before it was taken: a launch
    since may have written the file into a working set that snapshot did not
    capture.
    """

    kind: GroupKind
    token: uuid.UUID
    worker_id: WorkerId | None
    generation: int | None

    def published_in(self, store: StoreStamp) -> bool:
        """Whether ``store`` is a publish from the holder above ``generation``.

        Only one whose commit flipped the store to it: a commit whose flip failed
        stamps the holder over the working set from before.
        """

        return (
            self.worker_id is not None
            and self.generation is not None
            and store.flipped
            and store.publisher == str(self.worker_id.value)
            and store.generation > self.generation
        )


def merge_players(groups: list[PlayerGroup]) -> list[Player]:
    """Union-merge the players of ``groups``, deterministically ordered by uuid.

    Groups attached to one server are merged into a single player set: a player in
    two groups appears once. The order is by uuid string so the generated file is
    byte-stable regardless of attach/iteration order. On a uuid
    collision across groups the first occurrence (in the input order) wins — the
    username is a display detail and either is acceptable; first-wins keeps the
    merge total and deterministic given a deterministic group order.
    """

    by_uuid: dict[uuid.UUID, Player] = {}
    for group in groups:
        for player in group.players:
            by_uuid.setdefault(player.uuid, player)
    return sorted(by_uuid.values(), key=lambda p: str(p.uuid))


def render_ops_json(players: list[Player]) -> list[dict[str, object]]:
    """Render the ops.json entry list for ``players`` (exact MC schema)."""

    return [
        {
            "uuid": str(player.uuid),
            "name": player.username,
            "level": DEFAULT_OP_LEVEL,
            "bypassesPlayerLimit": False,
        }
        for player in players
    ]


def render_whitelist_json(players: list[Player]) -> list[dict[str, object]]:
    """Render the whitelist.json entry list for ``players`` (exact MC schema)."""

    return [{"uuid": str(player.uuid), "name": player.username} for player in players]
