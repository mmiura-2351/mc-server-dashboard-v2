// @vitest-environment node
// DOM-free contract test: the Backups tab renders the selected key.
import { describe, expect, it } from "vitest";
import { en } from "../i18n/en.ts";
import { ja } from "../i18n/ja.ts";
import {
  backupErrorDetail,
  backupErrorPresentation,
  backupRestoreErrorPresentation,
} from "./serverBackupsErrorPresentation.ts";

describe("backupErrorPresentation", () => {
  // `server_busy` (API lock) and `worker_busy` (Worker refusal) are one remedy,
  // so they share one message. A member under the root server.properties path
  // names what to remove.
  it.each([
    [409, "server_unsettled", "backups.error.unsettled"],
    [409, "server_not_stopped", "backups.error.serverMustBeStopped"],
    [409, "server_busy", "backups.error.serverBusy"],
    [409, "worker_busy", "backups.error.serverBusy"],
    // A create the stop's Worker still holds the server for.
    [409, "server_assigned", "common.serverAssigned"],
    // A running server's backup cannot quiesce the world when its
    // server.properties is refused.
    [
      409,
      "server_properties_unreadable",
      "backups.error.serverPropertiesUnreadable",
    ],
    // A running server's backup the busy Worker did not get to.
    [409, "command_expired", "backups.error.commandExpired"],
    [422, "invalid_archive", "backups.error.invalidArchive"],
    [422, "platform_managed_path", "backups.error.platformManagedPath"],
    // A root member named like the Worker's generation marker.
    [422, "reserved_name", "backups.error.reservedName"],
    [503, "worker_unavailable", "backups.error.workerUnavailable"],
  ] as const)("maps a %i %s to its specific message", (status, reason, key) => {
    expect(backupErrorPresentation(status, reason)).toBe(key);
  });

  // A create of a server held by a refused final snapshot names the refusal,
  // since that hold has no bound.
  it.each(["busy", "unavailable"] as const)(
    "names a %s refusal for a 409 server_assigned",
    (refusal) => {
      expect(
        backupErrorPresentation(409, "server_assigned", undefined, refusal),
      ).toBe(`common.serverHeld.${refusal}`);
    },
  );

  // The reason wins over the bare-503 status arm, which would blame the server
  // host for a storage outage.
  it("names the object store for a 503 storage_unavailable", () => {
    expect(backupErrorPresentation(503, "storage_unavailable")).toBe(
      "backups.error.storageUnavailable",
    );
  });

  // The API's database, not the server host, is down.
  it("names the database for a 503 database_unavailable", () => {
    const key = backupErrorPresentation(503, "database_unavailable");
    expect(key).toBe("common.databaseUnavailable");
    expect(en[key]).toMatch(/database.*try again/i);
    expect(ja[key]).toMatch(/データベース.*お試しください/);
  });

  // A create, restore, upload or delete that lost the server's lifecycle lock:
  // retrying is the remedy, and the server host is fine.
  it("names an interrupted operation for a 503 lifecycle_lock_lost", () => {
    expect(backupErrorPresentation(503, "lifecycle_lock_lost")).toBe(
      "common.lifecycleLockLost",
    );
  });

  // A working set whose archive would pass the 8 GiB backup cap or hold more
  // than 1,000,000 members: nothing was written, and trying again cannot help
  // until the server's files are fewer or smaller, so the message names both
  // limits instead of asking for a retry.
  it("names both backup limits for a 409 working_set_too_large", () => {
    const key = backupErrorPresentation(409, "working_set_too_large");
    expect(key).toBe("backups.error.workingSetTooLarge");
    expect(en[key]).toMatch(/8 GiB.*1,000,000 files and folders/);
    expect(en[key]).not.toMatch(/try again/i);
    expect(ja[key]).toMatch(/8 GiB.*1,000,000 個/);
  });

  // A running server's backup whose files hold a folder the host cannot save:
  // nothing was saved, and a retry fails the same way while the folder is
  // there, so the message names the bounds instead of asking for one. The
  // dashboard cannot remove the folder, so the message says the Files tab
  // cannot, and names no removal it cannot perform.
  it("names the member-name bounds for a 409 member_name_refused", () => {
    const key = backupErrorPresentation(409, "member_name_refused");
    expect(key).toBe("backups.error.memberNameRefused");
    expect(en[key]).toMatch(/128 folders.*847 bytes/);
    expect(en[key]).toMatch(/Files tab cannot remove that folder/);
    expect(en[key]).not.toMatch(/try again|deleted or moved/i);
    expect(ja[key]).toMatch(/128 階層.*847 バイト/);
    expect(ja[key]).toMatch(
      /「ファイル」タブではこのフォルダーを削除できません/,
    );
    expect(ja[key]).not.toMatch(/削除または移動されるまで/);
  });

  // Too many archive uploads at once: nothing was stored, and the remedy is to
  // send it again shortly, not to look at a server host.
  it("names the busy uploads for a 503 upload_busy", () => {
    expect(backupErrorPresentation(503, "upload_busy")).toBe(
      "backups.error.uploadBusy",
    );
  });

  // An upload refused for want of a credential is a lapsed session, not an
  // archive past the cap.
  it("names the lapsed session for a 413 credential_required_for_body", () => {
    expect(backupErrorPresentation(413, "credential_required_for_body")).toBe(
      "login.sessionExpired",
    );
  });

  it("names the upload limit for the API's own 413", () => {
    expect(backupErrorPresentation(413, "file_too_large")).toBe(
      "backups.error.tooLarge",
    );
  });

  it.each([
    [413, "common.uploadRefusedByProxy"],
    [503, "backups.error.workerUnavailable"],
  ] as const)("maps a reasonless %i by status", (status, key) => {
    expect(backupErrorPresentation(status, undefined)).toBe(key);
  });

  // Mutations fall back to the generic message; the listing and statistics
  // loads pass their own so an unmapped failure still reads as a load failure.
  it.each([
    ["a mutation", undefined, "backups.error.generic"],
    ["the listing", "backups.loadError", "backups.loadError"],
    ["the statistics", "backups.stats.loadError", "backups.stats.loadError"],
  ] as const)(
    "falls back to the context message for %s",
    (_label, fallback, key) => {
      expect(backupErrorPresentation(404, "not_found", fallback)).toBe(key);
      expect(backupErrorPresentation(undefined, undefined, fallback)).toBe(key);
    },
  );
});

