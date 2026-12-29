"""Flags the bundled object store's ``weed server`` line must carry.

The store keeps 5% of its filesystem free. ``weed server`` marks every volume read-only
once free space on its filesystem drops below ``-volume.minFreeSpace``. Unset, SeaweedFS
falls back to 1%. On a single host the store shares that filesystem with PostgreSQL, the
Worker's scratch and Docker, so the store could take it down to the last 1% and
PostgreSQL would stop on a full disk. DEPLOYMENT.md Section 5 documents the headroom
this reserve is part of.

The store does not bind the Lance Namespace listener. Unset, ``-s3.port.lance``
defaults to 9101, and SeaweedFS serves it on the container's address to every peer on
the ``mcsd`` network. Nothing in this deployment uses it. SECURITY.md Section 6 lists it
as disabled by flag.

The store logs to stderr only, and runs as the image's ``seaweed`` user. The compose
entrypoint replaces the image's own, which passes ``-logtostderr=true`` and drops root
with ``su-exec seaweed``. Without the flag, weed's glog also writes its whole log as
files in the container's ``/tmp``, outside the json-file bound. Without the ``su-exec``,
weed runs as root. The ``chown`` before it re-owns a volume the root-run weed wrote, so
an existing deployment keeps working.

The store sets its own volume budget. Unset, ``-volume.max`` defaults to 10 (on
SeaweedFS 4.56), and the bucket's first 7 volumes and the metadata log's 2 leave one
slot. DEPLOYMENT.md Section 5, "Disk headroom", gives the reason for the number.

The store keeps a ``\\`` in an object key. Without ``-s3.allowBackslashInKey``,
SeaweedFS rewrites it to ``/``, while storage reads it as an ordinary name character.
The live-s3 job proves the flag's effect, but on its own copy of this line in
``api.yml``; this test pins the deployed copy.

The store opts out of SeaweedFS's usage statistics. Unset, ``-master.telemetry``
defaults to true, and the master's boot log announces a report of anonymous cluster
statistics to ``telemetry.seaweedfs.com`` once 10 GiB are stored. ``weed server``
refuses the ``-telemetry=false`` that the log suggests; the master-prefixed flag is the
one it accepts.

The store purges its metadata log. The filer logs every metadata change and deletes
none of it by itself, so the log would grow with every publish. The master runs the
script in ``WEED_MASTER_MAINTENANCE_SCRIPTS`` every
``WEED_MASTER_MAINTENANCE_SLEEP_MINUTES``. Without ``-force``, the purge keeps what the
bucket's lifecycle rules need: their days and one more. DEPLOYMENT.md Section 5,
"Steady-state prevention", describes it.

Static text parsing, like the other ``compose.yaml`` guards in this suite: the api
has no YAML dependency. For the flags, only the entrypoint's ``exec`` line is read,
as the argv the shell passes, with a ``#`` comment dropped as the shell drops it. A
comment that names the flag, on its own line or after the command, therefore cannot
satisfy the test.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from tests.test_compose_log_forwarding import _compose_service


def _weed_server_argv() -> list[str]:
    """The argv of the ``exec`` that ends the seaweedfs entrypoint and starts weed."""

    (command,) = (
        line.strip()
        for line in _compose_service("seaweedfs").splitlines()
        if line.strip().startswith("exec ")
    )
    return shlex.split(command, comments=True)


def test_seaweedfs_keeps_five_percent_of_its_filesystem_free() -> None:
    minimums = [
        arg for arg in _weed_server_argv() if arg.startswith("-volume.minFreeSpace=")
    ]
    assert minimums == ["-volume.minFreeSpace=5"]


def test_seaweedfs_does_not_bind_the_lance_namespace_listener() -> None:
    lance_ports = [
        arg for arg in _weed_server_argv() if arg.startswith("-s3.port.lance=")
    ]
    assert lance_ports == ["-s3.port.lance=0"]


def test_seaweedfs_opts_out_of_usage_statistics() -> None:
    telemetry = [
        arg for arg in _weed_server_argv() if arg.startswith("-master.telemetry=")
    ]
    assert telemetry == ["-master.telemetry=false"]


def test_seaweedfs_sets_its_volume_budget() -> None:
    budgets = [arg for arg in _weed_server_argv() if arg.startswith("-volume.max=")]
    assert budgets == ["-volume.max=70"]


def test_seaweedfs_keeps_a_backslash_in_a_key() -> None:
    argv = _weed_server_argv()
    # An option of ``weed server``, so it goes after ``server``.
    assert "-s3.allowBackslashInKey" in argv[argv.index("server") + 1 :]


def test_seaweedfs_logs_to_stderr_only() -> None:
    argv = _weed_server_argv()
    # A glog option of ``weed`` itself: ``weed server`` does not accept it.
    weed_options = argv[argv.index("weed") + 1 : argv.index("server")]
    assert "-logtostderr=true" in weed_options


def test_seaweedfs_runs_weed_as_the_seaweed_user() -> None:
    argv = _weed_server_argv()
    assert argv[: argv.index("weed")] == ["exec", "su-exec", "seaweed"]
    commands = {
        line.strip()
        for line in _compose_service("seaweedfs").splitlines()
        if not line.strip().startswith("#")
    }
    assert "chown -R seaweed:seaweed /data" in commands


def test_seaweedfs_purges_its_metadata_log_and_keeps_what_the_rule_needs() -> None:
    environment = dict(
        re.findall(
            r'^      (WEED_MASTER_MAINTENANCE_\w+): "(.*)"$',
            _compose_service("seaweedfs"),
            re.MULTILINE,
        )
    )
    assert float(environment["WEED_MASTER_MAINTENANCE_SLEEP_MINUTES"]) > 0
    command, *arguments = shlex.split(environment["WEED_MASTER_MAINTENANCE_SCRIPTS"])
    assert command == "fs.log.purge"
    assert arguments[:-1] == ["-daysAgo"]  # so no ``-force``

    provisioner = Path(__file__).parents[2] / "scripts/provision_object_lifecycle.py"
    rule = re.search(r"^DAYS_AFTER_INITIATION = (\d+)$", provisioner.read_text(), re.M)
    assert rule is not None
    assert int(arguments[-1]) > int(rule[1]) + 1
