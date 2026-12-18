/**
 * Server-create wizard error presentation contract (WEBUI_SPEC.md 6.3).
 *
 * The new-server, Import ZIP and Modpack tabs post to sibling routes and share
 * the create reasons, but not their fields: the new-server form has a name and
 * (in relay mode) a slug field, the import and modpack forms only a name. So a
 * presentation names where the message lands as well as which message it is,
 * and each tab only ever receives a target it can display.
 *
 * A structural `validation_error` on `name` (or, on the new-server tab, on
 * `game_port`) is worded by its validator type (`fieldErrorsFromValidation`,
 * #4532, #4544), not by a reason this mapper knows, so the component surfaces
 * it before asking this mapper (`surfaceFieldValidationError`). The page has
 * no 403 glue: `server:create` gates the whole page.
 */

import { ApiError, CREDENTIAL_REQUIRED_FOR_BODY } from "../api/client.ts";
import {
  fieldErrorsFromValidation,
  refusesConfigLoneSurrogate,
} from "../api/validationErrors.ts";
import type { TranslationKey } from "../i18n/index.ts";

export interface CreateErrorPresentation {
  target: "name" | "slug" | "toast";
  key: TranslationKey;
}

export interface ImportErrorPresentation {
  target: "name" | "toast";
  key: TranslationKey;
}

export interface ModpackErrorPresentation {
  target: "name" | "toast";
  key: TranslationKey;
  /** The values the message names, such as the pack's loaders. */
  params?: Record<string, string>;
}

// Create-path problem reasons that map to a specific inline/toast message;
// any other reason falls back to the generic toast.
const CREATE_ERROR_KEY: Record<string, TranslationKey> = {
  port_taken: "serverCreate.error.port_taken",
  port_out_of_range: "serverCreate.error.port_out_of_range",
  server_name_exists: "serverCreate.error.server_name_exists",
  invalid_server_name: "serverCreate.error.invalid_server_name",
  unknown_version: "serverCreate.error.unknown_version",
  invalid_memory_limit: "serverCreate.error.invalid_memory_limit",
  invalid_cpu_allocation: "serverCreate.error.invalid_cpu_allocation",
  invalid_slug: "serverCreate.error.invalid_slug",
  slug_taken: "serverCreate.error.slug_taken",
  // The config-blob guard (issue #94) as far as this wizard can trip it. The
  // POST carries a flat object of raw override strings plus the two
  // range-checked numbers, so only the size ceiling is reachable from here;
  // `config_null_value` and `config_invalid_shape` need a JSON-typed value,
  // which only the Settings tab's editor produces, so arms for those two would
  // be dead. A lone surrogate is refused as a `validation_error` (below).
  config_too_large: "serverCreate.error.config_too_large",
  // The row committed but its creation did not finish (issue #4068): the
  // server exists and cannot start, so a retry would meet its name.
  seed_failed: "serverCreate.error.seed_failed",
  // The generic toast's "try again" does not help these, or only later (issue
  // #4544).
  port_range_exhausted: "serverCreate.error.port_range_exhausted",
  retired_config_key: "serverCreate.error.retired_config_key",
  catalog_unavailable: "serverCreate.error.catalog_unavailable",
  // A snapshot-interval override, refused on create as on update (issue
  // #4940). This form sends every override as a string, which the rule never
  // accepts, so the message points to the Settings tab, which sends a number.
  invalid_snapshot_interval: "serverCreate.error.invalid_snapshot_interval",
};

// Mapped reasons answered inline against the field the user typed;
// every other mapped reason is a toast.
const CREATE_ERROR_FIELD: Record<string, "name" | "slug"> = {
  invalid_server_name: "name",
  invalid_slug: "slug",
  slug_taken: "slug",
};

