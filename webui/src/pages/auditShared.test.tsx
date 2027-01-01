/// <reference types="node" />
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { en } from "../i18n/en.ts";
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
  it("falls back to the raw code for an unmapped/unknown operation", () => {
    expect(operationLabel("community.permission_grant_revoke")).toBe(
      "community.permission_grant_revoke",
    );
    expect(operationLabel("some:future_code")).toBe("some:future_code");
    expect(operationLabel("")).toBe("");
  });

  // Every code the API records has a label in both languages, so a new code
  // cannot reach the audit table as its raw value.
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
  it("falls back to the raw type for an unmapped value", () => {
    expect(targetTypeLabel("future_type")).toBe("future_type");
  });

  // Every target type the API records has a label in both languages, like the
  // operation codes above.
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
