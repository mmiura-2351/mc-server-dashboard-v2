import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { en } from "./en.ts";
import {
  getLanguage,
  initLanguage,
  setLanguage,
  subscribeLanguage,
  type TranslationKey,
  t,
} from "./index.ts";
import { ja } from "./ja.ts";

describe("dictionaries", () => {
  it("ja has exactly the same key set as en", () => {
    expect(Object.keys(ja).sort()).toEqual(Object.keys(en).sort());
  });

  it("ja has no empty strings", () => {
    for (const [key, value] of Object.entries(ja)) {
      expect(value, key).not.toBe("");
    }
  });

  // Retention keeps a scheduled backup marked Damaged only behind the others,
  // and one of unknown size only behind those. The one line every pruning mode
  // shows names both, in the words the backups table shows them with.
  it("the retention line names both backups that rank behind", () => {
    const key = "backups.retention.damagedAndUnknownHint";
    for (const dictionary of [en, ja]) {
      expect(dictionary[key]).toContain(
        dictionary["backups.health.quarantined"],
      );
      expect(dictionary[key]).toContain(dictionary["backups.unknownSize"]);
    }
  });

  // Tiered retention buckets each backup by its UTC date, while the backups
  // table below the hint shows local times.
  it("the tiered retention hint says its periods are in UTC", () => {
    for (const dictionary of [en, ja]) {
      expect(dictionary["backups.retention.tieredHint"]).toContain("UTC");
    }
  });

  // A forced stop asks the server to shut down and kills it only after the
  // Worker's idle window (containerdriver.go `defaultStopTimeout`).
  it("the force-stop dialog names the 30 seconds before the kill", () => {
    expect(en["serverDetail.forceStop.dialogBody.kill"]).toContain(
      "30 seconds",
    );
    expect(ja["serverDetail.forceStop.dialogBody.kill"]).toContain("30秒");
  });

  // A server delete keeps the latest backup and the last world packed as a
  // final archive in storage, with no row any route reads them by
  // (STORAGE.md Section 2.1). The confirm says so, for members and admins
  // alike, and so does the line beside the Delete button.
  it.each([
    "serverDetail.delete.dialogBody",
    "serverDetail.danger.deleteDesc",
  ] as const)("%s says what stays in storage, and who can reach it", (key) => {
    for (const [dictionary, kept, reach] of [
      [
        en,
        /latest backup and a final archive of its world stay in storage/,
        /only a platform administrator can reach them/,
      ],
      [
        ja,
        /最新のバックアップとワールドの最終アーカイブはストレージに残り/,
        /プラットフォーム管理者しかアクセスできません/,
      ],
    ] as const) {
      expect(dictionary[key]).toMatch(kept);
      expect(dictionary[key]).toMatch(reach);
    }
  });

  // The steps of a refused JAR clean-up let the API's clean-ups delete every
  // file the database does not list, so the message says so before the first
  // step.
  it("the store-not-owned message says what the clean-ups delete before its steps", () => {
    for (const [dictionary, deletes, firstStep] of [
      [
        en,
        /the API's clean-ups delete every file in the storage that this database does not list/,
        /stop every other API that uses/i,
      ],
      [
        ja,
        /記録されていないストレージ内のファイルが、API のクリーンアップですべて削除されます/,
        /ストレージを使う他のすべての API を停止/,
      ],
    ] as const) {
      const text = dictionary["admin.versions.gcStoreNotOwned"];
      const at = (claim: RegExp) => {
        const index = text.search(claim);
        expect(index, String(claim)).toBeGreaterThanOrEqual(0);
        return index;
      };
      expect(at(deletes)).toBeLessThan(at(firstStep));
    }
  });

  // The Import ZIP and Modpack tabs' texts: what a tab shows before the user
  // submits stays within about two lines of the form at 768 px, and the
  // messages it shows after a submit within 240 and 140 characters.
  it.each([
    [
      "Import ZIP",
      "serverCreate.import.",
      /^serverCreate\.import\.(error\.|tooLarge|noFile$)/,
    ],
    [
      "Modpack",
      "serverCreate.modpack.",
      /^serverCreate\.modpack\.(error\.|created$|running$)/,
    ],
  ])("keeps the %s tab's texts short", (_tab, prefix, shownAfter) => {
    const keys = (Object.keys(en) as (keyof typeof en)[]).filter((key) =>
      key.startsWith(prefix),
    );
    for (const key of keys) {
      const [enMax, jaMax] = shownAfter.test(key) ? [240, 140] : [200, 120];
      expect(Array.from(en[key]).length, key).toBeLessThanOrEqual(enMax);
      expect(Array.from(ja[key]).length, key).toBeLessThanOrEqual(jaMax);
    }
  });
});

