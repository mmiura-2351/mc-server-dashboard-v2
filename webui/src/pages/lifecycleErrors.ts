/**
 * Map a lifecycle mutation error to its toast message (WEBUI_SPEC.md 7.4).
 *
 * The API answers 409 for lifecycle races, which take the generic state-changed
 * toast, and for several causes that are not races, which that toast would
 * misname. Such a cause gets its own message where it is worth naming, from the
 * tables below; a 409 they do not cover keeps the state-changed toast.
 * `invalid_transition`, `transition_conflict` and `server_not_running` keep it:
 * the server really did move, or was never in the state the caller assumed, so
 * refreshing is the right response. Two of them take a verb-specific message
 * where they are no race: `invalid_transition` on a start, and
 * `server_not_running` on a restart.
 *
 * A 503 with a recognized `reason` gets its own message too. A start, stop or
 * restart that no answer came back for, such as one the tunnel cut off with its
 * own 524, says that the action may still be running: the API runs it to its
 * end. All other errors fall back to the generic action-failed toast.
 *
 * 403 is intentionally NOT handled here: it carries a side effect (refetching
 * capabilities) that lives in `useOnForbidden`. Callers run that glue first and
 * only reach this helper for non-403 errors.
 *
 * Callers pass the lifecycle verb they asked for, since what a failed request
 * leaves pending depends on it: a failed stop is still going to be retried, a
 * failed restart is still going to come back. Omitting it keeps the
 * verb-agnostic message.
 */

import { ApiError } from "../api/client.ts";
import type { TranslationKey } from "../i18n/index.ts";
import type { FinalSnapshotRefusal } from "./serverState.ts";
import { gotNoAnswer } from "./unanswered.ts";

// The lifecycle verb the failed request asked for.
export type LifecycleAction = "start" | "stop" | "restart";

