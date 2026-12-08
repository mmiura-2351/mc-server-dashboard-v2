import { describe, expect, it } from "vitest";
import openapi from "../../openapi.json";
import {
  MAX_CONSOLE_LINE_BYTES,
  MAX_EDIT_BYTES,
  MAX_INTERVAL_SECONDS,
  MAX_RETENTION_COUNT,
  MAX_WARNING_MESSAGE_BYTES,
  nameFits,
  serverNameBlank,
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

  it("holds the interval bound the API declares", () => {
    for (const schema of [
      "CreateScheduleRequest",
      "UpdateScheduleRequest",
      "PreviewScheduleRequest",
    ]) {
      expect(
        schemas[schema].properties.interval_seconds.anyOf?.[0].maximum,
      ).toBe(MAX_INTERVAL_SECONDS);
    }
  });

  // The API trims a name with Python's `str.strip()`, which keeps U+FEFF and
  // strips U+0085; JavaScript's `trim()` does the opposite (#4511).
  it("counts a name once trimmed of what the API trims", () => {
    expect(nameFits(`${"a".repeat(100)}\ufeff`)).toBe(false);
    expect(nameFits(`${"a".repeat(100)}\x85`)).toBe(true);
  });

  // The API trims U+001C, and refuses a name of format characters only, such
  // as U+200B, as blank (#4002, #4511).
  it("judges a server name blank as the API does", () => {
    expect(serverNameBlank("\x1c")).toBe(true);
    expect(serverNameBlank("\u200b")).toBe(true);
    expect(serverNameBlank("a")).toBe(false);
  });

  it("measures text in UTF-8 bytes, not characters", () => {
    expect(utf8ByteLength("abc")).toBe(3);
    expect(utf8ByteLength("あ")).toBe(3);
    expect(utf8ByteLength("😀")).toBe(4);
  });
});
