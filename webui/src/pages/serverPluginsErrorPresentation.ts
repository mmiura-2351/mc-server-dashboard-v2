/**
 * Plugins-tab error presentation contract.
 *
 * Plugin and catalog operations share one toast handler, but their reason set
 * and loader-aware nouns are specific to this feature. The caller applies the
 * noun after this pure mapper selects the translation key.
 *
 * 403 is intentionally absent because `useOnForbidden` owns its session and
 * permission-refresh side effect before a caller reaches this mapper.
 */

import { ApiError, CREDENTIAL_REQUIRED_FOR_BODY } from "../api/client.ts";
import type { TranslationKey } from "../i18n/index.ts";

// `file_too_large` (413-only) deliberately uses the 413 fallback below: its
// reason-specific message would be identical, while each remaining reason
// changes the presentation. A 503 maps by its reason here first:
// `lifecycle_lock_lost` and `database_unavailable` to their shared messages,
// `storage_unavailable` to the jar store's, and `upload_busy` and
// `catalog_unavailable` to their own. Any other 503, `worker_unavailable`
// included, takes the Worker fallback below; no plugin or catalog route sends
// that reason (#4498).
const PLUGIN_REASON_PRESENTATION: Record<string, TranslationKey> = {
  plugin_already_exists: "plugins.error.alreadyExists",
  server_not_stopped: "plugins.error.notStopped",
  server_unsettled: "plugins.error.unsettled",
  server_busy: "plugins.error.busy",
  // A change the stop's Worker still holds the server for (#3998, #4003).
  server_assigned: "common.serverAssigned",
  // A change on a server whose delete did not finish (#4813).
  deletion_incomplete: "common.deletionIncomplete",
  invalid_path: "plugins.error.invalidPath",
  // A file where the content directory should be (#4233), or a file, folder
  // or symlink at the name the jar's file takes (#4680, #4684).
  destination_exists: "plugins.error.inTheWay",
  catalog_upstream_failed: "plugins.error.catalogUpstreamFailed",
  catalog_project_not_found: "plugins.error.catalogNotFound",
  checksum_mismatch: "plugins.error.checksumMismatch",
  unsupported_server_type: "plugins.error.unsupportedServerType",
  invalid_side: "plugins.error.invalidSide",
  invalid_display_name: "plugins.error.invalidDisplayName",
  bedrock_port_range_exhausted: "plugins.error.bedrockPortRangeExhausted",
  bedrock_port_taken: "plugins.error.bedrockPortTaken",
  // Also a 503, but the jar store rather than the server's Worker: the status
  // fallback below would blame an agent that is fine.
  storage_unavailable: "plugins.error.storageUnavailable",
  // Too many plugin and resource-pack uploads at once (#3917), for the same
  // reason.
  upload_busy: "plugins.error.uploadBusy",
  // The `.mrpack` download could not resolve the server's loader version
  // (#4990), for the same reason.
  catalog_unavailable: "plugins.error.catalogUnavailable",
  // The API's database is down (issue #4010), for the same reason.
  database_unavailable: "common.databaseUnavailable",
  // The operation lost the server's lifecycle lock (issue #4498), for the
  // same reason.
  lifecycle_lock_lost: "common.lifecycleLockLost",
  not_found: "plugins.error.notFound",
  plugin_jar_missing: "plugins.error.jarMissing",
  // A 413 for a lapsed session the client's one refresh could not mend, not a
  // jar over the cap.
  [CREDENTIAL_REQUIRED_FOR_BODY]: "login.sessionExpired",
};

/**
 * What the failed operation does with a jar: installs the user's own file
 * ("upload"), moves an installed one by an enable or disable ("toggle"),
 * installs a catalog's or none ("catalog"), or downloads the server's client
 * mods as `mods.zip` or a `.mrpack` ("download").
 */
export type PluginJarOperation = "upload" | "toggle" | "catalog" | "download";

/**
 * Select the Plugins-tab toast key for a failed operation.
 *
 * `invalid_filename` names the jar's file name (#3988): the user can rename an
 * upload, but not a catalog's file.
 *
 * An enable or disable puts the jar's file at a new name, by a move or, when
 * the working set lacks it, a write from the cache (#4419), and a side change,
 * an install, a catalog install or an update writes it at its name. A file,
 * folder or symlink at that name that is not a copy of the jar refuses each
 * with `destination_exists` (#4680, #4684), except that an update which keeps
 * the plugin's file name replaces any file there, as it is the plugin's own
 * jar, and only a folder, or a symlink that stays inside the server's files,
 * refuses it so (#4679). A file where the content folder should be refuses
 * each the same way. One message names them all. A symlink at the name an enable
 * or a disable takes that points out of the server's files refuses it with
 * `invalid_path` (#4680), which that message names too.
 *
 * The client-mods downloads answer 404 `not_found` alike for a server that is
 * gone and for a caller no longer a member of its community (REQUIREMENTS.md
 * Section 6.4), never for a mod (#5102).
 */
export function pluginErrorPresentation(
  error: unknown,
  operation: PluginJarOperation,
): TranslationKey {
  if (!(error instanceof ApiError)) {
    return "plugins.error.generic";
  }

  if (error.reason === "invalid_filename") {
    return operation === "upload"
      ? "plugins.error.invalidFilename"
      : "plugins.error.catalogInvalidFilename";
  }
  if (operation === "toggle" && error.reason === "invalid_path") {
    return "plugins.error.inTheWay";
  }
  if (operation === "download" && error.reason === "not_found") {
    return "plugins.error.serverNotFound";
  }
  if (error.reason !== undefined) {
    const presentation = PLUGIN_REASON_PRESENTATION[error.reason];
    if (presentation !== undefined) {
      return presentation;
    }
  }

  switch (error.status) {
    case 413:
      return "plugins.error.tooLarge";
    case 503:
      return "plugins.error.workerUnavailable";
    default:
      return "plugins.error.generic";
  }
}
