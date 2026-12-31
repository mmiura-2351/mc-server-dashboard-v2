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

  // A forced stop asks the server to shut down and kills it only after the
  // Worker's idle window (containerdriver.go `defaultStopTimeout`).
  it("the force-stop dialog names the 30 seconds before the kill", () => {
    expect(en["serverDetail.forceStop.dialogBody.kill"]).toContain(
      "30 seconds",
    );
    expect(ja["serverDetail.forceStop.dialogBody.kill"]).toContain("30秒");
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
