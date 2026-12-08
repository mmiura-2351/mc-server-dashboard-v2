"""Shared handling for failed control-plane command outcomes (issue #194/#200).

Every ``CommandDispatchError(outcome.message or outcome.status.value)`` raise in
the application layer flows through :func:`dispatch_failure`, so the Worker's
failure detail is recorded once at WARN — with server and command-kind context —
before the edge maps the error to a generic 409. The raw Worker message stays out
of the HTTP response (it can leak Worker host paths), so it is logged, not
returned. Lives in its own module so every use case (lifecycle, backups, files,
snapshot scheduler) shares it without a cross-module private import.
"""

from __future__ import annotations

import logging

from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    FileAccessReason,
    TransferFailureReason,
)
from mc_server_dashboard_api.servers.domain.errors import CommandDispatchError
from mc_server_dashboard_api.servers.domain.value_objects import ServerId

_LOG = logging.getLogger(__name__)

# Sanitized start-failure categories the Worker classifies (issue #225/#824).
# Their status maps directly to the 409 body reason so an operator sees e.g.
# ``port_conflict`` instead of the generic ``command_failed`` -- without the raw
# daemon text (still log-only) leaking into the response.
#
# ``worker_busy`` (issue #867): the Worker refused the command without applying it
# because the id is not free yet -- either an in-flight reservation (a mutating
# lifecycle command already running on the Worker side) or a failed-stop orphan its
# converger is still resolving (issue #2476). Both are unsettled, and both mean the
# refused command succeeds on a later attempt, so the row keeps desired=running +
# the assignment and self-heals. Clients can distinguish this from ``server_busy``
# (#876), which is an API-side lifecycle lock contention (a gated op holds the lock
# past the acquire budget), and retry in a moment rather than treating it as a
# settled failure. It is not lifecycle-only: the backup-create route renders the
# same reason for a SnapshotTrigger the Worker refused with BUSY (issue #2436),
# which is the only sanitized status that kind can produce.
#
# ``command_dropped`` (issue #3366): the game server closed its RCON connection
# without replying to a console command, which is how it answers a packet that did
# not arrive in one read. Only a ServerCommand can produce it, and it tells the
# user the server was reached but dropped the command -- not that it is down.
#
# ``server_properties_unreadable`` (issue #3347): the Worker refused the server's
# ``server.properties`` because it is not a regular file (a symlink, a FIFO, ...)
# or is larger than its read cap, so it could not take the ports for a start or a
# restart's relaunch, the RCON credentials for a console command, or quiesce a
# running snapshot (a manual backup). The user restores a regular file; which
# refusal it was, and where, stays in the log with the rest of the message.
#
# ``command_expired`` (issue #3305): the command waited on the Worker past its
# budget -- behind an earlier command for the same server, or for a slot of the
# Worker-wide concurrency cap -- and was answered EXPIRED without being run. That
# is a definite "not applied", the opposite of the catch-all ``command_failed``'s
# "may have been", so clients say the command did not run and can be retried.
#
# ``worker_unavailable`` (issues #3673, #3678): the Worker answered, but its
# execution backend did not -- a start's container create or start timed out, a
# container a failed start left behind could not be removed, or the daemon could
# not list or inspect the server's containers -- so the command did not complete
# successfully (a start the bound cut short may still have run its container,
# which the Worker then removes or records as a leftover). It is the
# reason a Worker that did not answer at all gets (``WorkerUnavailableError``),
# and the edge renders it 503 the same way: a transient condition the client
# retries. Unlike ``worker_busy`` no other command holds the id, so nothing
# promises the next attempt succeeds, and the reconciler backs its retries off.
#
# ``working_set_torn`` (issue #3204): the Worker refused a start's hydrate or
# launch, or a restart's relaunch, because a region check of the server's
# working set at rest found a corrupt region file. The set may hold the only
# copy of the world, so the Worker neither boots it nor replaces it, and no
# retry succeeds until an operator has recovered it (STORAGE.md Section 4.7).
WORKER_BUSY_REASON = "worker_busy"
WORKER_UNAVAILABLE_REASON = "worker_unavailable"
_SANITIZED_REASONS: dict[CommandStatus, str] = {
    CommandStatus.PORT_CONFLICT: "port_conflict",
    CommandStatus.IMAGE_MISSING: "image_missing",
    CommandStatus.BUSY: WORKER_BUSY_REASON,
    CommandStatus.COMMAND_DROPPED: "command_dropped",
    CommandStatus.SERVER_PROPERTIES_UNREADABLE: "server_properties_unreadable",
    CommandStatus.EXPIRED: "command_expired",
    CommandStatus.UNAVAILABLE: WORKER_UNAVAILABLE_REASON,
    CommandStatus.WORKING_SET_TORN: "working_set_torn",
}

