/// <reference types="node" />
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { en } from "../i18n/en.ts";
import { t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import {
  applyAuditParams,
  operationLabel,
  targetTypeLabel,
} from "./auditShared.tsx";

// The `[name, value]` pairs of the API's own list (operations.py), read from
// its source rather than mirrored here.
function apiConstants(): [string, string][] {
  const source = readFileSync(
    resolve(
      import.meta.dirname,
      "../../../api/src/mc_server_dashboard_api/audit/domain/operations.py",
    ),
    "utf8",
  );
  const constants = [...source.matchAll(/^([A-Z_]+): Final = "(.*)"$/gm)];
  // Every constant is read: one the pattern missed would go unchecked.
  expect(constants).toHaveLength(source.match(/: Final = /g)?.length ?? 0);
  return constants.map(([, name, value]) => [name, value]);
}

describe("operationLabel", () => {
  it("maps a known operation code to its human-readable label", () => {
    // The mapped label is dictionary copy, not the raw code.
    expect(operationLabel("server:start")).toBe(
      t("communitySettings.audit.op.server:start"),
    );
    expect(operationLabel("server:start")).not.toBe("server:start");
  });

  it("maps the auth/file/server codes called out in the issue", () => {
    expect(operationLabel("file:search")).toBe(
      t("communitySettings.audit.op.file:search"),
    );
    expect(operationLabel("file:download")).toBe(
      t("communitySettings.audit.op.file:download"),
    );
    expect(operationLabel("server:command")).toBe(
      t("communitySettings.audit.op.server:command"),
    );
    expect(operationLabel("auth:session_restore")).toBe(
      t("communitySettings.audit.op.auth:session_restore"),
    );
  });

  it("maps the plugin ops, including resolve and set_side (#1319/#1320)", () => {
    expect(operationLabel("plugin:resolve")).toBe(
      t("communitySettings.audit.op.plugin:resolve"),
    );
    expect(operationLabel("plugin:resolve")).not.toBe("plugin:resolve");
    expect(operationLabel("plugin:set_side")).toBe(
      t("communitySettings.audit.op.plugin:set_side"),
    );
    expect(operationLabel("plugin:set_side")).not.toBe("plugin:set_side");
    expect(operationLabel("plugin:install")).toBe(
      t("communitySettings.audit.op.plugin:install"),
    );
  });

  // The release of a held server without its final snapshot is recorded
  // apart from a stop (#4055), so the audit list names it (#4057).
  it("maps the release without the final snapshot", () => {
    expect(operationLabel("server:release_without_snapshot")).toBe(
      t("communitySettings.audit.op.server:release_without_snapshot"),
    );
    expect(operationLabel("server:release_without_snapshot")).not.toBe(
      "server:release_without_snapshot",
    );
  });

  it("falls back to the raw code for an unmapped/unknown operation", () => {
    expect(operationLabel("community.permission_grant_revoke")).toBe(
      "community.permission_grant_revoke",
    );
    expect(operationLabel("some:future_code")).toBe("some:future_code");
    expect(operationLabel("")).toBe("");
  });

  // Every code the API records has a label in both languages, so a new code
  // cannot reach the audit table as its raw value (#4154).
  it("labels every operation code the API records, in en and ja", () => {
    const codes = apiConstants()
      .filter(([name]) => !name.startsWith("TARGET_"))
      .map(([, code]) => code);
    expect(codes.length).toBeGreaterThan(80);
    for (const code of codes) {
      const key = `communitySettings.audit.op.${code}`;
      expect(operationLabel(code), code).toBe(en[key as keyof typeof en]);
      expect(ja[key as keyof typeof ja], code).toBeTruthy();
    }
  });
});

describe("targetTypeLabel", () => {
  it("maps the type prefixes called out in the issue (file/user/server)", () => {
    expect(targetTypeLabel("file")).toBe(
      t("communitySettings.audit.targetType.file"),
    );
    expect(targetTypeLabel("user")).toBe(
      t("communitySettings.audit.targetType.user"),
    );
    expect(targetTypeLabel("server")).toBe(
      t("communitySettings.audit.targetType.server"),
    );
  });

  it("maps the plugin target type (#1320)", () => {
    expect(targetTypeLabel("plugin")).toBe(
      t("communitySettings.audit.targetType.plugin"),
    );
    expect(targetTypeLabel("plugin")).not.toBe("plugin");
  });

  it("falls back to the raw type for an unmapped value", () => {
    expect(targetTypeLabel("future_type")).toBe("future_type");
  });

  // Every target type the API records has a label in both languages, like the
  // operation codes above (#4290).
  it("labels every target type the API records, in en and ja", () => {
    const types = apiConstants()
      .filter(([name]) => name.startsWith("TARGET_"))
      .map(([, type]) => type);
    expect(types.length).toBeGreaterThan(10);
    const unlabelled = types.filter((type) => {
      const key = `communitySettings.audit.targetType.${type}`;
      return (
        targetTypeLabel(type) !== en[key as keyof typeof en] ||
        !ja[key as keyof typeof ja]
      );
    });
    expect(unlabelled).toEqual([]);
  });
});

describe("applyAuditParams", () => {
  it("converts a valid datetime-local since/until to UTC ISO strings", () => {
    const params = new URLSearchParams();
    applyAuditParams(params, {
      operation: "",
      actor: "",
      since: "2024-01-15T10:00",
      until: "2024-01-16T12:00",
    });
    expect(params.has("since")).toBe(true);
    expect(params.has("until")).toBe(true);
    // Must be valid ISO 8601 (parseable without throwing).
    expect(() =>
      new Date(params.get("since") ?? "").toISOString(),
    ).not.toThrow();
    expect(() =>
      new Date(params.get("until") ?? "").toISOString(),
    ).not.toThrow();
  });

  it("ignores an invalid since value instead of throwing (#791)", () => {
    const params = new URLSearchParams();
    // A crafted/garbage URL param that Date() cannot parse.
    expect(() =>
      applyAuditParams(params, {
        operation: "",
        actor: "",
        since: "not-a-date",
        until: "",
      }),
    ).not.toThrow();
    expect(params.has("since")).toBe(false);
  });

  it("ignores an invalid until value instead of throwing (#791)", () => {
    const params = new URLSearchParams();
    expect(() =>
      applyAuditParams(params, {
        operation: "",
        actor: "",
        since: "",
        until: "garbage",
      }),
    ).not.toThrow();
    expect(params.has("until")).toBe(false);
  });

  it("omits since/until when the filter strings are empty", () => {
    const params = new URLSearchParams();
    applyAuditParams(params, {
      operation: "",
      actor: "",
      since: "",
      until: "",
    });
    expect(params.has("since")).toBe(false);
    expect(params.has("until")).toBe(false);
  });
});
