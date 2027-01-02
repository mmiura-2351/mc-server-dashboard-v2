// @vitest-environment node
// DOM-free contract test: the Plugins tab renders the selected key with its noun.
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import { pluginErrorPresentation } from "./serverPluginsErrorPresentation.ts";

describe("pluginErrorPresentation", () => {
  it.each([
    [
      "maps plugin_already_exists",
      new ApiError(409, { reason: "plugin_already_exists" }),
      "plugins.error.alreadyExists",
    ],
    [
      "maps server_not_stopped",
      new ApiError(409, { reason: "server_not_stopped" }),
      "plugins.error.notStopped",
    ],
    [
      // A running or crashed server answers this too, so it asks for the stop.
      "maps server_unsettled to the stop it needs (#5768)",
      new ApiError(409, { reason: "server_unsettled" }),
      "plugins.error.notStopped",
    ],
    [
      "maps server_busy",
      new ApiError(409, { reason: "server_busy" }),
      "plugins.error.busy",
    ],
    [
      // A change the stop's Worker still holds the server for.
      "maps server_assigned",
      new ApiError(409, { reason: "server_assigned" }),
      "common.serverAssigned",
    ],
    [
      "maps invalid_path",
      new ApiError(422, { reason: "invalid_path" }),
      "plugins.error.invalidPath",
    ],
    [
      // A file where the content folder should be, or anything that is not the
      // jar at the name its file takes.
      "maps destination_exists",
      new ApiError(409, { reason: "destination_exists" }),
      "plugins.error.inTheWay",
    ],
    [
      "maps catalog_upstream_failed",
      new ApiError(502, { reason: "catalog_upstream_failed" }),
      "plugins.error.catalogUpstreamFailed",
    ],
    [
      "maps catalog_project_not_found",
      new ApiError(404, { reason: "catalog_project_not_found" }),
      "plugins.error.catalogNotFound",
    ],
    [
      "maps checksum_mismatch",
      new ApiError(502, { reason: "checksum_mismatch" }),
      "plugins.error.checksumMismatch",
    ],
    [
      "maps unsupported_server_type",
      new ApiError(422, { reason: "unsupported_server_type" }),
      "plugins.error.unsupportedServerType",
    ],
    [
      "maps invalid_side",
      new ApiError(422, { reason: "invalid_side" }),
      "plugins.error.invalidSide",
    ],
    [
      "maps invalid_display_name",
      new ApiError(422, { reason: "invalid_display_name" }),
      "plugins.error.invalidDisplayName",
    ],
    [
      "maps bedrock_port_range_exhausted",
      new ApiError(503, { reason: "bedrock_port_range_exhausted" }),
      "plugins.error.bedrockPortRangeExhausted",
    ],
    [
      "maps seed_failed",
      new ApiError(503, { reason: "seed_failed" }),
      "plugins.error.seedFailed",
    ],
    [
      // A 503 that blames no server agent.
      "maps upload_busy",
      new ApiError(503, { reason: "upload_busy" }),
      "plugins.error.uploadBusy",
    ],
    [
      "maps bedrock_port_taken",
      new ApiError(409, { reason: "bedrock_port_taken" }),
      "plugins.error.bedrockPortTaken",
    ],
    [
      "maps not_found",
      new ApiError(404, { reason: "not_found" }),
      "plugins.error.notFound",
    ],
    [
      "maps plugin_jar_missing apart from other conflicts",
      new ApiError(409, { reason: "plugin_jar_missing" }),
      "plugins.error.jarMissing",
    ],
    [
      "maps file_too_large by status",
      new ApiError(413, { reason: "file_too_large" }),
      "plugins.error.tooLarge",
    ],
    [
      "tells a proxy's cap on an upload apart (#5758)",
      new ApiError(413, undefined),
      "common.uploadRefusedByProxy",
    ],
    [
      "maps a jar refused for want of a credential to the lapsed session",
      new ApiError(413, { reason: "credential_required_for_body" }),
      "login.sessionExpired",
    ],
    [
      "maps storage_unavailable apart from the unavailable worker",
      new ApiError(503, { reason: "storage_unavailable" }),
      "plugins.error.storageUnavailable",
    ],
    [
      "maps database_unavailable apart from the unavailable worker (#4010)",
      new ApiError(503, { reason: "database_unavailable" }),
      "common.databaseUnavailable",
    ],
    [
      "maps lifecycle_lock_lost apart from the unavailable worker (#4498)",
      new ApiError(503, { reason: "lifecycle_lock_lost" }),
      "common.lifecycleLockLost",
    ],
    [
      "names the missing jar cache of a storage backend without one (#5730)",
      new ApiError(503, { reason: "plugin_cache_store_unavailable" }),
      "plugins.error.noCacheStore",
    ],
    [
      "blames no cause for a 503 it does not know (#5730)",
      new ApiError(503, {}),
      "plugins.error.generic",
    ],
    [
      "falls back for an unknown reason",
      new ApiError(409, { reason: "unknown_reason" }),
      "plugins.error.generic",
    ],
    [
      "falls back for a non-API error",
      new Error("boom"),
      "plugins.error.generic",
    ],
  ])("%s", (_name, error, expected) => {
    expect(pluginErrorPresentation(error, "catalog")).toBe(expected);
  });

  // A change tried to finish the owed steps and failed; a download tried
  // nothing.
  it.each([
    ["catalog", "plugins.error.seedFailed"],
    ["download", "plugins.error.downloadStepsOwed"],
  ] as const)("maps seed_failed from a %s", (operation, expected) => {
    expect(
      pluginErrorPresentation(
        new ApiError(503, { reason: "seed_failed" }),
        operation,
      ),
    ).toBe(expected);
  });

  // The jar's file name: the user can rename an upload, but not a catalog's
  // file.
  it.each([
    ["upload", "plugins.error.invalidFilename"],
    ["catalog", "plugins.error.catalogInvalidFilename"],
  ] as const)("maps invalid_filename from a %s", (jarSource, expected) => {
    expect(
      pluginErrorPresentation(
        new ApiError(422, { reason: "invalid_filename" }),
        jarSource,
      ),
    ).toBe(expected);
  });
});
