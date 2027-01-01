/// <reference types="node" />
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

/**
 * The values of an `enum.Enum` in the API's source, read from it rather than
 * mirrored here, so a value the API adds reaches every test that iterates them.
 * `file` is relative to the API's package directory.
 */
export function apiEnumValues(file: string, name: string): string[] {
  const source = readFileSync(
    resolve(
      import.meta.dirname,
      "../../../api/src/mc_server_dashboard_api",
      file,
    ),
    "utf8",
  );
  // The class body: its blank and indented lines, up to the next top-level one.
  const body = source.match(
    new RegExp(`^class ${name}\\(enum\\.Enum\\):\\n((?:(?: .*)?\\n)+)`, "m"),
  )?.[1];
  if (body === undefined) {
    throw new Error(`no enum ${name} in ${file}`);
  }
  const values = [...body.matchAll(/^ {4}[A-Z_]+ = "([^"]*)"$/gm)].map(
    ([, value]) => value,
  );
  // Every member is read: one the pattern missed would go unchecked.
  const members = body.match(/^ {4}[A-Z_]+ = /gm)?.length ?? 0;
  if (values.length === 0 || values.length !== members) {
    throw new Error(`read ${values.length} of ${members} members of ${name}`);
  }
  return values;
}