// Import-only reasons, consulted before the shared create reasons.
const IMPORT_ERROR_KEY: Record<string, TranslationKey> = {
  invalid_export_metadata: "serverCreate.import.error.invalid_export_metadata",
  // The archive's descriptor and the request's server_type/mc_version disagree,
  // or it is neither a server folder nor a world (issue #4988). Refused before
  // the row is created.
  descriptor_present: "serverCreate.import.error.descriptor_present",
  missing_server_type: "serverCreate.import.error.missing_server_type",
  missing_mc_version: "serverCreate.import.error.missing_mc_version",
  // A version the catalog does not offer, which a detected one can be with
  // nothing picked, so the create tab's text does not fit (issue #4988).
  unknown_version: "serverCreate.import.error.unknown_version",
  unrecognized_archive_layout:
    "serverCreate.import.error.unrecognized_archive_layout",
  // A body the zip reader cannot read: not a zip, truncated, or a damaged or
  // encrypted member (issue #3769), or a member whose name carries a control
  // character no server file may carry (issue #4008), or a member below another
  // one that is a file (issue #4255). Refused before the row is created.
  invalid_archive: "serverCreate.import.error.invalid_archive",
  // An archive member stored under the root server.properties path, refused
  // before the row is created (issue #2869): publishing it would stand a
  // directory where the platform keeps a file. Import gets its own string
  // rather than the Backups upload's because the two archives can be tripped
  // by different things — a tar can carry a real server.properties directory
  // member, a zip cannot (`_zip_entries` skips directory entries), so here the
  // offending entry is always a file the operator can find and delete.
  platform_managed_path: "serverCreate.import.error.platform_managed_path",
  // A member at the Worker's generation-marker name, refused before the row is
  // created (issue #3433).
  reserved_name: "serverCreate.import.error.reserved_name",
  // A member the member-name rule refuses, before the row is created (issue
  // #3973): one the Worker could not snapshot or no backend can hold.
  path_too_deep: "serverCreate.import.error.path_too_deep",
  name_too_long: "serverCreate.import.error.name_too_long",
  path_too_long: "serverCreate.import.error.path_too_long",
  // Reachable from import (issue #3022: the join address is auto-assigned, and
  // a racer can take it between the assignment and the commit that inserts the
  // row). It asks for a retry rather than pointing at a field the operator
  // never filled in: the next attempt draws a fresh address.
  slug_taken: "serverCreate.import.error.slug_taken",
  // Too many archive uploads being checked at once (issue #3912): refused before
  // the row is created, and sending it again shortly is the remedy. Without this
  // arm the 503 would fall to the generic toast.
  upload_busy: "serverCreate.import.error.upload_busy",
  // The row committed but the import did not finish (issue #4068): its
  // archive's publish failed, leaving it unable to start, or only its plugin
  // rows did. Its own string, since the remedy is to import again.
  seed_failed: "serverCreate.import.error.seed_failed",
};

// Modpack-only reasons (issue #4987), consulted before the shared create
// reasons. Every one but `seed_failed` comes before the server row, so it
// created nothing. The pack's paths come from its index as well as from its
// archive members, so the path reasons get the pack's own wording.
const MODPACK_ERROR_KEY: Record<string, TranslationKey> = {
  upload_busy: "serverCreate.import.error.upload_busy",
  file_too_large: "serverCreate.modpack.error.file_too_large",
  modpack_too_large: "serverCreate.modpack.error.modpack_too_large",
  invalid_archive: "serverCreate.modpack.error.invalid_archive",
  invalid_modpack_index: "serverCreate.modpack.error.invalid_modpack_index",
  // The create's message names "this type", which the pack chose.
  unknown_version: "serverCreate.modpack.error.unknown_version",
  invalid_path: "serverCreate.modpack.error.invalid_path",
  platform_managed_path: "serverCreate.modpack.error.platform_managed_path",
  reserved_name: "serverCreate.modpack.error.reserved_name",
  path_too_deep: "serverCreate.modpack.error.path_too_deep",
  name_too_long: "serverCreate.modpack.error.name_too_long",
  path_too_long: "serverCreate.modpack.error.path_too_long",
  invalid_filename: "serverCreate.modpack.error.invalid_filename",
  checksum_mismatch: "serverCreate.modpack.error.checksum_mismatch",
  catalog_upstream_failed: "serverCreate.modpack.error.catalog_upstream_failed",
  catalog_project_not_found:
    "serverCreate.modpack.error.catalog_project_not_found",
  storage_unavailable: "serverCreate.modpack.error.storage_unavailable",
  plugin_cache_store_unavailable:
    "serverCreate.modpack.error.plugin_cache_store_unavailable",
  // The creation assigns the port and the join address itself, as the import
  // does (issue #3022), so a racer taking either asks for a plain retry.
  port_taken: "serverCreate.modpack.error.address_taken",
  slug_taken: "serverCreate.modpack.error.address_taken",
  slug_exhausted: "serverCreate.modpack.error.slug_exhausted",
  seed_failed: "serverCreate.modpack.error.seed_failed",
};

