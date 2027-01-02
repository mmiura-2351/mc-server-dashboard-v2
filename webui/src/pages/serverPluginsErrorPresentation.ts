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
import { refusedByProxy } from "./unanswered.ts";

// `file_too_large` (413-only) deliberately uses the 413 fallback below: its
// reason-specific message would be identical, while each remaining reason
// changes the presentation. A 503 maps by its reason here first:
// `lifecycle_lock_lost` and `database_unavailable` to their shared messages,
// `storage_unavailable` to the jar store's, and
// `plugin_cache_store_unavailable`, `upload_busy` and `catalog_unavailable` to
// their own. No plugin or catalog route waits on the server's Worker, so any
// other 503 takes the generic message.
const PLUGIN_REASON_PRESENTATION: Record<string, TranslationKey> = {
  plugin_already_exists: "plugins.error.alreadyExists",
  server_not_stopped: "plugins.error.notStopped",
  server_unsettled: "plugins.error.notStopped",
  server_busy: "plugins.error.busy",
  // A change the stop's Worker still holds the server for.
  server_assigned: "common.serverAssigned",
  // A change on a server whose delete did not finish.
  deletion_incomplete: "common.deletionIncomplete",
  invalid_path: "plugins.error.invalidPath",
  // A file where the content directory should be, or a file, folder or symlink
  // at the name the jar's file takes.
  destination_exists: "plugins.error.inTheWay",
  catalog_upstream_failed: "plugins.error.catalogUpstreamFailed",
  catalog_project_not_found: "plugins.error.catalogNotFound",
  checksum_mismatch: "plugins.error.checksumMismatch",
  // A Paper plugin's jar compiled for a newer Java than the server may run on.
  plugin_java_incompatible: "plugins.error.javaIncompatible",
  unsupported_server_type: "plugins.error.unsupportedServerType",
  invalid_side: "plugins.error.invalidSide",
  invalid_display_name: "plugins.error.invalidDisplayName",
  bedrock_port_range_exhausted: "plugins.error.bedrockPortRangeExhausted",
  bedrock_port_taken: "plugins.error.bedrockPortTaken",
  // Every change first finishes what an interrupted backup restore or plugin
  // change left, as a start does, and could not.
  seed_failed: "plugins.error.seedFailed",
  // Also a 503, but the jar store rather than the server's Worker.
  storage_unavailable: "plugins.error.storageUnavailable",
  // The storage backend has no jar cache at all: no retry can help.
  plugin_cache_store_unavailable: "plugins.error.noCacheStore",
  // Too many plugin and resource-pack uploads at once, not the Worker.
  upload_busy: "plugins.error.uploadBusy",
  // The `.mrpack` download could not resolve the server's loader version.
  catalog_unavailable: "plugins.error.catalogUnavailable",
  // The API's database is down, not the server's Worker.
  database_unavailable: "common.databaseUnavailable",
  // The operation lost the server's lifecycle lock; the Worker is fine.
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
 * installs a catalog's or none ("catalog"), searches the catalog, reads a
 * project or resolves the dependencies ("browse"), or downloads the server's
 * client mods as `mods.zip` or a `.mrpack` ("download").
 */
export type PluginJarOperation =
  "upload" | "toggle" | "catalog" | "browse" | "download";

/**
 * Select the Plugins-tab toast key for a failed operation.
 *
 * `invalid_filename` names the jar's file name: the user can rename an upload,
 * but not a catalog's file.
 *
 * An enable or disable puts the jar's file at a new name, by a move or, when
 * the working set lacks it, a write from the cache, and a side change, an
 * install, a catalog install or an update writes it at its name. A file, folder
 * or symlink at that name that is not a copy of the jar refuses each with
 * `destination_exists`, except that an update which keeps the plugin's file
 * name replaces any file there, as it is the plugin's own jar, and only a
 * folder, or a symlink that stays inside the server's files, refuses it so. A
 * file where the content folder should be refuses each the same way. One
 * message names them all. A symlink at the name an enable or a disable takes
 * that points out of the server's files refuses it with `invalid_path`, which
 * that message names too.
 *
 * The "browse" routes and the client-mods downloads name no installed plugin.
 * They answer 404 `not_found` alike for a server that is gone and for a caller no longer a member of its community (REQUIREMENTS.md
 * Section 6.4), never for a mod.
 *
 * A download answers 503 `seed_failed` while a backup restore or a plugin
 * change owes its steps: unlike a change, it did not try to finish them.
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
  if (
    (operation === "browse" || operation === "download") &&
    error.reason === "not_found"
  ) {
    return "plugins.error.serverNotFound";
  }
  if (operation === "download" && error.reason === "seed_failed") {
    return "plugins.error.downloadStepsOwed";
  }
  if (error.reason !== undefined) {
    const presentation = PLUGIN_REASON_PRESENTATION[error.reason];
    if (presentation !== undefined) {
      return presentation;
    }
  }

  if (refusedByProxy(error.status, error.reason)) {
    return "common.uploadRefusedByProxy";
  }

  switch (error.status) {
    case 413:
      return "plugins.error.tooLarge";
    default:
      return "plugins.error.generic";
  }
}

/**
 * The values a failed operation's message names, from the problem body: for a
 * `plugin_java_incompatible`, the Java the jar needs and the newest Java the
 * server may run on. Undefined for any other error.
 */
export function pluginErrorParams(
  error: unknown,
): Record<string, number> | undefined {
  if (
    !(error instanceof ApiError) ||
    error.reason !== "plugin_java_incompatible"
  ) {
    return undefined;
  }
  const body = error.body as {
    required_java?: unknown;
    server_java?: unknown;
  } | null;
  if (
    typeof body?.required_java !== "number" ||
    typeof body.server_java !== "number"
  ) {
    return undefined;
  }
  return { required: body.required_java, server: body.server_java };
}
