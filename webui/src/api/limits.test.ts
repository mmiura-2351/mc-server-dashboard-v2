import { describe, expect, it } from "vitest";
import openapi from "../../openapi.json";
import {
  MAX_CONSOLE_LINE_BYTES,
  MAX_EDIT_BYTES,
  MAX_RETENTION_COUNT,
  MAX_WARNING_MESSAGE_BYTES,
  serverNameFits,
  utf8ByteLength,
} from "./limits.ts";

type Schemas = Record<
  string,
  {
    properties: Record<
      string,
      { maxLength?: number; anyOf?: { maximum?: number }[] }
    >;
  }
>;
const schemas = openapi.components.schemas as unknown as Schemas;

describe("limits", () => {
  it("holds the console line limit the API declares", () => {
    expect(schemas.ServerCommandRequest.properties.line.maxLength).toBe(
      MAX_CONSOLE_LINE_BYTES,
    );
  });

  it("holds the warning message limit the API declares", () => {
    expect(schemas.WarningStepBody.properties.message.maxLength).toBe(
      MAX_WARNING_MESSAGE_BYTES,
    );
  });

  it("holds the edit cap the API's base64 bound is derived from", () => {
    // 4 characters of base64 per 3 bytes, the last group padded.
    expect(schemas.WriteFileRequest.properties.content_base64.maxLength).toBe(
      4 * Math.ceil(MAX_EDIT_BYTES / 3),
    );
  });

  it("holds the retention count bound the API declares", () => {
    const { properties } = schemas.RetentionPolicyBody;
    for (const field of ["keep_last", "daily", "weekly", "monthly"]) {
      expect(properties[field].anyOf?.[0].maximum).toBe(MAX_RETENTION_COUNT);
    }
  });

  // The API trims a name with Python's `str.strip()`, which keeps U+FEFF and
  // strips U+0085; JavaScript's `trim()` does the opposite (#4511).
  it("counts a server name once trimmed of what the API trims", () => {
    expect(serverNameFits(`${"a".repeat(100)}\ufeff`)).toBe(false);
    expect(serverNameFits(`${"a".repeat(100)}\x85`)).toBe(true);
  });

  it("measures text in UTF-8 bytes, not characters", () => {
    expect(utf8ByteLength("abc")).toBe(3);
    expect(utf8ByteLength("あ")).toBe(3);
    expect(utf8ByteLength("😀")).toBe(4);
  });
});