// The server notices and confirmations that ran to several lines: each is a
// lead, then list items or detail, every part its own key under the text's
// key, the lead first.
describe("notices and confirmations in parts", () => {
  const texts = [
    "serverDetail.snapshotFailed.sessionEnded.body",
    "serverDetail.release.dialogBody",
    "serverDetail.snapshotFailed.body",
    "serverDetail.workingSet.incomplete.body",
    "serverDetail.workingSet.corrupt.body",
    "serverDetail.crashReason.forgeInstallJavaIncompatible",
    "serverDetail.creationIncomplete.body",
    "admin.workers.drainDialogConvergenceWarning",
    "serverDetail.crashReason.javaIncompatible",
    "serverDetail.workingSetTorn.body",
    "serverDetail.forceStop.dialogBody",
    "backups.health.unreadableTitle",
  ];
  // The release dialog and the snapshot-failed notice share these parts.
  const shared = "serverDetail.unsavedChanges";

  // A text's own key, or the keys of its parts, in dictionary order.
  const parts = (text: string) =>
    (Object.keys(en) as TranslationKey[]).filter(
      (key) => key === text || key.startsWith(`${text}.`),
    );

  it.each(texts)("%s is a lead, then list items or detail", (text) => {
    const keys = parts(text);
    expect(keys[0]).toBe(`${text}.lead`);
    expect(keys.length).toBeGreaterThan(1);
  });

  it.each([
    "serverDetail.release.dialogBody",
    "serverDetail.forceStop.dialogBody",
    "admin.workers.drainDialogConvergenceWarning",
  ])("%s opens with what cannot be undone or may be lost", (text) => {
    const [lead] = parts(text);
    expect(en[lead].split(/(?<=\.) /)[0]).toMatch(/cannot be undone|lost/);
    expect(ja[lead].split("。")[0]).toMatch(/取り消せません|失われ/);
  });

  // A part as the page shows it at its longest: each placeholder filled with
  // its longest real value. A host's short id is the first 8 characters of its
  // UUID, the loader is Forge or NeoForge, and a reason is one of the worded
  // reasons of a final save that could not be confirmed.
  const filled = (
    dictionary: Record<TranslationKey, string>,
    key: TranslationKey,
  ) => {
    const [reason] = parts("serverDetail.snapshotFailed.reason")
      .map((reasonKey) => dictionary[reasonKey])
      .sort((a, b) => Array.from(b).length - Array.from(a).length);
    return dictionary[key]
      .replaceAll("{worker}", "9d4adc8c")
      .replaceAll("{loader}", "NeoForge")
      .replaceAll("{reason}", reason);
  };

  // About two lines of a full-width form at 768 px.
  it("keeps each lead and list item within 200 characters, 120 in Japanese", () => {
    for (const key of [...texts.flatMap(parts), ...parts(shared)]) {
      for (const [dictionary, max] of [
        [en, 200],
        [ja, 120],
      ] as const) {
        const text = filled(dictionary, key);
        expect(text, key).not.toMatch(/\{\w+\}/);
        expect(Array.from(text).length, key).toBeLessThanOrEqual(max);
      }
    }
  });
});

// Every text is one paragraph of at most 240 characters in English and 140 in
// Japanese, or lines, split at "\n", of at most 200 and 120 each. A toast shows
// each line on its own line.
describe("the length of every text", () => {
  const longest = (
    dictionary: Record<TranslationKey, string>,
    prefix: string,
  ) =>
    (Object.keys(dictionary) as TranslationKey[])
      .filter((key) => key.startsWith(prefix))
      .map((key) => dictionary[key])
      .sort((a, b) => Array.from(b).length - Array.from(a).length)[0];

  // A text as the page shows it at its longest. A content noun, a key the
  // platform manages in server.properties, a host's short id, a loader, a final
  // save's reason and a schedule's action take the longest of their values. The
  // pack's loaders and host, which the client cuts at 100 characters, take a
  // realistic value: all four loader names, and a 29-character host. Any other
  // placeholder counts as it stands.
  const filled = (
    dictionary: Record<TranslationKey, string>,
    key: TranslationKey,
  ) =>
    dictionary[key]
      .replaceAll("{nouns}", longest(dictionary, "plugins.contentNoun.plural."))
      .replaceAll(
        "{noun}",
        longest(dictionary, "plugins.contentNoun.singular."),
      )
      .replaceAll(
        "{Noun}",
        longest(dictionary, "plugins.contentNoun.singularCap."),
      )
      .replaceAll("{key}", "require-resource-pack")
      .replaceAll("{worker}", "9d4adc8c")
      .replaceAll("{loader}", "NeoForge")
      .replaceAll(
        "{reason}",
        longest(dictionary, "serverDetail.snapshotFailed.reason."),
      )
      .replaceAll("{action}", longest(dictionary, "schedules.notice.action."))
      .replaceAll("{loaders}", "Fabric, Forge, NeoForge, Quilt")
      .replaceAll("{host}", "objects.githubusercontent.com");

  it("keeps a paragraph within 240 characters or each line within 200, 140 or 120 in Japanese", () => {
    const tooLong: string[] = [];
    for (const key of Object.keys(en) as TranslationKey[]) {
      for (const [language, dictionary, paragraph, line] of [
        ["en", en, 240, 200],
        ["ja", ja, 140, 120],
      ] as const) {
        const lines = filled(dictionary, key).split("\n");
        const max = lines.length === 1 ? paragraph : line;
        if (lines.some((text) => Array.from(text).length > max)) {
          tooLong.push(`${language} ${key}`);
        }
      }
    }
    expect(tooLong).toEqual([]);
  });
});

