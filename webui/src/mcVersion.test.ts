// @vitest-environment node
// DOM-free logic test; runs under Node to skip per-file jsdom setup (issue #1734).
import { describe, expect, it } from "vitest";
import {
  readsServerPropertiesAsUtf8,
  supportsResourcePackOptions,
} from "./mcVersion.ts";
import propertiesUtf8 from "./serverPropertiesUtf8.json";

describe("supportsResourcePackOptions", () => {
  it.each([
    ["below the 1.17 boundary", "1.16.4", false],
    ["at the 1.17 boundary", "1.17", true],
    ["after the 1.17 boundary", "1.21.6", true],
    ["a snapshot", "24w03a", true],
    ["an unknown version", null, true],
    // A pre-release answers as the release it precedes (#4339).
    ["a pre-release below the 1.17 boundary", "1.13-pre7", false],
    ["a pre-release at the 1.17 boundary", "1.17-pre1", true],
  ])("returns %s", (_partition, version, expected) => {
    expect(supportsResourcePackOptions(version)).toBe(expected);
  });
});

describe("readsServerPropertiesAsUtf8 (#2851)", () => {
  // The API's reads_properties_as_utf8 is tested against the same table in
  // api/tests/servers/test_server_properties.py (#4276).
  it.each(propertiesUtf8.rows)("$version answers $utf8", (row) => {
    expect(readsServerPropertiesAsUtf8(row.version)).toBe(row.utf8);
  });

  it("returns true for null and undefined", () => {
    expect(readsServerPropertiesAsUtf8(null)).toBe(true);
    expect(readsServerPropertiesAsUtf8(undefined)).toBe(true);
  });
});
