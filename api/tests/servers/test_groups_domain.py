"""Unit tests for the player-group domain (issue #276).

Pins the pure rules: name/player validation, uuid-keyed upsert/remove, the
union-merge determinism across groups, and the exact ops.json / whitelist.json
render schemas.
"""

from __future__ import annotations

import uuid

import pytest

from mc_server_dashboard_api.servers.domain.errors import (
    InvalidGroupNameError,
    InvalidPlayerError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    DEFAULT_OP_LEVEL,
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
    merge_players,
    render_ops_json,
    render_whitelist_json,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId


def _group(kind: GroupKind, players: list[Player]) -> PlayerGroup:
    return PlayerGroup(
        id=GroupId.new(),
        community_id=CommunityId(uuid.uuid4()),
        name=GroupName("admins"),
        kind=kind,
        players=players,
    )


def test_group_name_trims_and_rejects_blank() -> None:
    assert GroupName("  ops  ").value == "ops"
    with pytest.raises(InvalidGroupNameError):
        GroupName("   ")


# A group's name is shown in lists and chips, as a server's is, so it follows the
# shared name rule (issue #4002): no control character, line or paragraph
# separator or lone surrogate (issue #3988), and at least one character outside
# the format characters (``Cf``) and the spaces and separators (``Zs``, ``Zl``,
# ``Zp``), so it does not render as empty.
@pytest.mark.parametrize(
    "name",
    [
        pytest.param("a\x00b", id="nul"),
        pytest.param("a\nb", id="lf"),
        pytest.param("a\x1b[2Jb", id="esc"),
        pytest.param("a\x85b", id="c1"),
        pytest.param("a\ud800b", id="lone-surrogate"),
        pytest.param("a\u2028b", id="u+2028"),
        pytest.param("a\u2029b", id="u+2029"),
        pytest.param("\u200b", id="u+200b"),
        pytest.param("\u2060\ufeff", id="cf-only"),
        pytest.param("\u200b\u3000\u200b", id="cf-and-zs"),
    ],
)
def test_group_name_refuses_what_the_name_rule_refuses(name: str) -> None:
    with pytest.raises(InvalidGroupNameError) as excinfo:
        GroupName(name)
    # The message names the rule, not the refused name.
    assert name not in str(excinfo.value)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("オペ\u3000二", id="japanese"),
        pytest.param("\U0001f468\u200d\U0001f469", id="zwj-emoji"),
        pytest.param("\u200bops", id="u+200b-and-a-letter"),
    ],
)
def test_group_name_accepts_any_other_character(name: str) -> None:
    assert GroupName(name).value == name


def test_a_stored_group_name_is_read_back_as_stored() -> None:
    # A row stored before the rule keeps its name.
    assert GroupName.stored("a\nb").value == "a\nb"
    assert GroupName.stored("a\nb") == GroupName.stored("a\nb")


def test_player_rejects_blank_username() -> None:
    with pytest.raises(InvalidPlayerError):
        Player(uuid.uuid4(), "  ")


def test_upsert_player_adds_then_updates_username_by_uuid() -> None:
    pid = uuid.uuid4()
    group = _group(GroupKind.OP, [])
    group.upsert_player(Player(pid, "alice"))
    assert [p.username for p in group.players] == ["alice"]
    # Same uuid, new username -> replace, not append.
    group.upsert_player(Player(pid, "alice2"))
    assert [p.username for p in group.players] == ["alice2"]


def test_remove_player_reports_whether_removed() -> None:
    pid = uuid.uuid4()
    group = _group(GroupKind.OP, [Player(pid, "alice")])
    assert group.remove_player(pid) is True
    assert group.remove_player(pid) is False


def test_kind_target_file() -> None:
    assert GroupKind.OP.target_file == "ops.json"
    assert GroupKind.WHITELIST.target_file == "whitelist.json"


def test_merge_players_unions_and_sorts_by_uuid() -> None:
    u1 = uuid.UUID("00000000-0000-0000-0000-000000000002")
    u2 = uuid.UUID("00000000-0000-0000-0000-000000000001")
    g_a = _group(GroupKind.OP, [Player(u1, "two"), Player(u2, "one")])
    g_b = _group(GroupKind.OP, [Player(u2, "one-dup")])
    merged = merge_players([g_a, g_b])
    # Deduplicated by uuid, first occurrence wins, sorted by uuid string.
    assert [(str(p.uuid), p.username) for p in merged] == [
        (str(u2), "one"),
        (str(u1), "two"),
    ]


def test_merge_players_is_attach_order_independent() -> None:
    u1 = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
    u2 = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
    g_a = _group(GroupKind.WHITELIST, [Player(u1, "a")])
    g_b = _group(GroupKind.WHITELIST, [Player(u2, "b")])
    assert merge_players([g_a, g_b]) == merge_players([g_b, g_a])


def test_render_ops_json_exact_schema() -> None:
    pid = uuid.uuid4()
    assert render_ops_json([Player(pid, "alice")]) == [
        {
            "uuid": str(pid),
            "name": "alice",
            "level": DEFAULT_OP_LEVEL,
            "bypassesPlayerLimit": False,
        }
    ]


def test_render_whitelist_json_exact_schema() -> None:
    pid = uuid.uuid4()
    assert render_whitelist_json([Player(pid, "bob")]) == [
        {"uuid": str(pid), "name": "bob"}
    ]