// A create or import 503 `seed_failed` names the server it created (issue
// #4068), unless a delete removed it before its creation finished, which
// leaves nothing to open or delete (issue #4416).
function seedFailedOnDeletedServer(
  reason: string | undefined,
  body: unknown,
): boolean {
  return (
    reason === "seed_failed" &&
    typeof (body as { server_id?: unknown } | null | undefined)?.server_id !==
      "string"
  );
}

/**
 * Select where and how the new-server tab shows a failed create. `body` is the
 * problem body.
 */
export function serverCreateErrorPresentation(
  reason: string | undefined,
  body: unknown = undefined,
): CreateErrorPresentation {
  // A lone surrogate in an override (issue #4520).
  if (reason === "validation_error" && refusesConfigLoneSurrogate(body)) {
    return { target: "toast", key: "serverCreate.error.config_lone_surrogate" };
  }
  if (seedFailedOnDeletedServer(reason, body)) {
    return { target: "toast", key: "serverCreate.error.seed_failed_deleted" };
  }
  const key = reason === undefined ? undefined : CREATE_ERROR_KEY[reason];
  if (reason === undefined || key === undefined) {
    return { target: "toast", key: "serverCreate.genericError" };
  }
  return { target: CREATE_ERROR_FIELD[reason] ?? "toast", key };
}

/**
 * Select where and how the Import ZIP tab shows a failed import. `body` is the
 * problem body.
 */
export function serverImportErrorPresentation(
  status: number | undefined,
  reason: string | undefined,
  body: unknown = undefined,
): ImportErrorPresentation {
  // A 413 for a lapsed session the client's one refresh could not mend, not an
  // archive over the cap.
  if (reason === CREDENTIAL_REQUIRED_FOR_BODY) {
    return { target: "toast", key: "login.sessionExpired" };
  }
  if (status === 413) {
    return { target: "toast", key: "serverCreate.import.tooLarge" };
  }
  if (seedFailedOnDeletedServer(reason, body)) {
    return {
      target: "toast",
      key: "serverCreate.import.error.seed_failed_deleted",
    };
  }
  const importKey = reason === undefined ? undefined : IMPORT_ERROR_KEY[reason];
  if (importKey !== undefined) {
    return { target: "toast", key: importKey };
  }
  // The import tab has no slug field, so a reason the create path reports
  // inline against that field is shown as a toast instead. A reason with
  // nowhere to land used to be swallowed, which showed the operator nothing at
  // all (issue #3022). Only `invalid_slug` takes this route today, and import
  // cannot trigger it (it sends no explicit slug).
  const { target, key } = serverCreateErrorPresentation(reason);
  return { target: target === "name" ? "name" : "toast", key };
}

// The most characters of a pack-supplied value a message quotes: a crafted
// pack names any number of loaders, of any length, and a host of any length.
const MAX_QUOTED_LENGTH = 100;

function quoted(value: string): string {
  const chars = Array.from(value);
  return chars.length <= MAX_QUOTED_LENGTH
    ? value
    : `${chars.slice(0, MAX_QUOTED_LENGTH).join("")}…`;
}

/**
 * Select where and how the Modpack tab shows a failed creation (issue #4987).
 * `status` is undefined when the request got no HTTP answer at all; `body` is
 * the problem body; `bodySent` is false for an upload no progress event
 * reported as whole.
 */