describe("t() interpolation", () => {
  beforeEach(() => {
    localStorage.clear();
    initLanguage(); // en by default in happy-dom
  });

  afterEach(() => {
    localStorage.clear();
    initLanguage();
  });

  it("returns the raw template when no params are given", () => {
    expect(t("admin.versions.refreshedOne")).toBe("Refreshed catalog: {type}");
  });

  it("substitutes a single named token", () => {
    expect(t("admin.versions.refreshedOne", { type: "paper" })).toBe(
      "Refreshed catalog: paper",
    );
  });

  // A toast that closes by itself stays 2 s plus 100 ms a character, up to
  // 12 s (Toast.tsx), so it has time for 100 characters. The Modpack tab's
  // success toast fits that with a large pack's counts filled in.
  it.each(["en", "ja"] as const)(
    "fills the Modpack tab's success toast within 100 characters in %s",
    (language) => {
      setLanguage(language);
      const toast = t("serverCreate.modpack.created", {
        mods: 120,
        clientOnly: 15,
        loader: "fabric",
        loaderVersion: "0.16.14",
      });
      expect(Array.from(toast).length, toast).toBeLessThanOrEqual(100);
    },
  );

  it("substitutes multiple tokens and stringifies numbers", () => {
    expect(t("admin.versions.gcDone", { bytes: "412.0 MiB", count: 3 })).toBe(
      "Freed 412.0 MiB by deleting 3 unused JARs.",
    );
  });

  // An English count takes the noun's form: "1 account", "0 accounts". A noun
  // the page puts after a number it renders itself takes that number as count.
  it.each([
    [
      0,
      [
        "0 accounts",
        "0 players",
        "0 players",
        "0 jars",
        "0 downloads",
        "Freed 1 MiB by deleting 0 unused JARs.",
        "Freed 1 MiB by deleting 0 unused JARs. 0 could not be deleted; the next run tries them again.",
        "Worker draining. 0 servers marked — keep this worker connected until each is stopped and unassigned.",
        "0 more lines not shown.",
        "Server created: 0 mods, 0 client-only and not installed. The pack asks for fabric 0.16.14.",
        "This deletes 0 existing scheduled backups now.",
        "This permanently deletes 0 selected items. This action cannot be undone.",
        "Deleted 0 items.",
        "Deleted 0/0 items. 0 failed.",
        "Downloaded 0 files.",
        "Downloaded 0/0 files. 0 failed.",
        "Moved 0 items.",
        "Moved 0/0 items. 0 failed.",
        "0 files uploaded.",
      ],
    ],
    [
      1,
      [
        "1 account",
        "1 player",
        "1 player",
        "1 jar",
        "1 download",
        "Freed 1 MiB by deleting 1 unused JAR.",
        "Freed 1 MiB by deleting 1 unused JAR. 1 could not be deleted; the next run tries it again.",
        "Worker draining. 1 server marked — keep this worker connected until each is stopped and unassigned.",
        "1 more line not shown.",
        "Server created: 1 mod, 0 client-only and not installed. The pack asks for fabric 0.16.14.",
        "This deletes 1 existing scheduled backup now.",
        "This permanently deletes 1 selected item. This action cannot be undone.",
        "Deleted 1 item.",
        "Deleted 0/1 item. 1 failed.",
        "Downloaded 1 file.",
        "Downloaded 0/1 file. 1 failed.",
        "Moved 1 item.",
        "Moved 0/1 item. 1 failed.",
        "1 file uploaded.",
      ],
    ],
    [
      2,
      [
        "2 accounts",
        "2 players",
        "2 players",
        "2 jars",
        "2 downloads",
        "Freed 1 MiB by deleting 2 unused JARs.",
        "Freed 1 MiB by deleting 2 unused JARs. 2 could not be deleted; the next run tries them again.",
        "Worker draining. 2 servers marked — keep this worker connected until each is stopped and unassigned.",
        "2 more lines not shown.",
        "Server created: 2 mods, 0 client-only and not installed. The pack asks for fabric 0.16.14.",
        "This deletes 2 existing scheduled backups now.",
        "This permanently deletes 2 selected items. This action cannot be undone.",
        "Deleted 2 items.",
        "Deleted 0/2 items. 2 failed.",
        "Downloaded 2 files.",
        "Downloaded 0/2 files. 2 failed.",
        "Moved 2 items.",
        "Moved 0/2 items. 2 failed.",
        "2 files uploaded.",
      ],
    ],
  ])("reads each English count right for %i, with no (s) form", (n, texts) => {
    const beside = (key: TranslationKey) => `${n} ${t(key, { count: n })}`;
    const partial = { done: 0, total: n, failed: n };
    expect([
      beside("admin.users.count"),
      beside("players.memberCount"),
      beside("communitySettings.groups.memberCount"),
      beside("admin.overview.jars"),
      beside("plugins.search.downloads"),
      t("admin.versions.gcDone", { bytes: "1 MiB", count: n }),
      t("admin.versions.gcDoneWithFailures", {
        bytes: "1 MiB",
        count: n,
        failed: n,
      }),
      t("admin.workers.drainedCount", { count: n }),
      t("files.history.diff.more", { count: n }),
      t("serverCreate.modpack.created", {
        mods: n,
        clientOnly: 0,
        loader: "fabric",
        loaderVersion: "0.16.14",
      }),
      t("schedules.dialog.retentionPrune", { count: n }),
      t("files.bulk.delete.dialogBody", { count: n }),
      t("files.bulk.delete.done", { done: n }),
      t("files.bulk.delete.partial", partial),
      t("files.bulk.download.done", { done: n }),
      t("files.bulk.download.partial", partial),
      t("files.bulk.move.done", { done: n }),
      t("files.bulk.move.partial", partial),
      t("files.bulk.upload.done", { done: n }),
    ]).toEqual(texts);
    expect(Object.values(en).filter((text) => text.includes("(s)"))).toEqual(
      [],
    );
  });

  it("leaves unknown tokens verbatim", () => {
    expect(t("admin.versions.refreshedOne", { other: "x" })).toBe(
      "Refreshed catalog: {type}",
    );
  });

  it("interpolates against the active language", () => {
    setLanguage("ja");
    expect(t("admin.versions.refreshedOne", { type: "paper" })).toBe(
      ja["admin.versions.refreshedOne"].replace("{type}", "paper"),
    );
  });
});

