"""How a refused or failed lifecycle or command attempt is classified and named.

The HTTP routes and the schedule runner read the one table, so a run's detail names a
refusal as the route answers it.
"""

from __future__ import annotations

from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.servers.domain.control_plane import (
    HeldServerWorkerNotConnectedError,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    EulaNotAcceptedError,
    FinalSnapshotRefusedError,
    InvalidLifecycleTransitionError,
    LaunchFileIsADirectoryError,
    LifecycleLockLostError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    PinnedWorkerUnavailableError,
    PortRangeExhaustedError,
    ServerBusyError,
    ServerCreationIncompleteError,
    ServerFileStorageUnavailableError,
    ServerNotRunningError,
    ServerPartlyDeletedError,
    SnapshotUploadInFlightError,
    WorkerNotYetReconnectedError,
    WorkingSetSeedFailedError,
    WorkingSetTornError,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import JarProvisioningError

# Each typed error with its audit outcome, a refused attempt (DENIED) or a transient
# fleet or provisioning failure (ERROR), and its reason.
LIFECYCLE_REFUSALS: dict[type[Exception], tuple[Outcome, str]] = {
    InvalidLifecycleTransitionError: (Outcome.DENIED, "invalid_transition"),
    LifecycleTransitionConflictError: (Outcome.DENIED, "transition_conflict"),
    EulaNotAcceptedError: (Outcome.DENIED, "eula_not_accepted"),
    # A server whose create seed or import did not finish: its
    # working set is only what was written. No retry clears it; deleting the
    # server and creating or importing it again does.
    ServerCreationIncompleteError: (Outcome.DENIED, "creation_incomplete"),
    # A server whose delete got past its prune and whose row stayed:
    # only deleting it again clears it.
    ServerPartlyDeletedError: (Outcome.DENIED, "deletion_incomplete"),
    # A Worker holds the server's working set torn: no start is
    # sent until a platform admin recovers the set and clears the mark. The
    # reason is the one the Worker's own refusal answers.
    WorkingSetTornError: (Outcome.DENIED, "working_set_torn"),
    # StartServer holds the per-server lifecycle lock for its flip; if a gated op
    # holds it past the acquire budget the start is refused as a transient 409
    # ``server_busy``, the same retry-able conflict the gated routes
    # surface. Only start takes the lock, so stop/restart never raise this.
    ServerBusyError: (Outcome.DENIED, "server_busy"),
    # StartServer did not hydrate its Worker while that Worker's snapshot upload
    # of the server was still in flight. The start keeps its intent
    # and the Worker, and the reconciler retries it there: a start that is
    # pending, as after a refused hydrate.
    SnapshotUploadInFlightError: (Outcome.DENIED, "upload_in_flight"),
    # The start lost that lock before its flip: nothing started,
    # and the retry takes the lock afresh.
    LifecycleLockLostError: (Outcome.ERROR, "lifecycle_lock_lost"),
    CommandDispatchError: (Outcome.DENIED, "command_failed"),
    # A stop of a held server retried its final snapshot, and the Worker refused
    # it BUSY or UNAVAILABLE again: the server stays assigned, the
    # reconciler keeps retrying, and the operator may release it without the
    # snapshot instead.
    FinalSnapshotRefusedError: (Outcome.DENIED, "final_snapshot_refused"),
    ServerNotRunningError: (Outcome.DENIED, "server_not_running"),
    NoEligibleWorkerError: (Outcome.ERROR, "no_eligible_worker"),
    # The Worker a pinned server is placed on cannot take it: a
    # refusal, since the server runs nowhere else until the pin changes.
    PinnedWorkerUnavailableError: (Outcome.DENIED, "pinned_worker_unavailable"),
    WorkerUnavailableError: (Outcome.ERROR, "worker_unavailable"),
    # A stop of a server held by a refused final snapshot whose Worker is not
    # connected: it releases nothing, and the 503 says what does.
    HeldServerWorkerNotConnectedError: (Outcome.ERROR, "worker_unavailable"),
    # A stop that would release a server from a Worker that has not registered
    # with this process, within a grace of the listener's start:
    # it releases nothing, and the 503's Retry-After says when that grace ends.
    WorkerNotYetReconnectedError: (Outcome.ERROR, "worker_not_yet_reconnected"),
    JarProvisioningError: (Outcome.ERROR, "jar_unavailable"),
    # StartServer could not regenerate a player file a group change left stale.
    # Raised before the desired-state flip, so nothing started; a
    # storage failure is transient, and the retry makes the write again.
    WorkingSetSeedFailedError: (Outcome.ERROR, "seed_failed"),
    # StartServer had an interrupted restore of Geyser to finish, and every port of the
    # Bedrock window is taken. Nothing started; a start works once a port is free.
    PortRangeExhaustedError: (Outcome.ERROR, "bedrock_port_range_exhausted"),
    # ...unless a directory is at the file's name: no retry clears
    # that, so the start answers the reason the Worker's refusal of the same write
    # answers, and the user deletes the directory.
    LaunchFileIsADirectoryError: (Outcome.DENIED, "launch_file_is_a_directory"),
    # StartServer's EULA read or ``accept_eula`` write hit a store outage.
    # Both run before the desired-state flip, in a transaction that is
    # then rolled back, so nothing started and the retry repeats the same read or
    # rewrites the same ``eula.txt``.
    ServerFileStorageUnavailableError: (Outcome.ERROR, "storage_unavailable"),
}