// 409 reasons that get a specific message, whatever the verb unless
// VERB_SPECIFIC_409_MESSAGE has one for it.
//
// - `port_conflict`, `image_missing`: failures the Worker names, as the API
//   renders them (`_SANITIZED_REASONS` in
//   servers/application/command_dispatch.py).
// - `server_unsettled`: the at-rest precondition on the export mint
//   (servers/api/servers.py), a standing requirement rather than a race, so the
//   message names it.
// - `worker_busy` (another mutating lifecycle command for this server is in
//   flight on the Worker) and `server_busy` (a gated operation held the
//   API-side lifecycle lock past the acquire budget; start only) share one
//   message: both were refused without being applied, both clear on their own,
//   and the operator's only move is to retry. Which layer was busy would be
//   internals they cannot act on. `worker_busy` on a stop or a start differs,
//   see VERB_SPECIFIC_409_MESSAGE.
// - `command_failed`: the catch-all for a `CommandDispatchError` with no
//   sanitized reason (servers/api/servers.py), an outcome the Worker did not
//   classify, typically INTERNAL. It is not a race, but neither is it a promise
//   that nothing moved: of the three verbs only a failed start is compensated
//   back to stopped. Without a verb the message can only name the failure and
//   send the operator to look at the server's state; with one it says what is
//   pending.
// - `failed_stop_orphan`: the Worker holds an instance whose stop it could not
//   confirm, so the process may still be running. Of the three verbs only a
//   restart answers it: a start or a hydrate over such an instance answers
//   `worker_busy`, since it can succeed once the stop is confirmed.
//   `restartPending` would promise a comeback for a server that may never have
//   gone down, and `busy` would name another operation. So the message says
//   what holds whichever verb was refused: the server's condition, and that the
//   host is already ending it on its own.
// - `server_properties_unreadable`: the Worker refused the server's
//   `server.properties`, which is not a regular file or is over its 4 MiB read
//   cap, so it could not take the ports for a start or a restart's relaunch.
//   The remedy is the same whatever the verb: restore a regular file while the
//   server is stopped. The message suggests a backup restore, which re-applies
//   the platform-managed keys: the Files tab refuses to create a file that sets
//   `server-port`.
// - `command_expired`: the command waited on the Worker past its budget, behind
//   an earlier command for the server or for a slot of the Worker-wide
//   concurrency cap, and was answered without being run. So nothing was
//   half-done and there is no state to check, unlike `command_failed`. A
//   restart commits no state change, so nothing is pending. A stop keeps
//   desired=stopped committed over a server that is still running, and the
//   reconciler replays it after a grace; `stopPending` is not used for it,
//   since an operator's stop replays it at once and "try again" holds. A start
//   stays pending and has its own entry in VERB_SPECIFIC_409_MESSAGE.
// - `final_snapshot_refused`: a stop of a server held by a refused final
//   snapshot retried the snapshot, and the Worker refused it BUSY or
//   UNAVAILABLE again. Only a stop reaches it, and nothing moved: the server
//   stays held, the API keeps retrying on its own, and the release without the
//   snapshot is the operator's way out, which the message names.
// - `server_assigned`: the export mint of a server at rest whose stop still
//   holds its Worker (servers/api/servers.py). The header Export is held while
//   the cache shows that, so this is a cache that still showed the server
//   released. It is a standing requirement too, so it takes the release reason
//   the held controls show. No lifecycle verb answers it.
// - `creation_incomplete`: a start or an export mint of a server whose create
//   seed or import has not finished. Start is held while the cache shows the
//   flag, so on a start this is a cache that showed the creation ended. No
//   retry clears it once the creation failed, so the message names the remedy,
//   deleting the server and creating or importing it again.
// - `deletion_incomplete`: a start or an export mint of a server whose delete
//   got past its working-set prune and whose row stayed. No retry clears it, so
//   the message names the remedy, deleting the server again.
// - `member_name_refused`: a start whose hydrate refused the stored files: they
//   hold a folder nested deeper than 128 levels or a path longer than 847
//   bytes, which the host's snapshot could never save. Only a start reaches it,
//   and it is compensated back to stopped. No retry clears it, so the message
//   names the remedy: delete or move that folder while the server is stopped.
// - `launch_file_is_a_directory`: a start, or a restart's relaunch, could not
//   write the server's ops.json or whitelist.json because a folder is at that
//   name. Nothing was launched, and a restart had already stopped the server.
//   No retry clears it, so the message names the remedy on both verbs: delete
//   that folder in the Files tab while the server is stopped.
// - `working_set_torn`: a start, or a restart's relaunch, refused because a
//   region check of the server's world on a host found damaged region files.
//   That world is neither booted nor replaced with the saved copy, which may
//   lack changes it holds. No retry clears it, and no member can: a platform
//   administrator recovers the world (STORAGE.md Section 4.7). So the message
//   is the same on both verbs, and it names who recovers the server rather than
//   a step to take.
//
// None of these replaces the refetch: every lifecycle mutation invalidates in
// `onSettled` whatever the outcome (useLifecycleMutation.ts).
const SPECIFIC_409_MESSAGE: Record<string, TranslationKey> = {
  port_conflict: "dashboard.lifecycle.portConflict",
  image_missing: "dashboard.lifecycle.imageMissing",
  server_unsettled: "serverDetail.error.unsettled",
  worker_busy: "dashboard.lifecycle.busy",
  server_busy: "dashboard.lifecycle.busy",
  command_failed: "dashboard.lifecycle.commandFailed",
  failed_stop_orphan: "dashboard.lifecycle.failedStopOrphan",
  server_properties_unreadable:
    "dashboard.lifecycle.serverPropertiesUnreadable",
  command_expired: "dashboard.lifecycle.commandExpired",
  final_snapshot_refused: "dashboard.lifecycle.finalSnapshotRefused",
  server_assigned: "common.serverAssigned",
  creation_incomplete: "dashboard.lifecycle.creationIncomplete",
  deletion_incomplete: "common.deletionIncomplete",
  member_name_refused: "dashboard.lifecycle.memberNameRefused",
  launch_file_is_a_directory: "dashboard.lifecycle.launchFileIsADirectory",
  working_set_torn: "dashboard.lifecycle.workingSetTorn",
};

// `pinned_worker_unavailable` is a start of a server a platform admin pinned to
// one Worker, which cannot take it. The API tries no other Worker, so the
// server stays stopped and unassigned and nothing is dispatched. The
// `worker_state` member says why, and the message follows it. Members cannot
// see the fleet, so each names the host's state and who can change the choice.
const PINNED_WORKER_409_MESSAGE: Record<string, TranslationKey> = {
  not_connected: "dashboard.lifecycle.pinnedWorkerNotConnected",
  draining: "dashboard.lifecycle.pinnedWorkerDraining",
  full: "dashboard.lifecycle.pinnedWorkerFull",
};