export function serverModpackErrorPresentation(
  status: number | undefined,
  reason: string | undefined,
  body: unknown = undefined,
  bodySent = true,
): ModpackErrorPresentation {
  if (reason === CREDENTIAL_REQUIRED_FOR_BODY) {
    return { target: "toast", key: "login.sessionExpired" };
  }
  // No answer from the API (decision D2 of issue #4987): the request failed
  // in transit (no status, or 0 for an upload), or a proxy answered with an
  // error page of its own, such as the tunnel's 524 once 125 seconds pass.
  // The API runs a creation to its end when the connection is lost, so the
  // server may still appear. An upload cut short says so instead, and still
  // points to the server list: the browser re-sends a request whose reused
  // connection drops, so the API may hold the whole pack after all.
  if (
    status === undefined ||
    status === 0 ||
    (reason === undefined && status >= 500)
  ) {
    return {
      target: "toast",
      key: bodySent
        ? "serverCreate.modpack.error.noAnswer"
        : "serverCreate.modpack.error.uploadFailed",
    };
  }
  // A 413 with no problem body is a proxy's cap on the upload, which the
  // catalog door does not meet.
  if (status === 413 && reason === undefined) {
    return {
      target: "toast",
      key: "serverCreate.modpack.error.uploadTooLarge",
    };
  }
  if (reason === "unsupported_modpack_loader") {
    const loaders = (body as { loaders?: unknown } | null | undefined)?.loaders;
    const named = Array.isArray(loaders)
      ? loaders.filter((l): l is string => typeof l === "string")
      : [];
    return named.length === 0
      ? {
          target: "toast",
          key: "serverCreate.modpack.error.unsupported_modpack_loader_none",
        }
      : {
          target: "toast",
          key: "serverCreate.modpack.error.unsupported_modpack_loader",
          params: { loaders: quoted(named.join(", ")) },
        };
  }
  if (reason === "modpack_host_not_allowed") {
    const host = (body as { host?: unknown } | null | undefined)?.host;
    return typeof host === "string" && host !== ""
      ? {
          target: "toast",
          key: "serverCreate.modpack.error.modpack_host_not_allowed",
          params: { host: quoted(host) },
        }
      : {
          target: "toast",
          key: "serverCreate.modpack.error.modpack_host_not_allowed_unnamed",
        };
  }
  if (seedFailedOnDeletedServer(reason, body)) {
    return { target: "toast", key: "serverCreate.error.seed_failed_deleted" };
  }
  const modpackKey =
    reason === undefined ? undefined : MODPACK_ERROR_KEY[reason];
  if (modpackKey !== undefined) {
    return { target: "toast", key: modpackKey };
  }
  // The shared create reasons; the modpack form has no slug field.
  const { target, key } = serverCreateErrorPresentation(reason);
  return { target: target === "name" ? "name" : "toast", key };
}

/**
 * The server a create, import or modpack creation made but did not finish
 * (503 `seed_failed`, issue #4068). The wizard opens it after the toast: its
 * page says what is left, and Settings offers Delete. A server deleted
 * meanwhile is not named, so the wizard stays (issue #4416).
 */
export function incompleteServerId(err: unknown): string | undefined {
  return err instanceof ApiError && err.reason === "seed_failed"
    ? err.serverId
    : undefined;
}

/**
 * Put a structural validation_error on `name`, or on `game_port` where the
 * form has a port field (issue #4544), inline against that field, worded by
 * its validator type. Returns whether it was handled.
 */
export function surfaceFieldValidationError(
  err: unknown,
  setNameError: (m: string) => void,
  setPortError?: (m: string) => void,
): boolean {
  if (!(err instanceof ApiError) || err.reason !== "validation_error") {
    return false;
  }
  const fields = fieldErrorsFromValidation(
    err.body,
    setPortError === undefined ? ["name"] : ["name", "game_port"],
  );
  if (fields === null) {
    return false;
  }
  if (fields.name !== undefined) {
    setNameError(fields.name);
  }
  if (fields.game_port !== undefined) {
    setPortError?.(fields.game_port);
  }
  return true;
}
