// @vitest-environment node
// DOM-free contract test: the Settings tab routes each presentation to the
// slug field or a toast.
import { describe, expect, it } from "vitest";
import { serverSettingsErrorPresentation } from "./serverSettingsErrorPresentation.ts";

describe("serverSettingsErrorPresentation", () => {
  // Each reason names what to change. This editor reads every value as JSON,
  // so all three config-blob rules (issue #94) are reachable from a row.
  it.each([
    ["server_not_stopped", "serverDetail.error.notStopped"],
    ["server_unsettled", "serverDetail.error.unsettled"],
    // A save or delete that waited out the lifecycle lock behind another
    // operation (#3876): refused unapplied, so the remedy is a retry.
    ["server_busy", "serverDetail.error.serverBusy"],
    ["port_taken", "serverDetail.error.portTaken"],
    ["port_out_of_range", "serverDetail.error.portOutOfRange"],
    ["invalid_snapshot_interval", "serverDetail.error.invalidSnapshotInterval"],
    ["retired_config_key", "serverDetail.error.retiredConfigKey"],
    ["invalid_memory_limit", "serverDetail.error.invalidMemoryLimit"],
    ["invalid_cpu_allocation", "serverDetail.error.invalidCpuAllocation"],
    ["config_too_large", "serverDetail.error.configTooLarge"],
    ["config_null_value", "serverDetail.error.configNullValue"],
    ["config_invalid_shape", "serverDetail.error.configInvalidShape"],
    // A save whose server.properties rewrite would pass 4 MiB (#5125).
    ["file_too_large", "serverDetail.error.propertiesTooLarge"],
    // A save after which an older Java would read a platform-managed key
    // otherwise (#5128).
    ["platform_managed_key", "serverDetail.error.platformManagedKey"],
    // A save, delete or export the stop's Worker still holds the server for
    // (#3998): one neutral message, not the delete's own words (#4003).
    ["server_assigned", "common.serverAssigned"],
    // A rename to a name with a control character (#3957). A save sends the
    // name only when it changed (#3988).
    ["invalid_server_name", "serverDetail.error.invalidServerName"],
    // A rename onto a name another server of the community holds (#3988).
    ["server_name_exists", "serverDetail.error.serverNameExists"],
  ] as const)("toasts %s with its specific message", (reason, key) => {
    expect(serverSettingsErrorPresentation(reason)).toEqual({
      target: "toast",
      key,
    });
  });

  // An export of a server a refusal holds reaches the API (the export is not
  // held), and the toast names the refusal the caller knows (#4057).
  it.each([
    [null, "common.serverAssigned"],
    ["busy", "common.serverHeld.busy"],
    ["unavailable", "common.serverHeld.unavailable"],
  ] as const)(
    "toasts server_assigned on a server held by refusal %s with %s",
    (refusal, key) => {
      expect(
        serverSettingsErrorPresentation("server_assigned", refusal),
      ).toEqual({ target: "toast", key });
    },
  );

  // A join-address refusal lands inline on the slug field (issue #961).
  it.each([
    ["invalid_slug", "serverDetail.settings.slugInvalid"],
    ["slug_taken", "serverDetail.settings.slugTaken"],
  ] as const)("puts %s inline on the slug field", (reason, key) => {
    expect(serverSettingsErrorPresentation(reason)).toEqual({
      target: "slug",
      key,
    });
  });

  // The API refuses a lone surrogate in any request string as a
  // validation_error (issue #4520); in the config blob it keeps its own message.
  it("toasts a lone surrogate in the config with its message", () => {
    const body = {
      reason: "validation_error",
      errors: [{ type: "string_unicode", loc: ["body", "config", "motd"] }],
    };
    expect(
      serverSettingsErrorPresentation("validation_error", null, body),
    ).toEqual({
      target: "toast",
      key: "serverDetail.error.configLoneSurrogate",
    });
  });

  it.each([
    ["an unmapped reason", "not_found"],
    ["a failure without a reason", undefined],
  ])("falls back to the generic toast for %s", (_label, reason) => {
    expect(serverSettingsErrorPresentation(reason)).toEqual({
      target: "toast",
      key: "serverDetail.error.generic",
    });
  });
});
