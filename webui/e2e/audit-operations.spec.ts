import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, test } from "@playwright/test";
import {
  adminCredentials,
  adminToken,
  provisionCommunity,
  uniqueName,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// In Japanese, both audit logs show each operation's label whole, from 768 px,
// the narrowest width the UI supports (WEBUI_SPEC.md Section 8), so no two
// operations look the same. Japanese puts the verb last: a label cut short
// loses the word that tells two operations apart. The browser answers each
// log's read with one row for each operation the API records.

// The operation codes of the API's own list (operations.py), read from its
// source rather than mirrored here. The other constants are target types,
// which have no ":".
function apiOperations(): string[] {
  const source = readFileSync(
    resolve(
      import.meta.dirname,
      "../../api/src/mc_server_dashboard_api/audit/domain/operations.py",
    ),
    "utf8",
  );
  const constants = [...source.matchAll(/^[A-Z_]+: Final = "(.*)"$/gm)];
  // Every constant is read: one the pattern missed would go unchecked.
  expect(constants).toHaveLength(source.match(/: Final = /g)?.length ?? 0);
  return constants.map(([, value]) => value).filter((v) => v.includes(":"));
}

test.use({ locale: "ja-JP" });

test("the audit logs show each operation's label whole in Japanese", async ({
  page,
  request,
}) => {
  const token = await adminToken(request);
  const me = await request.get(`${API_URL}/api/users/me`, {
    headers: { authorization: `Bearer ${token}` },
  });
  const { id: adminId } = await me.json();
  const { id: communityId } = await provisionCommunity(
    request,
    adminId,
    uniqueName("Audit"),
  );
  const operations = apiOperations();
  const records = operations.map((operation, i) => ({
    id: `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`,
    actor_id: adminId,
    actor_username: adminCredentials.username,
    community_id: communityId,
    community_name: "Audit",
    created_at: "2026-12-31T23:59:59Z",
    operation,
    outcome: "success",
    target_id: null,
    target_name: null,
    target_type: null,
  }));
  await page.route(
    (url) =>
      url.pathname === "/api/audit" ||
      url.pathname === `/api/communities/${communityId}/audit`,
    (route) =>
      route.request().method() === "GET"
        ? route.fulfill({ json: { records } })
        : route.fallback(),
  );

  await page.goto("/login");
  await page.evaluate(() => localStorage.setItem("mcsd.lang", "en"));
  await signIn(page, adminCredentials.username, adminCredentials.password);
  await page.evaluate(() => localStorage.setItem("mcsd.lang", "ja"));

  for (const [log, path] of [
    ["Community", `/communities/${communityId}/settings#audit`],
    ["Global", "/admin/audit"],
  ]) {
    await page.goto(path);
    await expect(page.locator(".audit table.data tbody tr")).toHaveCount(
      operations.length,
    );
    for (const width of [768, 1024, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      // Each row's Operation cell, third from the end in both logs: its text,
      // and whether any of it runs past the cell.
      const cells = await page
        .locator(".audit table.data tbody tr")
        .evaluateAll((rows) =>
          rows.map((row) => {
            const cell = row.children[row.children.length - 3];
            return {
              text: cell.textContent ?? "",
              cut: cell.scrollWidth > cell.clientWidth,
            };
          }),
        );
      // Soft, so one run measures both logs at every width.
      expect
        .soft(
          cells.filter((c) => c.cut).map((c) => c.text),
          `${log} ${width}px cut`,
        )
        .toEqual([]);
      expect
        .soft(
          new Set(cells.map((c) => c.text)).size,
          `${log} ${width}px distinct`,
        )
        .toBe(operations.length);
    }
  }
});
