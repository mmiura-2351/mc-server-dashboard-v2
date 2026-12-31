import { describe, expect, it } from "vitest";
import { en } from "./en.ts";
import type { TranslationKey } from "./index.ts";
import { ja } from "./ja.ts";

// Helper texts that stay on screen under a form or a list. Each is at most
// about two lines of a full-width form at 768 px: 200 characters in English,
// 120 in Japanese. A hint of several points is one key per list item.
const FORM_HINTS: readonly TranslationKey[] = [
  "backups.retention.hint",
  "backups.retention.tieredHint",
  "schedules.dialog.retentionKeepLastHint",
  "backups.retention.damagedAndUnknownHint",
  "serverDetail.settings.configHintTyped",
  "serverDetail.settings.configHintWritten",
  "serverDetail.settings.configHintManaged",
  "files.history.hintRows",
  "files.history.hintRollback",
  "files.history.hintKept",
  "serverDetail.worker.hintAutomatic",
  "serverDetail.worker.hintPinned",
  "serverDetail.worker.hintAdmins",
  "admin.communities.serversHint",
  "admin.communities.serversStepStop",
  "admin.communities.serversStepDelete",
  "admin.communities.serversStepCommunity",
  "files.runningNotice",
];

describe("form helper texts", () => {
  it.each(FORM_HINTS)("%s fits in two lines of a form", (key) => {
    expect(en[key].length).toBeLessThanOrEqual(200);
    expect(ja[key].length).toBeLessThanOrEqual(120);
  });
});
