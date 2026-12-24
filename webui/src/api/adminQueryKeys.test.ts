// @vitest-environment node
// No DOM here, so the test skips the per-file DOM setup.
import { describe, expect, it } from "vitest";
import {
  ADMIN_COMMUNITIES_KEY,
  adminCommunitiesListKey,
  adminCommunitiesPickerKey,
} from "./adminQueryKeys.ts";

// The Communities page (list, limit=50) and the Audit community picker
// (limit=100) read the same endpoint. Under one shared key React Query would
// serve one the other's wrong-limit data, so the two builders must never
// collide, yet both must stay under the shared prefix so a single invalidate
// refreshes both.
describe("admin community query keys", () => {
  it.each([
    [
      "list",
      adminCommunitiesListKey(50, 0),
      [...ADMIN_COMMUNITIES_KEY, "list", { limit: 50, offset: 0 }],
    ],
    [
      "picker",
      adminCommunitiesPickerKey(100),
      [...ADMIN_COMMUNITIES_KEY, "picker", { limit: 100 }],
    ],
  ])("encodes the %s request shape", (_name, actual, expected) => {
    expect(actual).toEqual(expected);
  });

  it("the list and picker first-page keys are distinct", () => {
    expect(adminCommunitiesListKey(50, 0)).not.toEqual(
      adminCommunitiesPickerKey(100),
    );
  });

  it("distinguishes list pages by limit and offset", () => {
    expect(adminCommunitiesListKey(50, 0)).not.toEqual(
      adminCommunitiesListKey(50, 50),
    );
    expect(adminCommunitiesListKey(50, 0)).not.toEqual(
      adminCommunitiesListKey(100, 0),
    );
  });
});
