// @vitest-environment node
// DOM-free contract test: the create wizard routes each presentation to the
// field or toast it names.
import { describe, expect, it } from "vitest";
import {
  serverCreateErrorPresentation,
  serverImportErrorPresentation,
  serverModpackErrorPresentation,
} from "./serverCreateErrorPresentation.ts";

describe("serverCreateErrorPresentation", () => {
  // Each reason names the one thing to change. This wizard's flat string
  // overrides can trip only one config-blob rule, `config_too_large`.
  it.each([
    ["port_taken", "serverCreate.error.port_taken"],
    ["port_out_of_range", "serverCreate.error.port_out_of_range"],
    ["server_name_exists", "serverCreate.error.server_name_exists"],
    ["unknown_version", "serverCreate.error.unknown_version"],
    ["invalid_memory_limit", "serverCreate.error.invalid_memory_limit"],
    ["invalid_cpu_allocation", "serverCreate.error.invalid_cpu_allocation"],
    ["config_too_large", "serverCreate.error.config_too_large"],
    // A retry does not help these three, or helps only later.
    ["port_range_exhausted", "serverCreate.error.port_range_exhausted"],
    ["retired_config_key", "serverCreate.error.retired_config_key"],
    ["catalog_unavailable", "serverCreate.error.catalog_unavailable"],
    // The form sends every override as a string, which the snapshot interval
    // rule never accepts.
    [
      "invalid_snapshot_interval",
      "serverCreate.error.invalid_snapshot_interval",
    ],
  ] as const)("toasts %s with its specific message", (reason, key) => {
    expect(serverCreateErrorPresentation(reason)).toEqual({
      target: "toast",
      key,
    });
  });

  // A reason about a value the user typed lands on that field.
  it.each([
    ["invalid_server_name", "name", "serverCreate.error.invalid_server_name"],
    ["invalid_slug", "slug", "serverCreate.error.invalid_slug"],
    ["slug_taken", "slug", "serverCreate.error.slug_taken"],
  ] as const)("puts %s inline on the %s field", (reason, target, key) => {
    expect(serverCreateErrorPresentation(reason)).toEqual({ target, key });
  });

  // The API refuses a lone surrogate in any request string as a
  // validation_error; in an override it keeps its own message.
  it("toasts a lone surrogate in an override with its message", () => {
    const body = {
      reason: "validation_error",
      errors: [{ type: "string_unicode", loc: ["body", "config", "motd"] }],
    };
    expect(serverCreateErrorPresentation("validation_error", body)).toEqual({
      target: "toast",
      key: "serverCreate.error.config_lone_surrogate",
    });
  });

  it("names the key of an override the platform manages", () => {
    const body = { reason: "platform_managed_key", key: "server-port" };
    expect(serverCreateErrorPresentation("platform_managed_key", body)).toEqual(
      {
        target: "toast",
        key: "common.managedOverride",
        params: { key: "server-port" },
      },
    );
  });

  // A structural validation_error the name field could not claim, or a failure
  // with no reason at all, still shows a message rather than nothing.
  it.each([
    ["an unmapped reason", "validation_error"],
    ["a failure without a reason", undefined],
  ])("falls back to the generic toast for %s", (_label, reason) => {
    expect(serverCreateErrorPresentation(reason)).toEqual({
      target: "toast",
      key: "serverCreate.genericError",
    });
  });
});

