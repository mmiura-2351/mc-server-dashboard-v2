/**
 * Console-tab command error presentation.
 *
 * A failed console command appends one transcript line under the echoed
 * command, and raises a toast with the same text. The causes the command route
 * can report call for different next actions, so each gets its own line.
 *
 * This is deliberately its own map rather than `lifecycleErrors.ts`: those
 * strings are toasts about a state change, and several are wrong for a console
 * line — `worker_unavailable` there says "try again", but a console command
 * whose dispatch timed out may already have run, and `server_not_running` there
 * is the "state changed — refreshed" toast, which names nothing in a
 * transcript.
 *
 * 403 is intentionally absent because `useOnForbidden` owns its toast and
 * permission-refresh side effect before a caller reaches this mapper.
 */

import { ApiError } from "../api/client.ts";
import type { TranslationKey } from "../i18n/index.ts";

// The reasons POST .../command renders for a command that failed
// (servers/api/servers.py send_server_command, servers/application/lifecycle.py
// SendServerCommand):
//
// - `worker_unavailable` (503) — the dispatch timed out or lost the Worker
//   session, so whether the line ran is unknown and a blind resend may run it
//   twice. A Worker that was not connected answers the same, and there the line
//   did not run; the API does not say which.
// - `server_not_running` (409) — the API's observed state is not running, or
//   the Worker holds no instance for the id. The command did not run.
// - `failed_stop_orphan` (409) — the Worker holds an instance whose stop it
//   could not confirm; the process may still be alive, so this must not read as
//   "not running". The command did not run.
// - `command_dropped` (409) — the game server closed its RCON connection before
//   any reply byte. It does that, without running it, to a packet that did not
//   arrive in one read, so a long command on some networks meets it; but a
//   server that ran the command and then crashed looks the same, so whether it
//   ran is unknown and the line asks for a check before a retry.
// - `server_properties_unreadable` (409) — the Worker refuses the server's
//   `server.properties` (not a regular file, or over its 4 MiB read cap), and
//   RCON's credentials are in it, so nothing was dialled and the command was
//   not sent. The file cannot be repaired while the server runs, so the line
//   says to stop it first.
// - `command_expired` (409) — the command waited on the Worker, behind other
//   work, past its budget and was answered without being run. RCON was never
//   opened, so this is not `command_failed`'s line: the command definitely did
//   not run, and sending it again is safe.
// - `command_failed` (409) — the Worker reached a running server but its RCON
//   connection failed otherwise (open, auth, or a round trip that timed out). A
//   command the server understood and refused (an unknown command, bad syntax)
//   is NOT this: the server answers it over RCON as ordinary output, which
//   arrives as a 200 and is already shown verbatim.
//
// Anything else (a 404 for a deleted server, a network error) keeps the generic
// line.
const CONSOLE_REASON_PRESENTATION: Record<string, TranslationKey> = {
  worker_unavailable: "serverDetail.console.error.workerUnavailable",
  server_not_running: "serverDetail.console.error.notRunning",
  failed_stop_orphan: "serverDetail.console.error.failedStopOrphan",
  command_dropped: "serverDetail.console.error.commandDropped",
  server_properties_unreadable:
    "serverDetail.console.error.serverPropertiesUnreadable",
  command_expired: "serverDetail.console.error.commandExpired",
  command_failed: "serverDetail.console.error.rconFailed",
};

/** Select the Console-tab transcript line for a failed command. */
export function consoleCommandErrorPresentation(
  error: unknown,
): TranslationKey {
  if (error instanceof ApiError && error.reason !== undefined) {
    const presentation = CONSOLE_REASON_PRESENTATION[error.reason];
    if (presentation !== undefined) {
      return presentation;
    }
  }
  return "serverDetail.commandFailed";
}
