/**
 * Base64 ⇄ text helpers and text-vs-binary detection for the Files tab.
 *
 * The file routes carry content base64-encoded (servers/api/files.py). The
 * browser's `btoa`/`atob` operate on Latin-1 "binary strings", so a bare
 * `btoa(unicode)` throws and a bare `atob` mangles multi-byte UTF-8. We bridge
 * through `TextEncoder`/`TextDecoder` instead.
 *
 * Charset rule: a file is read as UTF-8 when its bytes are valid UTF-8, and as
 * latin-1 (ISO-8859-1) otherwise, and written back in the charset it was read
 * in. That is how Minecraft 1.20+ reads `server.properties`, the file whose
 * non-UTF-8 bytes are ordinary. It also keeps the round trip free of
 * replacement characters: latin-1 maps each byte to one character and back,
 * where a UTF-8-only decode turns each invalid byte into U+FFFD for good. The
 * UTF-8 decode leaves a leading byte order mark out of the text, and the charset
 * records it (`utf-8-bom`), so an edit writes it back. The one exception to the
 * rule mirrors the older reader: a pre-1.20 server reads its root
 * `server.properties` with `Properties.load(InputStream)`, latin-1 only, so that
 * file on that server is read and written as latin-1 whatever its bytes are —
 * written as UTF-8, a non-ASCII character reaches the server mangled.
 *
 * Line-ending rule: the editor's textarea gives its value with LF only, so a
 * save writes every line break as the one most of the file's have, CRLF or LF.
 * A file with one kind keeps the bytes of every line left alone; a file that
 * mixes them comes back with one kind. The decode leaves line endings in the
 * text, so the history diff shows a change to them.
 *
 * Text-vs-binary rule: sniff the decoded byte prefix for a NUL (0x00). UTF-8
 * and latin-1 text files (server.properties, JSON, YAML, logs) hold no NUL
 * byte, while compiled/compressed binaries (region files, JARs, images)
 * normally do near the start. A NUL in the first {@link SNIFF_BYTES} bytes ⇒
 * binary (no editor); otherwise the file opens in the editor. This is a content
 * sniff rather than an extension allowlist so an unknown-extension text file
 * still edits and a `.txt`-named blob still does not.
 */

import { MAX_EDIT_BYTES } from "../api/limits.ts";
import { readsServerPropertiesAsUtf8 } from "../mcVersion.ts";

/** Bytes of the decoded prefix inspected for the NUL-byte binary signal. */
const SNIFF_BYTES = 8192;

/** Decode a base64 string to its raw bytes. */
function base64ToBytes(base64: string): Uint8Array {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

/** Encode raw bytes to a base64 string. */
function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}

/** The charset a file's bytes were read in, and are written back in. */
export type TextCharset = "utf-8" | "utf-8-bom" | "latin-1";

/** U+FEFF at the start of a UTF-8 file: the byte order mark, EF BB BF. */
const BOM = "\uFEFF";

/** A file's content as text, with the charset it was read in. */
export interface DecodedText {
  text: string;
  charset: TextCharset;
}

/** Text holds a character its file's charset cannot encode. */
export class UnencodableTextError extends Error {
  constructor() {
    super("text holds a character outside latin-1");
    this.name = "UnencodableTextError";
  }
}

/**
 * Decode a base64 payload as text in the charset the charset rule above picks
 * for `file`: its working-set path and its server's Minecraft version.
 */
export function decodeBase64Text(
  base64: string,
  file: { path: string; mcVersion: string | null | undefined },
): DecodedText {
  // Only the root server.properties is the file the server itself reads. The
  // path may be a `?file=` deep link kept verbatim, so compare its components
  // as the API's RelPath resolves them: empty and "." components dropped.
  const parts = file.path.split("/").filter((p) => p !== "" && p !== ".");
  const latin1Only =
    parts.length === 1 &&
    parts[0] === "server.properties" &&
    !readsServerPropertiesAsUtf8(file.mcVersion);
  if (!latin1Only) {
    try {
      const text = new TextDecoder("utf-8", {
        fatal: true,
        ignoreBOM: true, // keep it in the output, to record it
      }).decode(base64ToBytes(base64));
      return text.startsWith(BOM)
        ? { text: text.slice(BOM.length), charset: "utf-8-bom" }
        : { text, charset: "utf-8" };
    } catch {
      // Not UTF-8: read it as latin-1 below.
    }
  }
  // `atob`'s binary string IS latin-1: one character per byte, same value.
  // Not `new TextDecoder("latin1")`, which WHATWG maps to windows-1252.
  return { text: atob(base64), charset: "latin-1" };
}

/**
 * An edited `text` with the line ending of `original`, the file's text as read:
 * CRLF when more than half of its line breaks are, LF otherwise.
 */
export function withLineEndingOf(original: string, text: string): string {
  const crlf = original.split("\r\n").length - 1;
  const all = original.split("\n").length - 1;
  return crlf * 2 > all ? text.replace(/\r?\n/g, "\r\n") : text;
}

/** Text encodes to more bytes than the API accepts in one edit. */
export class FileTooLargeToEditError extends Error {
  constructor() {
    super("text is larger than the edit cap");
    this.name = "FileTooLargeToEditError";
  }
}

/** Encode UTF-8 text to a base64 payload. */
export function encodeUtf8Base64(text: string): string {
  return bytesToBase64(new TextEncoder().encode(text));
}

/**
 * Encode text to a base64 payload in `charset`, for saving as a file edit.
 *
 * @throws UnencodableTextError when `charset` is latin-1 and the text holds a
 *   character above U+00FF.
 * @throws FileTooLargeToEditError when the encoded bytes exceed the edit cap,
 *   which the API would refuse with a 413.
 */
export function encodeTextBase64(text: string, charset: TextCharset): string {
  if (charset !== "latin-1") {
    const bytes = new TextEncoder().encode(
      charset === "utf-8-bom" ? BOM + text : text,
    );
    if (bytes.length > MAX_EDIT_BYTES) {
      throw new FileTooLargeToEditError();
    }
    return bytesToBase64(bytes);
  }
  for (let i = 0; i < text.length; i++) {
    if (text.charCodeAt(i) > 0xff) {
      throw new UnencodableTextError();
    }
  }
  // Latin-1 is one byte per character.
  if (text.length > MAX_EDIT_BYTES) {
    throw new FileTooLargeToEditError();
  }
  return btoa(text);
}

/**
 * Whether the base64 payload is probably an editable text file: true unless a
 * NUL byte appears in its first {@link SNIFF_BYTES} decoded bytes.
 */
export function isProbablyText(base64: string): boolean {
  const bytes = base64ToBytes(base64);
  const limit = Math.min(bytes.length, SNIFF_BYTES);
  for (let i = 0; i < limit; i++) {
    if (bytes[i] === 0) {
      return false;
    }
  }
  return true;
}