// Reasons whose message depends on the verb, consulted before
// SPECIFIC_409_MESSAGE and falling through to it when the caller did not supply
// an action — or, for a reason SPECIFIC_409_MESSAGE does not carry, to the
// state-changed toast. The API dispatches AFTER committing the intent, so what
// a dispatch failure leaves behind differs per verb
// (servers/application/lifecycle.py):
//
// - start: `command_failed` is compensated back to stopped, so nothing is
//   pending and the verb-agnostic message is right. A start answered BUSY or
//   EXPIRED, itself or by its hydrate, keeps desired=running and its Worker,
//   and the reconciler retries it there.
// - stop: desired=stopped is committed before the dispatch and stands whatever
//   the answer, so the reconciler's redispatch_stop keeps trying. A stop
//   answered `command_failed` or `worker_busy` may still take effect; one
//   answered `command_expired` was never run, but the operator's intent holds
//   for it too. The operator needs to know that the system is on it, not to
//   check state or retry.
// - restart: desired stays running (restart commits no state change), so a
//   Worker that stopped the server and failed to relaunch it
//   (instancemanager.go handleRestart does not recover one) leaves the server
//   down with the reconciler about to start it again.
//
// `worker_busy` on a stop gets the same message as `command_failed`: the stop
// intent is committed, so "wait and try again" understates it. Restart keeps
// the plain busy message because a BUSY refusal there applied nothing and left
// the server as it was.
//
// `worker_busy` on a start is the refusal of the start command or of the
// hydrate before it, which arrive as the same bare reason. The Worker refuses
// both while another mutating command for the server is in flight or while it
// resolves a failed-stop orphan. `upload_in_flight` is a start that did not
// hydrate its Worker because a snapshot upload of the server from that Worker
// was still in flight. All of them leave the start pending, so the message says
// that the start stays pending, that the system retries it on that host, and
// that stopping the server cancels it. It does not ask for another start, which
// would answer `invalid_transition`.
//
// `invalid_transition` on a start: StartServer raises it when desired_state is
// ALREADY running, which is exactly the state a pending start leaves behind,
// and when the Worker it placed the server on refused the hydrate because it
// already runs the server, which leaves that same state. An operator told the
// start is pending who clicks start again would otherwise get the state-changed
// toast, a contradictory answer, so start alone maps it to a message that says
// the server is already coming up.
//
// `server_not_running` is a Worker that holds no live instance for the id. On a
// restart it is no race: the dashboard offers restart for a server observed
// unknown under a running intent ON PURPOSE (serverState.ts `actionApplies`),
// so the refusal can be the expected answer, and "state changed" names nothing
// that changed. A crash that lands just before a restart of a running server
// gets the same answer. desired=running stands, so the reconciler starts the
// server back up once its observed state reflects that it is down, which is
// what restartPending says. Start and stop never see this reason: StopServer
// reads the same Worker outcome as a stop that is done.
const VERB_SPECIFIC_409_MESSAGE: Record<
  string,
  Partial<Record<LifecycleAction, TranslationKey>>
> = {
  command_failed: {
    stop: "dashboard.lifecycle.stopPending",
    restart: "dashboard.lifecycle.restartPending",
  },
  worker_busy: {
    stop: "dashboard.lifecycle.stopPending",
    start: "dashboard.lifecycle.startPending",
  },
  command_expired: {
    start: "dashboard.lifecycle.startExpired",
  },
  invalid_transition: {
    start: "dashboard.lifecycle.startAlreadyRunning",
  },
  upload_in_flight: {
    start: "dashboard.lifecycle.startPending",
  },
  server_not_running: {
    restart: "dashboard.lifecycle.restartPending",
  },
};

// `no_eligible_worker` is a start no Worker can take: nothing was placed or
// dispatched, and the server stays stopped. The `worker_state` member says why.
// Its `not_connected` keeps the plain message below, the one that says to wait;
// each of these names another remedy.
const NO_WORKER_503_MESSAGE: Record<string, TranslationKey> = {
  draining: "dashboard.lifecycle.noWorkerDraining",
  at_server_cap: "dashboard.lifecycle.noWorkerAtServerCap",
  insufficient_memory: "dashboard.lifecycle.noWorkerInsufficientMemory",
};

