"""Shared handling for failed control-plane command outcomes.

A use case turns a failed outcome into its error through :func:`dispatch_failure`,
so the Worker's failure detail is logged once at WARN with its server and command
kind. The detail stays out of the HTTP response, because it can hold Worker host
paths: the response carries only a reason code.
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

# A command can fail in ways the Worker names. Each such status maps to the reason
# in the error body, in place of the generic ``command_failed``.
#
# ``worker_busy``: the Worker refused the command without applying it, because
# another mutating command for the server is running there or a failed-stop orphan
# is still being resolved. Both pass, so a later attempt can succeed. It is not
# ``server_busy``, which is an API-side lifecycle lock held past the acquire
# budget.
#
# ``command_dropped``: the game server closed its RCON connection without
# replying to a console command, which is how it answers a packet that did not
# arrive in one read. The server was reached; it is not down.
#
# ``server_properties_unreadable``: the server's ``server.properties`` is not a
# regular file, or is larger than the Worker's read cap, so the Worker could not
# take the ports for a launch, or the RCON credentials for a console command or
# for quiescing a running snapshot. The user restores a regular file. Which
# refusal it was is only in the log.
#
# ``command_expired``: the command waited on the Worker past its budget and was
# answered without being run. That is a definite "not applied", where
# ``command_failed`` means "may have been".
#
# ``worker_unavailable``: the Worker answered, but its execution backend did not,
# so the command did not complete successfully. A start cut short may still have
# run its container, which the Worker then removes or records as a leftover. A
# Worker that did not answer at all gets the same reason
# (``WorkerUnavailableError``), and the edge renders both 503. No other command
# holds the server, so nothing promises that the next attempt succeeds.
#
# ``working_set_torn``: the Worker refused a hydrate or a launch because the
# server's working set at rest holds a corrupt region file. The set may be the
# only copy of the world, so the Worker neither boots it nor replaces it, and no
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

# The transfer failures the Worker names, each with its reason.
#
# ``member_name_refused``: the working set holds a member the Worker's snapshot
# walk would refuse to pack, a directory too deep or a path too long
# (``member_name.py``). A start's hydrate refuses such a set before its swap,
# since the server would start and then never snapshot, and a snapshot of a
# running server fails with it. No retry clears it: the user moves or deletes the
# member while the server is stopped.
_TRANSFER_FAILURE_REASONS: dict[TransferFailureReason, str] = {
    TransferFailureReason.MEMBER_NAME_REFUSED: "member_name_refused",
}

# The file refusals the Worker names on a launch, each with its reason.
#
# ``launch_file_is_a_directory``: a start's or a restart's relaunch could not
# write a file it carries (``edits_before_launch``, the player-group files)
# because the server's own code put a directory at that name. Nothing was
# launched, and a restart has already stopped the server. No retry clears it: the
# user deletes that directory while the server is stopped. Of the commands that
# reach :func:`dispatch_failure`, only a launch answers ``IS_A_DIRECTORY``; the
# file routes map their own file refusals (``files.py``).
_FILE_ACCESS_REASONS: dict[FileAccessReason, str] = {
    FileAccessReason.IS_A_DIRECTORY: "launch_file_is_a_directory",
}

# The Worker refused the command because it holds a failed-stop orphan: an
# instance whose driver Stop could not confirm termination, so the process may
# still be alive. It is not in ``_SANITIZED_REASONS``, because ``INVALID_STATE``
# means different things per kind: "already running" for a start or a hydrate, the
# orphan for a restart or a console command. Those two callers pass it explicitly.
# A start, a hydrate or a stopped server's snapshot over an orphan is answered
# ``BUSY`` instead, because it can succeed once the orphan is resolved.
FAILED_STOP_ORPHAN_REASON = "failed_stop_orphan"


def dispatch_failure(
    *,
    server_id: ServerId,
    kind: str,
    outcome: CommandOutcome,
    reason: str | None = None,
) -> CommandDispatchError:
    """Log a failed command outcome at WARN and build the typed dispatch error.

    ``reason`` names the error body's reason for a refusal the caller classified
    from the kind as well as the status (``FAILED_STOP_ORPHAN_REASON``), and wins.
    Without it, a transfer failure or a file refusal the Worker named takes its
    own reason, and any other status takes the one in ``_SANITIZED_REASONS``.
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