describe("language detection and override", () => {
  beforeEach(() => {
    localStorage.clear();
    initLanguage(); // reset to en: no override, and happy-dom's navigator is en
  });

  afterEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
    initLanguage();
  });

  it("defaults to English without an override or ja browser", () => {
    expect(getLanguage()).toBe("en");
    expect(t("app.title")).toBe("MC Dashboard");
    expect(t("shell.account")).toBe("Account");
  });

  it("detects Japanese from navigator.language on boot", () => {
    vi.spyOn(navigator, "language", "get").mockReturnValue("ja-JP");
    initLanguage();
    expect(getLanguage()).toBe("ja");
    expect(t("shell.account")).toBe(ja["shell.account"]);
  });

  it("a stored override wins over the browser language", () => {
    vi.spyOn(navigator, "language", "get").mockReturnValue("ja-JP");
    localStorage.setItem("mcsd.lang", "en");
    initLanguage();
    expect(getLanguage()).toBe("en");
  });

  it("setLanguage persists the choice, applies it live, and notifies", () => {
    const notified = vi.fn();
    const unsubscribe = subscribeLanguage(notified);

    setLanguage("ja");

    // Applied in place (no reload) and persisted, and subscribers are notified
    // so the app re-renders against the new dictionary.
    expect(getLanguage()).toBe("ja");
    expect(t("shell.account")).toBe(ja["shell.account"]);
    expect(localStorage.getItem("mcsd.lang")).toBe("ja");
    expect(notified).toHaveBeenCalledOnce();

    // A fresh boot reads the persisted override.
    initLanguage();
    expect(getLanguage()).toBe("ja");

    unsubscribe();
  });

  it("the page declares the UI language, on boot and after a switch", () => {
    localStorage.setItem("mcsd.lang", "ja");
    initLanguage();
    expect(document.documentElement.lang).toBe("ja");

    setLanguage("en");
    expect(document.documentElement.lang).toBe("en");

    setLanguage("ja");
    expect(document.documentElement.lang).toBe("ja");
  });

  it("setLanguage to the current language is a no-op (no notify)", () => {
    const notified = vi.fn();
    const unsubscribe = subscribeLanguage(notified);

    setLanguage("en"); // already en
    expect(notified).not.toHaveBeenCalled();

    unsubscribe();
  });
});