// 503 reasons, which the API puts in the RFC 9457 `reason` extension member.
const SPECIFIC_503_MESSAGE: Record<string, TranslationKey> = {
  no_eligible_worker: "dashboard.lifecycle.noEligibleWorker",
  worker_unavailable: "dashboard.lifecycle.workerUnavailable",
  jar_unavailable: "dashboard.lifecycle.jarUnavailable",
  // The API's database is down.
  database_unavailable: "common.databaseUnavailable",
  // Stop-only: a stop that would release a server from a Worker that has not
  // re-registered since the API restarted, within a grace of that restart. It
  // released nothing, since the Worker may still come back with the server
  // running.
  worker_not_yet_reconnected: "dashboard.lifecycle.stopWorkerNotYetReconnected",
  // The next three are start-only: of the lifecycle routes this mapping serves,
  // only start touches the server's files. The header Export's mint does too,
  // and words its own (exportErrorMessage). All are raised before the
  // desired-state flip, so nothing started and a retry repeats the step.
  //
  // The start's EULA read or `accept_eula` write found the storage that holds
  // the server's files unavailable.
  storage_unavailable: "dashboard.lifecycle.storageUnavailable",
  // The start could not write a player-group change the server was owed into
  // its ops.json or whitelist.json, or finish the steps an interrupted backup
  // restore had left. Not the create wizard's `seed_failed`
  // message: here the server is intact, so no delete is owed.
  seed_failed: "dashboard.lifecycle.seedFailed",
  // One of those steps gives a restored Geyser its Bedrock port, and every one
  // is in use. The files are fine, so the message names the port.
  bedrock_port_range_exhausted: "dashboard.lifecycle.noBedrockPort",
};

// The 503 counterpart of VERB_SPECIFIC_409_MESSAGE, consulted the same way and
// falling through to SPECIFIC_503_MESSAGE. `worker_unavailable` is the API's
// rendering of a Worker that is not connected or lost its session, of one that
// did not answer in time, of a stop's final snapshot answered as failed while
// its upload was still being committed, and of a Worker that answered
// UNAVAILABLE because its container backend did not cooperate. The generic
// message asks for a retry, which is wrong wherever the verb already committed
// its intent:
//
// - stop: StopServer raises it only once desired=stopped is committed, and
//   compensates nothing, so the stop intent is pending on every
//   worker-unavailable stop.
// - restart: desired stays running, as in the 409 table above, so the
//   reconciler starts the server again if it ends up down, while its Worker
//   stays connected.
// - start: a hydrate or a start the Worker answered UNAVAILABLE, or left
//   unanswered, keeps desired=running and the Worker, so the start IS pending
//   and a retry answers `invalid_transition`. A hydrate the API could not send,
//   for want of a connected Worker or of its own data-plane settings, is
//   compensated back to stopped, so the message also says when starting again
//   is right.
//
// The strings are NOT the *Pending ones of the 409 entries, which say what the
// server did: a timeout answers nothing (a graceful stop can outlive the API's
// dispatch deadline and still succeed), and an UNAVAILABLE says only that the
// command did not complete successfully. So these say the outcome is
// unconfirmed. The stop intent is re-driven (redispatch_stop keeps retrying
// it), so that string states the retry. An undelivered restart is never
// re-sent, so that string is conditional ("if it stays down", "as long as the
// host stays connected") rather than a promise to bring the server back.
//
// `no_eligible_worker`, `jar_unavailable`, `storage_unavailable`,
// `seed_failed` and `bedrock_port_range_exhausted` are absent: all are raised by StartServer before any intent is
// committed, so nothing is ever pending.
const VERB_SPECIFIC_503_MESSAGE: Record<
  string,
  Partial<Record<LifecycleAction, TranslationKey>>
> = {
  worker_unavailable: {
    stop: "dashboard.lifecycle.stopUnconfirmed",
    restart: "dashboard.lifecycle.restartUnconfirmed",
    start: "dashboard.lifecycle.startUnconfirmed",
  },
};

