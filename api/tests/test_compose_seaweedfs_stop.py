"""The bundled object store stops inside its grace.

``weed server`` gets no pre-stop sleep. Unset, ``-volume.preStopSeconds`` is
10: on SIGTERM the volume server sleeps 10 s before it closes its volumes, so
that a cluster's master can send writes to other volume servers. This store
has no other volume server, so the sleep would add 10 s to every stop for
nothing.

The seaweedfs service's ``stop_grace_period`` stays above every wait that weed
bounds in its own code on SIGTERM. weed stops its servers one at a time, so the
waits add up. Docker kills weed when the grace runs out, and its 10 s default
is shorter than the filer's last metadata-log flush alone, which retries for
its 15 s when weed has closed the volume server first. A stop within a minute
of a write can then end in SIGKILL (exit 137).

The bounds are read from weed's source at the 4.57 tag, the image
``compose.yaml`` pins, so an image bump has to read them again. The grace is
not sized for the waits weed leaves unbounded, such as the volume server's
sync of what is not yet on disk.
"""

from __future__ import annotations

import re

from tests.test_compose_log_forwarding import _compose_service
from tests.test_compose_seaweedfs_flags import _weed_server_argv

# Docker's stop timeout for a service that sets no stop_grace_period.
_DOCKER_DEFAULT_GRACE_SECONDS = 10

# Each wait weed 4.57 bounds on this store's stop path, in seconds, with where
# the bound is set. The S3 gateway's and the filer's HTTP and gRPC drains run
# together, so each counts once; the volume server stops its HTTP server first, and
# the gRPC stop that follows is unbounded.
_WEED_BOUNDED_STOP_WAITS = {
    # weed/command/shutdown.go (HTTP) and weed/command/s3.go (gRPC).
    "the S3 gateway's drain": 15,
    # weed/server/filer_server.go, masterRemovalWaitBudget.
    "the filer's wait for the master to drop it": 5,
    # weed/command/shutdown.go (HTTP) and weed/command/filer.go (gRPC).
    "the filer's drain": 15,
    # weed/filer/filer_notify.go, shutdownMetadataLogFlushBudget.
    "the filer's last metadata-log flush": 15,
    # weed/command/volume.go, the cluster HTTP server's StopTimeout.
    "the volume server's HTTP drain": 30,
}
# Not listed: the filer's leaveLockRingBudget, 10 s (weed/server/filer_server.go),
# as a filer with no peer in its lock ring returns from the leave at once; and
# that HTTP server's KillTimeout, 1 min, as weed/util/httpdown/http_down.go
# closes every connection left and returns without waiting.


def _seaweedfs_stop_grace_seconds() -> int:
    """The seaweedfs service's grace: its ``stop_grace_period``, or Docker's default."""

    for line in _compose_service("seaweedfs").splitlines():
        if not line.strip().startswith("stop_grace_period:"):
            continue
        match = re.fullmatch(r"    stop_grace_period: (\d+)s", line)
        # Any other spelling (1m30s, quoted, a trailing comment) is refused here
        # rather than read as no grace at all.
        assert match, f"cannot read the seaweedfs service's grace: {line.strip()!r}"
        return int(match.group(1))
    return _DOCKER_DEFAULT_GRACE_SECONDS


def test_seaweedfs_stops_inside_its_grace() -> None:
    waits = [
        arg for arg in _weed_server_argv() if arg.startswith("-volume.preStopSeconds=")
    ]
    assert waits == ["-volume.preStopSeconds=0"]
    assert sum(_WEED_BOUNDED_STOP_WAITS.values()) < _seaweedfs_stop_grace_seconds()
