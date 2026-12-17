// @vitest-environment node
// DOM-free logic test; runs under Node to skip per-file jsdom setup (issue #1734).
import { afterEach, describe, expect, it, vi } from "vitest";
import { diffFileContents, MAX_DIFF_MILLISECONDS } from "./fileDiff.ts";
import { encodeUtf8Base64 } from "./fileText.ts";

const FILE = { path: "config.yml", mcVersion: "1.21.6" };

afterEach(() => {
  vi.restoreAllMocks();
});

describe("diffFileContents", () => {
  // The edit bound does not bound the work: short repeating lines can cost a
  // pass over the file per edit, so the search also stops on time (#4989).
  it("gives up as too different once the time bound passes", () => {
    // A clock that has moved past the bound each time it is read.
    let now = 0;
    vi.spyOn(Date, "now").mockImplementation(() => {
      now += MAX_DIFF_MILLISECONDS + 1;
      return now;
    });

    expect(
      diffFileContents(
        encodeUtf8Base64("a\nb\nc\n"),
        encodeUtf8Base64("a\nB\nc\n"),
        FILE,
      ),
    ).toEqual({ kind: "tooDifferent" });
  });
});
