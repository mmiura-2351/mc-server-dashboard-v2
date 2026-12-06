/**
 * Map a structural FastAPI/Pydantic 422 (problem `reason` "validation_error")
 * to inline per-field messages.
 *
 * Such a body carries an `errors` list (AUTH_API.md 2; entry shape
 * `loc`/`msg`/`type` after the #393/#395 scrub of `input`/`ctx`). Each entry's
 * field is the tail of its `loc` (`["body", "<field>"]`). The message is chosen
 * by the validator `type` from the active dictionary, never the English `msg`
 * (issue #4517); a `type` with no message of its own gets the generic one. The
 * caller supplies the set of form fields it knows how to surface, so an entry
 * for an unknown field is ignored. Returns the inline errors keyed by field, or
 * null when no entry maps to a known field — the caller then falls back to its
 * generic toast.
 */

import { type TranslationKey, t } from "../i18n/index.ts";

interface ValidationEntry {
  loc: unknown[];
  type?: unknown;
}

const TYPE_KEY = new Map<string, TranslationKey>([
  ["missing", "common.fieldError.required"],
  ["string_too_short", "common.fieldError.tooShort"],
  ["string_too_long", "common.fieldError.tooLong"],
  ["greater_than", "common.fieldError.tooSmall"],
  ["greater_than_equal", "common.fieldError.tooSmall"],
  ["less_than_equal", "common.fieldError.tooLarge"],
  ["string_pattern_mismatch", "common.fieldError.badFormat"],
]);

export function fieldErrorsFromValidation<Field extends string>(
  body: unknown,
  fields: readonly Field[],
): Partial<Record<Field, string>> | null {
  if (typeof body !== "object" || body === null || !("errors" in body)) {
    return null;
  }
  const { errors } = body as { errors: unknown };
  if (!Array.isArray(errors)) {
    return null;
  }
  const known = new Set<string>(fields);
  const mapped: Partial<Record<Field, string>> = {};
  for (const entry of errors as ValidationEntry[]) {
    const field = entry.loc?.[entry.loc.length - 1];
    if (typeof field === "string" && known.has(field)) {
      const key = field as Field;
      if (mapped[key] === undefined) {
        const messageKey =
          typeof entry.type === "string" ? TYPE_KEY.get(entry.type) : undefined;
        mapped[key] = t(messageKey ?? "common.fieldError.invalid");
      }
    }
  }
  return Object.keys(mapped).length > 0 ? mapped : null;
}

/**
 * Whether a 422 `validation_error` body refuses a lone surrogate in the
 * request's `config` blob. The API refuses one in any request string with a
 * `string_unicode` entry (issue #4520); in `config` its `loc` is under
 * `["body", "config"]` (a bad key is named by its object). Typically half of
 * an emoji left behind by a copy-paste.
 */
export function refusesConfigLoneSurrogate(body: unknown): boolean {
  if (typeof body !== "object" || body === null || !("errors" in body)) {
    return false;
  }
  const { errors } = body as { errors: unknown };
  return (
    Array.isArray(errors) &&
    (errors as ValidationEntry[]).some(
      (entry) =>
        entry.type === "string_unicode" &&
        entry.loc?.[0] === "body" &&
        entry.loc?.[1] === "config",
    )
  );
}