# The transfer failures the Worker names, each with its reason (issue #3976).
#
# ``member_name_refused``: a start's hydrate refused the stored working set
# because it holds a member the Worker's snapshot walk would refuse to pack: a
# directory deeper than the member-name rule's depth, or a path longer than its
# path bound (``member_name.py``). Such a tree would start and then never
# snapshot. The Worker refused it before its swap, so its working dir is as it
# was, and no retry clears it: the user moves or deletes the member while the
# server is stopped. A snapshot the Worker refused for such a member carries it
# too (issue #3342): a backup of the running server answers it.
_TRANSFER_FAILURE_REASONS: dict[TransferFailureReason, str] = {
    TransferFailureReason.MEMBER_NAME_REFUSED: "member_name_refused",
}

# The file refusals the Worker names on a launch, each with its reason (issue
# #3299).
#
# ``launch_file_is_a_directory``: a start's or a restart's relaunch could not
# write a file it carries (``edits_before_launch``, the player-group files)
# because the server's own code put a directory at that name. Nothing was
# launched, and a restart has already stopped the server. No retry clears it:
# the user deletes that directory while the server is stopped. Only the
# launch's edit write answers ``IS_A_DIRECTORY`` among the commands that reach
# :func:`dispatch_failure`; the file routes map their own file refusals
# (``files.py``). A link at the name is not named here: a snapshot leaves links
# out, so the Files tab does not show it.
_FILE_ACCESS_REASONS: dict[FileAccessReason, str] = {
    FileAccessReason.IS_A_DIRECTORY: "launch_file_is_a_directory",
}

# The Worker refused the command because it holds a failed-stop orphan for the
# server: an instance whose driver Stop could not confirm termination, so the
# process may still be alive (issue #2466, Worker issue #251). It is NOT in
# ``_SANITIZED_REASONS``: that map is keyed by status alone, and ``INVALID_STATE``
# means different things per kind -- "already running" for a start or a hydrate,
# the orphan and nothing else for ``RestartServer`` / ``ServerCommand``, whose only
# other refusals carry different codes. So the two callers that can name it pass it
# explicitly.
#
# Only those two kinds carry this reason, and that asymmetry is deliberate (issue
# #2476). A restart or a console command over an orphan is refused for what the
# state IS and will not be carried out once the orphan converges, so naming the
# state is the honest answer. A start / hydrate / stopped-id snapshot over the same
# orphan WILL succeed once it converges, so the Worker answers ``BUSY`` for those
# and they render ``worker_busy`` above -- a retryable contention, not a verdict.
FAILED_STOP_ORPHAN_REASON = "failed_stop_orphan"


def dispatch_failure(
    *,
    server_id: ServerId,
    kind: str,
    outcome: CommandOutcome,
    reason: str | None = None,
) -> CommandDispatchError:
    """Log a failed command outcome at WARN and build the typed dispatch error.

    ``reason`` names the 409 body reason for a refusal the caller classified from
    the *kind* as well as the status (e.g. ``FAILED_STOP_ORPHAN_REASON``), which
    the status-keyed ``_SANITIZED_REASONS`` cannot express. It wins over that map;
    omitted, a transfer failure or a file refusal the Worker named takes its
    reason (``_TRANSFER_FAILURE_REASONS``, ``_FILE_ACCESS_REASONS``), and
    otherwise the map decides as before.
    """

    detail = outcome.message or outcome.status.value
    _LOG.warning(
        "command %s failed for server %s: %s",
        kind,
        server_id.value,
        detail,
    )
    return CommandDispatchError(
        detail,
        reason=reason
        or _TRANSFER_FAILURE_REASONS.get(outcome.transfer_failure_reason)
        or _FILE_ACCESS_REASONS.get(outcome.file_access_reason)
        or _SANITIZED_REASONS.get(outcome.status),
        status=outcome.status,
    )