// Consulted before VERB_SPECIFIC_503_MESSAGE when the API names the Worker
// `not_connected` (the `worker_state` member of a lifecycle 503): not connected
// at dispatch, or its session ended while the command waited (a fast reconnect
// ends the old session the same way, so the Worker may in fact be back; the
// recovery below still holds). The unconfirmed messages fit a Worker that is
// connected and may still finish the command. While a Worker is away the
// reconciler skips its servers that are meant to run, and nothing moves them to
// another one on its own (CONFIGURATION.md 5.6, "A Worker that never
// reconnects").
//
// - stop: the intent stands, as above, but nothing is re-sent while the Worker
//   is gone. The reconciler releases the server from it once its grace lapses,
//   or a second stop does at once, and a start can then place it on another
//   Worker. While an upload of the server from that Worker is still being
//   committed, neither releases it, and that second stop answers 409. Within a
//   grace of an API restart, a second stop answers `worker_not_yet_reconnected`
//   until the Worker has re-registered. A Worker back before the release has
//   the stop resumed, which a retried stop does at once, including for a server
//   whose process is already gone and is owed only its final snapshot. The
//   message promises no outcome for that return, since the Worker may refuse
//   the stop or the snapshot and keep the server held, and names no final
//   snapshot: none is taken of a server still awaiting its hydrate.
// - restart: desired stays running, but an undelivered restart is never
//   re-sent, so the operator restarts it once the Worker is back, or moves it
//   (stop, stop again, start).
// - start: a hydrate sent to a Worker that was not connected is compensated
//   back to stopped, while a hydrate whose session ended while it waited, or a
//   start command that met either, keeps the start pending until the Worker is
//   back. The client cannot tell them apart, so the message covers both.
//
// The stop and restart messages say moving is safe only once the old host is
// known to be down: the release stops nothing there, so an instance still alive
// on it can run beside the new one, and nothing fences it. The copy carries the
// steps and that precondition itself rather than pointing to the docs, which
// not every member can read. `no_answer`, and no member at all (the Worker's
// own UNAVAILABLE answer, or a cause the API cannot name), keep the unconfirmed
// messages.
const WORKER_NOT_CONNECTED_503_MESSAGE: Record<
  string,
  Partial<Record<LifecycleAction, TranslationKey>>
> = {
  worker_unavailable: {
    stop: "dashboard.lifecycle.stopWorkerOffline",
    restart: "dashboard.lifecycle.restartWorkerOffline",
    start: "dashboard.lifecycle.startWorkerOffline",
  },
};

// Consulted before WORKER_NOT_CONNECTED_503_MESSAGE when the caller's server is
// held by a refused final snapshot. The API keeps such a server held through a
// stop while its Worker is gone: the stop releases nothing, so "stop the server
// again to release it" is wrong for it. It is released by the Worker's return
// once the stop completes there, by the reconciler's full grace without the
// snapshot, or by the release without it, and the message names those three. It
// names no snapshot for the return: none is taken of a server still awaiting
// its hydrate.
//
// It keys on the caller's held state or on the response, whichever shows the
// server held. Of the lifecycle 503s, only the API's answer to a held stop
// carries a `detail`, so it shows the server held to a caller that has yet to
// see the refusal. A retry of the held server's snapshot whose session ends
// answers a bare `not_connected` 503 instead and keeps the refusal, so there
// the caller's held state shows it.
const HELD_WORKER_NOT_CONNECTED_503_MESSAGE: Record<
  string,
  Partial<Record<LifecycleAction, TranslationKey>>
> = {
  worker_unavailable: {
    stop: "dashboard.lifecycle.stopHeldWorkerOffline",
  },
};

// Look up the verb-specific message for a reason, if the caller supplied a verb
// and the table has an entry for it.
function verbSpecificMessage(
  table: Record<string, Partial<Record<LifecycleAction, TranslationKey>>>,
  reason: string,
  action: LifecycleAction | undefined,
): TranslationKey | undefined {
  return action === undefined ? undefined : table[reason]?.[action];
}

export function isEulaNotAccepted(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    error.reason === "eula_not_accepted"
  );
}

/**
 * The toast for a failed lifecycle request. `refusal` is the final-snapshot
 * refusal the caller's server is held for (`finalSnapshotRefusal`), when the
 * caller knows it: a held server's offline stop is worded apart, whether the
 * refusal or the 503's `detail` shows it held.
 */
