/**
 * Backups-tab error presentation contract (WEBUI_SPEC.md 6.7).
 *
 * Create, upload, download, delete, the restore dialog's stop and the two load
 * queries share one reason/status mapping; the caller supplies the fallback
 * for its context. Restore names its own stopped-only precondition.
 *
 * 403 is intentionally absent: `useOnForbidden` owns its capability refresh,
 * and the restore dialog also closes on it, before a caller reaches here.
 */

import { CREDENTIAL_REQUIRED_FOR_BODY } from "../api/client.ts";
import type { TranslationKey } from "../i18n/index.ts";
import { type FinalSnapshotRefusal, serverAssignedKey } from "./serverState.ts";

/**
 * Select the Backups-tab message for a failed operation or load. `fallback` is
 * the generic message for mutations; the load guards pass a load-context one so
 * an unmapped failure still reads as a load failure (#2554). `refusal` is the
 * final-snapshot refusal the server is held for, if any.
 */
export function backupErrorPresentation(
  status: number | undefined,
  reason: string | undefined,
  fallback: TranslationKey = "backups.error.generic",
  refusal: FinalSnapshotRefusal | null = null,
): TranslationKey {
  // Check reason first (most specific).
  switch (reason) {
    case "server_unsettled":
      return "backups.error.unsettled";
    case "server_not_stopped":
      return "backups.error.serverMustBeStopped";
    case "server_assigned":
      // A create or restore the stop's Worker still holds the server for
      // (#3998): the server reads stopped, and waiting for the release is the
      // remedy (#4003). Worded by the refusal the caller knows (#4057, #4146).
      return serverAssignedKey(refusal);
    case "deletion_incomplete":
      // A create or restore on a server whose delete did not finish (#4813).
      return "common.deletionIncomplete";
    case "server_busy":
    case "worker_busy":
      // Two layers, one remedy (issue #2436). `server_busy` is API-side
      // lifecycle-lock contention; `worker_busy` is the Worker refusing a
      // SnapshotTrigger because another mutating command for this server is
      // already in flight — the create was refused without being applied and
      // clears on its own, so the operator's only move for either is to wait.
      // Naming which layer was busy would be internals they cannot act on, the
      // same call the lifecycle surfaces made (lifecycleErrors.ts).
      return "backups.error.serverBusy";
    case "server_properties_unreadable":
      // A running server's backup quiesces the world over RCON, whose
      // credentials are in a server.properties the Worker refuses (issue
      // #3347). A stopped server's backup needs no RCON, so the message says so.
      return "backups.error.serverPropertiesUnreadable";
    case "command_expired":
      // A running server's backup waited on the busy Worker past its budget and
      // was not taken (issues #3305, #4547): a retry is safe.
      return "backups.error.commandExpired";
    case "working_set_too_large":
      // The server's files would make an archive past the 8 GiB backup cap
      // (issue #3859) or of more than 1,000,000 members, files and folders
      // (issue #3932): nothing was written, and a retry fails the same way
      // until the files are smaller, so the generic "try again" would mislead.
      return "backups.error.workingSetTooLarge";
    case "member_name_refused":
      // A running server's backup whose files hold a folder nested deeper
      // than 128 levels or a path longer than 847 bytes, which the host's
      // snapshot cannot save (issue #3342). Nothing was saved, and a retry
      // fails the same way until that folder is gone.
      return "backups.error.memberNameRefused";
    case "invalid_archive":
      return "backups.error.invalidArchive";
    case "platform_managed_path":
      // An uploaded archive whose member lands under the root server.properties
      // path (issue #2869): a verdict about the archive's contents, so the
      // generic toast would hide the one member the user has to remove.
      return "backups.error.platformManagedPath";
    case "reserved_name":
      // A member at the Worker's generation-marker name (issue #3433): like
      // the case above, the user has to find and remove that one entry.
      return "backups.error.reservedName";
    case "worker_unavailable":
      return "backups.error.workerUnavailable";
    case "storage_unavailable":
      // The object store, not the server host, is down (issue #2378). Without
      // this case the 503 below would blame the host for a storage outage.
      return "backups.error.storageUnavailable";
    case "upload_busy":
      // Too many archive uploads at once (issue #3843): nothing was stored and
      // sending it again shortly is the remedy, so the 503 below would blame a
      // server host that is fine.
      return "backups.error.uploadBusy";
    case "database_unavailable":
      // The API's database is down (issue #4010): the 503 below would blame a
      // server host that is fine.
      return "common.databaseUnavailable";
    case "lifecycle_lock_lost":
      // A create, restore, upload or delete that lost the server's lifecycle
      // lock (issue #4498): retrying is the remedy, so the 503 below would
      // blame a server host that is fine.
      return "common.lifecycleLockLost";
    case CREDENTIAL_REQUIRED_FOR_BODY:
      // A 413 for a lapsed session the client's one refresh could not mend;
      // without this case the 413 below would call the archive too large.
      return "login.sessionExpired";
  }

  // Check status (less specific).
  switch (status) {
    case 413:
      return "backups.error.tooLarge";
    case 503:
      return "backups.error.workerUnavailable";
  }

  return fallback;
}