describe("backupErrorDetail", () => {
  // Without a detail the invalid-archive message shows alone.
  it.each([
    ["no", undefined],
    ["an empty", ""],
  ])("shows none for an invalid_archive with %s detail", (_label, detail) => {
    expect(backupErrorDetail("invalid_archive", detail)).toBeUndefined();
  });
});

describe("a restore no answer came back for (#5751)", () => {
  it.each([[undefined], [0], [524]])(
    "says a status %s restore may still be running",
    (status) => {
      expect(backupRestoreErrorPresentation(status, undefined)).toBe(
        "backups.error.restoreNoAnswer",
      );
    },
  );
});

describe("backupRestoreErrorPresentation", () => {
  // The server moved out of stopped mid-flight: the restore message names
  // restoring, not the generic stopped-only operation.
  it("names the restore precondition for server_not_stopped", () => {
    expect(backupRestoreErrorPresentation(409, "server_not_stopped")).toBe(
      "backups.error.notStopped",
    );
  });

  // A restore the stop's Worker still holds the server for: the server reads
  // stopped, and waiting for the release is the remedy.
  it("names the release for server_assigned", () => {
    expect(backupRestoreErrorPresentation(409, "server_assigned")).toBe(
      "common.serverAssigned",
    );
  });

  // The backup was recorded unreadable, e.g. by a sweep that ran while the
  // dialog was open: the message names why it cannot be restored rather than a
  // generic failure the user would retry.
  it("names the unreadable archive for backup_unreadable", () => {
    expect(backupRestoreErrorPresentation(409, "backup_unreadable")).toBe(
      "backups.error.unreadable",
    );
  });

  // The backup WAS published and only a follow-up step failed or was skipped:
  // the bare-503 arm would blame the server host, while the remedy is to retry
  // the restore. A restored Geyser that found no Bedrock port is one too.
  it.each([
    [503, "seed_failed"],
    [503, "plugin_reconcile_incomplete"],
    [503, "publish_incomplete"],
    [503, "restore_incomplete"],
    [503, "bedrock_port_range_exhausted"],
    [409, "bedrock_port_taken"],
  ])("names the incomplete follow-up step for a %i %s", (status, reason) => {
    const key = backupRestoreErrorPresentation(status, reason);
    expect(key).toBe("backups.error.restoreIncomplete");
    expect(en[key]).toMatch(/restored.*retry the restore/i);
    expect(ja[key]).toMatch(/復元.*もう一度/);
  });

  // The store could not confirm whether the backup went live: the message must
  // not claim it was restored, only that it may have been.
  it("names the unconfirmed restore for a 503 publish_unknown", () => {
    const key = backupRestoreErrorPresentation(503, "publish_unknown");
    expect(key).toBe("backups.error.restoreOutcomeUnknown");
    expect(en[key]).toMatch(/may have been restored.*retry the restore/i);
    expect(ja[key]).toMatch(/復元された可能性.*もう一度/);
  });

  it.each([
    [503, "storage_unavailable", "backups.error.storageUnavailable"],
    [404, "not_found", "backups.error.generic"],
  ] as const)(
    "otherwise uses the shared mapping for a %i %s",
    (status, reason, key) => {
      expect(backupRestoreErrorPresentation(status, reason)).toBe(key);
    },
  );
});