export function lifecycleErrorMessage(
  error: unknown,
  action?: LifecycleAction,
  refusal?: FinalSnapshotRefusal | null,
): TranslationKey {
  const problem = error instanceof ApiError ? error : undefined;
  if (action !== undefined && gotNoAnswer(problem?.status, problem?.reason)) {
    return "dashboard.lifecycle.noAnswer";
  }
  if (error instanceof ApiError && error.status === 409) {
    if (
      error.reason === "pinned_worker_unavailable" &&
      error.workerState !== undefined &&
      error.workerState in PINNED_WORKER_409_MESSAGE
    ) {
      return PINNED_WORKER_409_MESSAGE[error.workerState];
    }
    if (error.reason !== undefined) {
      const byVerb = verbSpecificMessage(
        VERB_SPECIFIC_409_MESSAGE,
        error.reason,
        action,
      );
      if (byVerb !== undefined) {
        return byVerb;
      }
      if (error.reason in SPECIFIC_409_MESSAGE) {
        return SPECIFIC_409_MESSAGE[error.reason];
      }
    }
    return "dashboard.stateChanged";
  }
  if (error instanceof ApiError && error.status === 503) {
    if (
      error.reason === "no_eligible_worker" &&
      error.workerState !== undefined &&
      error.workerState in NO_WORKER_503_MESSAGE
    ) {
      return NO_WORKER_503_MESSAGE[error.workerState];
    }
    if (error.reason !== undefined) {
      const held =
        refusal != null || error.detail !== undefined
          ? verbSpecificMessage(
              HELD_WORKER_NOT_CONNECTED_503_MESSAGE,
              error.reason,
              action,
            )
          : undefined;
      const offline =
        error.workerState === "not_connected"
          ? (held ??
            verbSpecificMessage(
              WORKER_NOT_CONNECTED_503_MESSAGE,
              error.reason,
              action,
            ))
          : undefined;
      const byVerb =
        offline ??
        verbSpecificMessage(VERB_SPECIFIC_503_MESSAGE, error.reason, action);
      if (byVerb !== undefined) {
        return byVerb;
      }
      if (error.reason in SPECIFIC_503_MESSAGE) {
        return SPECIFIC_503_MESSAGE[error.reason];
      }
    }
  }
  return "dashboard.actionFailed";
}

// The 409s of the release of a held server without its final snapshot. Neither
// is the lifecycle race the state-changed toast names: `invalid_transition`
// says neither a refusal nor session ends hold the server any more (its
// snapshot may have succeeded since, or someone else released it), and
// `transition_conflict` mostly that a stop, a final snapshot or an upload of it
// is still in flight, which the release must not cut short.
const RELEASE_409_MESSAGE: Record<string, TranslationKey> = {
  invalid_transition: "serverDetail.release.error.notHeld",
  transition_conflict: "serverDetail.release.error.inFlight",
};

/** The toast for a failed release without the final snapshot. */
export function releaseErrorMessage(error: unknown): TranslationKey {
  if (
    error instanceof ApiError &&
    error.status === 409 &&
    error.reason !== undefined &&
    error.reason in RELEASE_409_MESSAGE
  ) {
    return RELEASE_409_MESSAGE[error.reason];
  }
  return lifecycleErrorMessage(error);
}

// The 409s only an export answers: an archive its import would refuse.
const EXPORT_409_MESSAGE: Record<string, TranslationKey> = {
  // Its descriptor would pass the 2 MiB the import reads.
  export_metadata_too_large: "serverDetail.exportMetadataTooLarge",
  // It has more schedules than the import re-creates.
  export_too_many_schedules: "serverDetail.exportTooManySchedules",
  // Its zip would pass the import's member or byte cap.
  export_too_many_files: "serverDetail.exportTooManyFiles",
  export_too_large: "serverDetail.exportTooLarge",
};

// The 503s of an export that a start answers too, worded for the export.
const EXPORT_503_MESSAGE: Record<string, TranslationKey> = {
  storage_unavailable: "serverDetail.exportStorageUnavailable",
  // The mint first finishes the steps an interrupted backup restore or plugin
  // change left, as a start does.
  seed_failed: "serverDetail.exportSeedFailed",
  bedrock_port_range_exhausted: "serverDetail.exportNoBedrockPort",
};

/**
 * The toast for a failed header Export, whose grant mint lists the server's
 * files: a store outage there is 503 `storage_unavailable`. That reason is
 * worded for a start above, so the export names itself, as it does for the
 * steps it finishes first (`EXPORT_503_MESSAGE`). The mint also builds
 * the archive's descriptor and counts its files, and an archive the import
 * would refuse is a 409 only an export answers (`EXPORT_409_MESSAGE`). Every
 * other refusal of the mint keeps the shared mapping.
 */
export function exportErrorMessage(error: unknown): TranslationKey {
  if (
    error instanceof ApiError &&
    error.status === 503 &&
    error.reason !== undefined &&
    error.reason in EXPORT_503_MESSAGE
  ) {
    return EXPORT_503_MESSAGE[error.reason];
  }
  if (
    error instanceof ApiError &&
    error.status === 409 &&
    error.reason !== undefined &&
    error.reason in EXPORT_409_MESSAGE
  ) {
    return EXPORT_409_MESSAGE[error.reason];
  }
  return lifecycleErrorMessage(error);
}