/**
 * Select the problem `detail` a Backups-tab toast shows under its message, or
 * `undefined` for none (issue #3892). An `invalid_archive`'s shows: it names
 * the member or the header limit refused (issues #3586, #3810), which the
 * message cannot. So does a restore's `backup_unreadable` that carries one: it
 * says the backup's server.properties is past 4 MiB (issue #5065), or would be
 * once this server's platform keys are written to it (issue #5115). It is the
 * API's own English text, shown as it is.
 */
export function backupErrorDetail(
  reason: string | undefined,
  detail: string | undefined,
): string | undefined {
  return (reason === "invalid_archive" || reason === "backup_unreadable") &&
    detail !== ""
    ? detail
    : undefined;
}

/**
 * Select the restore dialog's message. A 409 `server_not_stopped` means the
 * state changed mid-flight, so it names restoring rather than the generic
 * stopped-only operation. A 409 `backup_unreadable` (#2374) means the backup's
 * archive cannot be read back, so no retry or override will restore it. One
 * with a `detail` (#5065, #5115) was read, and holds a server.properties past
 * 4 MiB, or one this server's platform keys would take past it: its message
 * blames no storage, and the detail under it says why. A 503
 * `seed_failed` or `plugin_reconcile_incomplete` (#3269), `publish_incomplete`
 * (#3564), or `restore_incomplete` (#3927), means the backup WAS published and
 * only a follow-up step failed or was skipped, so retrying the restore heals
 * it. So do a 503 `bedrock_port_range_exhausted` and a 409 `bedrock_port_taken`
 * (#4823): the restored Geyser found no Bedrock port, and the plugin step was
 * rolled back. A 503 `publish_unknown` (#3564) means the store could not
 * confirm whether it was published, so it only may have been. A 500
 * `working_set_corrupt` (#4547) means the backup's world is damaged: it was not
 * restored, the API marked it quarantined, and only the forced restore takes it.
 */
export function backupRestoreErrorPresentation(
  status: number | undefined,
  reason: string | undefined,
  detail?: string,
): TranslationKey {
  if (reason === "server_not_stopped") {
    return "backups.error.notStopped";
  }
  if (reason === "backup_unreadable") {
    return backupErrorDetail(reason, detail) === undefined
      ? "backups.error.unreadable"
      : "backups.error.unrestorable";
  }
  if (
    reason === "seed_failed" ||
    reason === "plugin_reconcile_incomplete" ||
    reason === "publish_incomplete" ||
    reason === "restore_incomplete" ||
    reason === "bedrock_port_range_exhausted" ||
    reason === "bedrock_port_taken"
  ) {
    return "backups.error.restoreIncomplete";
  }
  if (reason === "publish_unknown") {
    return "backups.error.restoreOutcomeUnknown";
  }
  if (reason === "working_set_corrupt") {
    return "backups.error.restoreCorrupt";
  }
  return backupErrorPresentation(status, reason);
}