describe("serverImportErrorPresentation", () => {
  // The API runs an import to its end when the connection is lost, so only one
  // whose whole archive went out may still be running.
  it.each([
    [undefined, true, "serverCreate.import.error.noAnswer"],
    [0, true, "serverCreate.import.error.noAnswer"],
    [524, true, "serverCreate.import.error.noAnswer"],
    [0, false, "serverCreate.genericError"],
    [524, false, "serverCreate.genericError"],
  ] as const)(
    "answers a status %s with no reason, the archive sent: %s (#5751)",
    (status, bodySent, key) => {
      expect(
        serverImportErrorPresentation(status, undefined, undefined, bodySent),
      ).toEqual({ target: "toast", key });
    },
  );

  // A 413 with no problem body is a proxy's cap, not the API's. The import's
  // own names the jar cap only for an archive from elsewhere, the one source
  // held to it.
  it.each([
    ["file_too_large", "export", "serverCreate.import.tooLarge"],
    ["file_too_large", "elsewhere", "serverCreate.import.tooLargeElsewhere"],
    [undefined, "elsewhere", "common.uploadRefusedByProxy"],
  ] as const)(
    "answers a 413 with reason %s for an archive of source %s (#5752)",
    (reason, source, key) => {
      expect(
        serverImportErrorPresentation(413, reason, undefined, true, source),
      ).toEqual({ target: "toast", key });
    },
  );

  it("names the lapsed session for a 413 refused for want of a credential", () => {
    expect(
      serverImportErrorPresentation(413, "credential_required_for_body"),
    ).toEqual({ target: "toast", key: "login.sessionExpired" });
  });

  // Import-only verdicts. `platform_managed_path` is not the Backups upload's
  // string: a zip never yields a directory entry. `slug_taken` is the
  // auto-assigned address raced mid-import, so it asks for a retry instead of
  // the create tab's field complaint about an address never typed.
  it.each([
    [
      422,
      "invalid_export_metadata",
      "serverCreate.import.error.invalid_export_metadata",
    ],
    // An archive the zip reader cannot read at all.
    [422, "invalid_archive", "serverCreate.import.error.invalid_archive"],
    // What the archive is, and what the request says it is.
    [422, "descriptor_present", "serverCreate.import.error.descriptor_present"],
    [
      422,
      "missing_server_type",
      "serverCreate.import.error.missing_server_type",
    ],
    [422, "missing_mc_version", "serverCreate.import.error.missing_mc_version"],
    [422, "unknown_version", "serverCreate.import.error.unknown_version"],
    [
      422,
      "unrecognized_archive_layout",
      "serverCreate.import.error.unrecognized_archive_layout",
    ],
    [
      422,
      "platform_managed_path",
      "serverCreate.import.error.platform_managed_path",
    ],
    // A member at the Worker's generation-marker name.
    [422, "reserved_name", "serverCreate.import.error.reserved_name"],
    // A member the member-name rule refuses, before the row is created.
    [422, "path_too_deep", "serverCreate.import.error.path_too_deep"],
    [422, "name_too_long", "serverCreate.import.error.name_too_long"],
    [422, "path_too_long", "serverCreate.import.error.path_too_long"],
    [409, "slug_taken", "serverCreate.import.error.slug_taken"],
    // Too many archive uploads at once: nothing was created, and the remedy is
    // to send it again shortly.
    [503, "upload_busy", "serverCreate.import.error.upload_busy"],
    // The API's temporary directory is full, which a plain retry does not help.
    [507, "insufficient_storage", "serverCreate.error.insufficient_storage"],
  ] as const)(
    "toasts a %i %s with the import message",
    (status, reason, key) => {
      expect(serverImportErrorPresentation(status, reason)).toEqual({
        target: "toast",
        key,
      });
    },
  );

  it("shares the create toast for a create reason (#3022)", () => {
    expect(serverImportErrorPresentation(409, "port_taken")).toEqual({
      target: "toast",
      key: "serverCreate.error.port_taken",
    });
  });

  it("keeps a name reason on the import name field", () => {
    expect(serverImportErrorPresentation(422, "invalid_server_name")).toEqual({
      target: "name",
      key: "serverCreate.error.invalid_server_name",
    });
  });

  // The import form has no slug field, so a slug-field reason must be shown as
  // a toast rather than routed somewhere it is discarded.
  it("toasts a create slug-field reason", () => {
    expect(serverImportErrorPresentation(422, "invalid_slug")).toEqual({
      target: "toast",
      key: "serverCreate.error.invalid_slug",
    });
  });

  it.each([["an unmapped reason", 503, "slug_exhausted"]])(
    "falls back to the generic toast for %s",
    (_label, status, reason) => {
      expect(serverImportErrorPresentation(status, reason)).toEqual({
        target: "toast",
        key: "serverCreate.genericError",
      });
    },
  );
});

describe("serverModpackErrorPresentation", () => {
  it("says that the platform has no space left for a 507", () => {
    expect(serverModpackErrorPresentation(507, "insufficient_storage")).toEqual(
      { target: "toast", key: "serverCreate.error.insufficient_storage" },
    );
  });

  // A crafted pack names any number of loaders, of any length, and a host of
  // any length; the toast quotes at most 100 characters of each.
  it("cuts a long loader list or host short", () => {
    const long = "x".repeat(100_000);
    const bounded = `${"x".repeat(100)}…`;
    const loaders = (names: string[]) =>
      serverModpackErrorPresentation(422, "unsupported_modpack_loader", {
        loaders: names,
      }).params?.loaders;

    expect(loaders([long])).toBe(bounded);
    expect(loaders(Array(10_000).fill("x"))).toBe(`${"x, ".repeat(33)}x…`);
    expect(
      serverModpackErrorPresentation(422, "modpack_host_not_allowed", {
        host: long,
      }).params?.host,
    ).toBe(bounded);
  });
});
