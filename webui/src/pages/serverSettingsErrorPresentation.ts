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

// 422 carries a port reason (port_out_of_range) or the snapshot cadence reason
// (invalid_snapshot_interval), 409 the at-rest gate (server_not_stopped) and
// export the unsettled gate.
const SETTINGS_ERROR_KEY: Record<string, TranslationKey> = {
  server_not_stopped: "serverDetail.error.notStopped",
  server_unsettled: "serverDetail.error.unsettled",
  // A save or delete that waited out the lifecycle lock's acquire budget
  // behind another operation (#876, #3876): refused unapplied, so a retry is
  // the remedy.
  server_busy: "serverDetail.error.serverBusy",
  // A save or export of a server whose delete did not finish (#4813).
  deletion_incomplete: "common.deletionIncomplete",
  // An export whose descriptor the import would refuse (#5025).
  export_metadata_too_large: "serverDetail.exportMetadataTooLarge",
  // An export of more schedules than the import re-creates (#4988).
  export_too_many_schedules: "serverDetail.exportTooManySchedules",
  // An export whose zip the import would refuse for its size (#4988).
  export_too_many_files: "serverDetail.exportTooManyFiles",
  export_too_large: "serverDetail.exportTooLarge",
  // A rename the server-name rule refuses (#3957). The save sends the name
  // only when it changed (#3988), so a server stored with such a name before
  // the rule still saves its other settings.
  invalid_server_name: "serverDetail.error.invalidServerName",
  // A rename onto a name another server of the community holds (#3988).
  server_name_exists: "serverDetail.error.serverNameExists",
  port_taken: "serverDetail.error.portTaken",
  port_out_of_range: "serverDetail.error.portOutOfRange",
  invalid_snapshot_interval: "serverDetail.error.invalidSnapshotInterval",
  retired_config_key: "serverDetail.error.retiredConfigKey",
  invalid_memory_limit: "serverDetail.error.invalidMemoryLimit",
  invalid_cpu_allocation: "serverDetail.error.invalidCpuAllocation",
  // The config-blob guard (issue #94). This editor reads every value as
  // JSON, so all three of its rules describe something a row can carry: a
  // typed `null`, a literal nested past the depth cap, and an oversized paste.
  // An unpaired surrogate escape is refused as a `validation_error` (below).
  config_too_large: "serverDetail.error.configTooLarge",
  config_null_value: "serverDetail.error.configNullValue",
  config_invalid_shape: "serverDetail.error.configInvalidShape",
  // A save whose server.properties rewrite would pass 4 MiB (#5125).
  file_too_large: "serverDetail.error.propertiesTooLarge",
  // A save after which an older Java would read a platform-managed key in
  // server.properties otherwise (#5128).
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
  // A lone surrogate in the config blob (issue #4520).
  if (reason === "validation_error" && refusesConfigLoneSurrogate(body)) {
    return { target: "toast", key: "serverDetail.error.configLoneSurrogate" };
  }
  switch (reason) {
    case "invalid_slug":
      return { target: "slug", key: "serverDetail.settings.slugInvalid" };
    case "slug_taken":
      return { target: "slug", key: "serverDetail.settings.slugTaken" };
    case "server_assigned":
      // A save, delete or export the stop's Worker still holds the server for
      // (#3852, #3998): the cache showed the server released, so the control
      // was not held (#4146). The neutral message of the other tabs (#4003),
      // worded by the refusal the caller knows (#4057).
      return { target: "toast", key: serverAssignedKey(refusal) };
  }
  const key = reason === undefined ? undefined : SETTINGS_ERROR_KEY[reason];
  return { target: "toast", key: key ?? "serverDetail.error.generic" };
}
