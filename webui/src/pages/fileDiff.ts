/**
 * The line diff the History drawer shows between a retained version and the
 * content that replaced it (#4989), computed in the browser with `diff`.
 *
 * Both sides go through the editor's own rules in `fileText.ts`: the NUL sniff
 * tells a binary side, which gets no diff, and the charset rule decodes a text
 * side as the editor would show it.
 */

import { type StructuredPatchHunk, structuredPatch } from "diff";
import { decodeBase64Text, isProbablyText } from "./fileText.ts";

/**
 * The most lines a diff may add and remove before it gives up as too
 * different.
 */
export const MAX_DIFF_EDIT_LENGTH = 1000;

/**
 * The longest a diff may search, in milliseconds, once both sides are split
 * into lines, before it gives up as too different. The edit bound alone does
 * not bound the work: on short lines that repeat, each edit can cost a pass
 * over the file. With both bounds, two 4 MiB sides, the edit cap, stay near
 * one second.
 */
export const MAX_DIFF_MILLISECONDS = 500;

/** What changed between two contents, as the diff view shows it. */
export type FileDiff =
  | { kind: "binary" }
  | { kind: "tooDifferent" }
  /**
   * The same text from different bytes: a byte order mark, which the charset
   * rule drops, or a change between UTF-8 and latin-1.
   */
  | { kind: "bytesOnly" }
  /** Changed lines with three lines of context; none when both are the same. */
  | { kind: "lines"; hunks: StructuredPatchHunk[] };

/** The diff from `before` to `after`, both base64, of the file `file`. */
export function diffFileContents(
  before: string,
  after: string,
  file: { path: string; mcVersion: string | null | undefined },
): FileDiff {
  if (!isProbablyText(before) || !isProbablyText(after)) {
    return { kind: "binary" };
  }
  const beforeText = decodeBase64Text(before, file).text;
  const afterText = decodeBase64Text(after, file).text;
  if (beforeText === afterText && before !== after) {
    return { kind: "bytesOnly" };
  }
  const patch = structuredPatch(
    "",
    "",
    beforeText,
    afterText,
    undefined,
    undefined,
    {
      context: 3,
      maxEditLength: MAX_DIFF_EDIT_LENGTH,
      timeout: MAX_DIFF_MILLISECONDS,
    },
  );
  return patch === undefined
    ? { kind: "tooDifferent" }
    : { kind: "lines", hunks: patch.hunks };
}

/** The number of bytes a base64 payload holds, without decoding it. */
export function base64ByteLength(base64: string): number {
  const padding = base64.endsWith("==") ? 2 : base64.endsWith("=") ? 1 : 0;
  return (base64.length / 4) * 3 - padding;
}
