/**
 * Server-detail Settings error presentation contract (WEBUI_SPEC.md 6.9).
 *
 * The settings save, the danger-zone delete and the danger-zone export share
 * one handler. A join-address refusal lands inline on the slug field; every
 * other failure is a toast.
 *
 * 403 is intentionally absent: `useOnForbidden` owns its capability refresh
 * before the handler reaches this mapper.
 */

import { refusesConfigLoneSurrogate } from "../api/validationErrors.ts";
import type { TranslationKey } from "../i18n/index.ts";
import { type FinalSnapshotRefusal, serverAssignedKey } from "./serverState.ts";

export interface SettingsErrorPresentation {
  target: "slug" | "toast";
  key: TranslationKey;
}

const SETTINGS_ERROR_KEY: Record<string, TranslationKey> = {
  // A save that started from a config someone else has changed since.
  config_changed: "serverDetail.error.configChanged",
  server_not_stopped: "serverDetail.error.notStopped",
  server_unsettled: "serverDetail.error.unsettled",
  // A save or delete that waited out the lifecycle lock's acquire budget behind
  // another operation: refused unapplied, so a retry is the remedy.
  server_busy: "serverDetail.error.serverBusy",
  // A save or export of a server whose delete did not finish.
  deletion_incomplete: "common.deletionIncomplete",
  // An export whose descriptor the import would refuse.
  export_metadata_too_large: "serverDetail.exportMetadataTooLarge",
  // An export of more schedules than the import re-creates.
  export_too_many_schedules: "serverDetail.exportTooManySchedules",
  // An export whose zip the import would refuse for its size.
  export_too_many_files: "serverDetail.exportTooManyFiles",
  export_too_large: "serverDetail.exportTooLarge",
  // A rename the server-name rule refuses. The save sends the name only when it
  // changed, so a server stored with such a name still saves its other
  // settings.
  invalid_server_name: "serverDetail.error.invalidServerName",
  // A rename onto a name another server of the community holds.
  server_name_exists: "serverDetail.error.serverNameExists",
  // A save that did not reach the server's files: they could not be written, or
  // it first had to finish an interrupted restore or plugin change and could not.
  seed_failed: "serverDetail.error.seedFailed",
  bedrock_port_range_exhausted: "serverDetail.error.noBedrockPort",
  port_taken: "serverDetail.error.portTaken",
  port_out_of_range: "serverDetail.error.portOutOfRange",
  invalid_snapshot_interval: "serverDetail.error.invalidSnapshotInterval",
  retired_config_key: "serverDetail.error.retiredConfigKey",
  invalid_memory_limit: "serverDetail.error.invalidMemoryLimit",
  invalid_cpu_allocation: "serverDetail.error.invalidCpuAllocation",
  // The config-blob guard. A row whose key the API takes as a number, such as
  // `snapshot_interval_seconds`, is read as JSON, so it can carry a `null` or a
  // literal nested past the depth cap; any row can be an oversized paste. A
  // lone surrogate is refused as a `validation_error` (below).
  config_too_large: "serverDetail.error.configTooLarge",
  config_null_value: "serverDetail.error.configNullValue",
  config_invalid_shape: "serverDetail.error.configInvalidShape",
  // A save whose server.properties rewrite would pass 4 MiB.
  file_too_large: "serverDetail.error.propertiesTooLarge",
  // A save after which a Java the server may run on would read a
  // platform-managed key in server.properties otherwise.
  platform_managed_key: "serverDetail.error.platformManagedKey",
};

/**
 * Select where and how the Settings tab shows a failed save/delete/export.
 * `refusal` is the final-snapshot refusal the server is held for, if any, and
 * `body` the problem body.
 */
export function serverSettingsErrorPresentation(
  reason: string | undefined,
  refusal: FinalSnapshotRefusal | null = null,
  body: unknown = undefined,
): SettingsErrorPresentation {
  // A lone surrogate in the config blob.
  if (reason === "validation_error" && refusesConfigLoneSurrogate(body)) {
    return { target: "toast", key: "serverDetail.error.configLoneSurrogate" };
  }
  switch (reason) {
    case "invalid_slug":
      return { target: "slug", key: "serverDetail.settings.slugInvalid" };
    case "slug_taken":
      return { target: "slug", key: "serverDetail.settings.slugTaken" };
    case "server_assigned":
      // A save, delete or export the stop's Worker still holds the server for:
      // the cache showed the server released, so the control was not held.
      return { target: "toast", key: serverAssignedKey(refusal) };
  }
  const key = reason === undefined ? undefined : SETTINGS_ERROR_KEY[reason];
  return { target: "toast", key: key ?? "serverDetail.error.generic" };
}
