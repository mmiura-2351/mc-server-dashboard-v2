"""Proto-mapping tests for the data-plane trigger commands (issue #106).

The fleet adapter must translate the domain :class:`HydrateCommand` /
:class:`SnapshotCommand` into the wire ``HydrateTrigger`` / ``SnapshotTrigger``
payloads carrying the transfer URL + token (CONTROL_PLANE.md Section 5).
"""

from __future__ import annotations

from mc_server_dashboard_api.fleet.adapters.control_plane import _to_api_command
from mc_server_dashboard_api.fleet.domain.control_plane import (
    EditFileCommand,
    HydrateCommand,
    RestartServerCommand,
    SnapshotCommand,
    StartServerCommand,
    StopServerCommand,
)
from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind


def test_hydrate_command_maps_to_hydrate_trigger() -> None:
    api = _to_api_command(
        "cmd-1",
        "server-1",
        HydrateCommand(transfer_url="https://api/x/working-set", transfer_token="t"),
    )
    assert api.WhichOneof("command") == "hydrate"
    assert api.hydrate.transfer_url == "https://api/x/working-set"
    assert api.hydrate.transfer_token == "t"


def test_snapshot_command_maps_to_snapshot_trigger() -> None:
    api = _to_api_command(
        "cmd-2",
        "server-2",
        SnapshotCommand(transfer_url="https://api/x/snapshot", transfer_token="t"),
    )
    assert api.WhichOneof("command") == "snapshot"
    assert api.snapshot.transfer_url == "https://api/x/snapshot"
    assert api.snapshot.transfer_token == "t"


def test_snapshot_command_carries_final_in_proto() -> None:
    # The flag must reach the wire SnapshotTrigger so the Worker ends a stopped
    # server's leftovers before the stop's final snapshot packs (issue #4053).
    api = _to_api_command(
        "cmd-5",
        "server-5",
        SnapshotCommand(transfer_url="u", transfer_token="t", final=True),
    )
    assert api.WhichOneof("command") == "snapshot"
    assert api.snapshot.final is True


def test_snapshot_command_defaults_final_false_in_proto() -> None:
    api = _to_api_command(
        "cmd-6", "server-6", SnapshotCommand(transfer_url="u", transfer_token="t")
    )
    assert api.WhichOneof("command") == "snapshot"
    assert api.snapshot.final is False


def test_stop_command_carries_force_in_proto() -> None:
    # The force flag must reach the wire StopServer message so the Worker takes
    # the immediate-kill path (issue #270).
    api = _to_api_command("cmd-3", "server-3", StopServerCommand(force=True))
    assert api.WhichOneof("command") == "stop"
    assert api.stop.force is True


def test_stop_command_defaults_force_false_in_proto() -> None:
    api = _to_api_command("cmd-4", "server-4", StopServerCommand())
    assert api.WhichOneof("command") == "stop"
    assert api.stop.force is False


def test_launch_commands_carry_their_edits_in_proto() -> None:
    # The player-group files a launch has the Worker write before it starts the
    # process must reach the wire StartServer and RestartServer (issue #3271).
    edits = (
        EditFileCommand(path="ops.json", content=b"[]"),
        EditFileCommand(path="whitelist.json", content=b"[{}]"),
    )
    start = _to_api_command(
        "cmd-7",
        "server-7",
        StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21",
            edits_before_launch=edits,
        ),
    )
    restart = _to_api_command(
        "cmd-8", "server-8", RestartServerCommand(edits_before_launch=edits[:1])
    )
    assert [(e.path, e.content) for e in start.start.edits_before_launch] == [
        ("ops.json", b"[]"),
        ("whitelist.json", b"[{}]"),
    ]
    assert [(e.path, e.content) for e in restart.restart.edits_before_launch] == [
        ("ops.json", b"[]")
    ]


def test_start_carries_its_server_properties_seed_in_proto() -> None:
    # The Worker writes the seed when the working set has no server.properties,
    # so it must reach the wire StartServer (issue #2826).
    api = _to_api_command(
        "cmd-9",
        "server-9",
        StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21",
            server_properties_seed=b"server-port=30001\n",
        ),
    )
    assert api.start.server_properties_seed == b"server-port=30001\n"


def test_restart_carries_its_server_properties_seed_in_proto() -> None:
    # The relaunch applies the restart's own seed, with a fresh RCON password
    # (issue #4769). The password stays out of the command's repr.
    command = RestartServerCommand(server_properties_seed=b"rcon.password=fresh\n")
    api = _to_api_command("cmd-10", "server-10", command)
    assert api.restart.server_properties_seed == b"rcon.password=fresh\n"
    assert "fresh" not in repr(command)
