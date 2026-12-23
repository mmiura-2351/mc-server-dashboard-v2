/**
 * Size limits the API enforces, held here so the UI can say so before a round
 * trip (issue #3363). The generated `schema.ts` carries types only, so these
 * are constants; `limits.test.ts` pins each to the `maxLength` the OpenAPI
 * document declares.
 */

/**
 * The longest console line, in UTF-8 bytes: what one RCON command carries.
 * Bounds the console input and a command schedule's command.
 */
export const MAX_CONSOLE_LINE_BYTES = 1446;

/** The longest schedule warning message; it is broadcast as `say <message>`. */
export const MAX_WARNING_MESSAGE_BYTES = 1442;

/** The largest file the editor can save (larger files are uploaded instead). */
export const MAX_EDIT_BYTES = 4 * 1024 * 1024;

/**
 * The most body the API reads of a request without a valid credential, an
 * expired access token included (SECURITY.md Section 5): past it, on a route
 * that reads the body before it checks the caller, the request is refused 413
 * `credential_required_for_body`. The client refreshes an expiring
 * token before it sends a larger body. It mirrors the API's
 * `ANONYMOUS_MAX_REQUEST_BODY_BYTES` (`http_body_limit.py`), which is not in
 * the OpenAPI document; `api/tests/test_http_body_credential.py` pins the two
 * together.
 */
export const ANONYMOUS_MAX_REQUEST_BODY_BYTES = 64 * 1024;

/**
 * The longest server, community, role, group or schedule name, in characters
 * (issues #3915, #4521). It mirrors the API's `MAX_NAME_LENGTH`
 * (`name_characters.py`), which the name rules check and the OpenAPI document
 * does not declare; `api/tests/servers/test_server_endpoints.py` pins the two
 * together.
 */
export const MAX_NAME_LENGTH = 100;

/**
 * What the API trims a name of: the characters Python's `str.strip()`
 * removes. JavaScript's `trim()` is a different set: it strips U+FEFF, and
 * keeps U+001C–U+001F and U+0085 (issue #4511).
 */
const API_TRIMMED = new Set(
  "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004" +
    "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000",
);

/** `name` trimmed of {@link API_TRIMMED} at both ends, as the API trims it. */
export function trimAsApi(name: string): string {
  let start = 0;
  let end = name.length;
  while (start < end && API_TRIMMED.has(name[start])) start++;
  while (end > start && API_TRIMMED.has(name[end - 1])) end--;
  return name.slice(start, end);
}

/**
 * Whether `name` fits {@link MAX_NAME_LENGTH} as the API counts it: in code
 * points, once trimmed as the API trims it. An input's `maxLength` counts
 * UTF-16 code units, so it would take an emoji as two.
 */
export function nameFits(name: string): boolean {
  return [...trimAsApi(name)].length <= MAX_NAME_LENGTH;
}

/**
 * Whether the API refuses `name` as blank: once trimmed as the API trims it,
 * it has no character outside the format characters (Unicode `Cf`) and the
 * spaces and separators (`Zs`, `Zl`, `Zp`), so it shows as empty (issues
 * #4002, #4511).
 */
export function serverNameBlank(name: string): boolean {
  return !/[^\p{Cf}\p{Zs}\p{Zl}\p{Zp}]/u.test(trimAsApi(name));
}

/**
 * The largest count a retention policy takes: `keep_last` and each of `daily`,
 * `weekly` and `monthly` (issue #4519). A sanity bound, not a product limit;
 * `limits.test.ts` pins it to the `maximum` the OpenAPI document declares.
 */
export const MAX_RETENTION_COUNT = 10000;

/**
 * The longest interval a schedule takes, in seconds (issue #4521): the largest
 * value of the API's `integer` column, about 68 years. `limits.test.ts` pins it
 * to the `maximum` the OpenAPI document declares.
 */
export const MAX_INTERVAL_SECONDS = 2147483647;

/** The size of `text` as the API measures it: its UTF-8 encoding, in bytes. */
export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}
