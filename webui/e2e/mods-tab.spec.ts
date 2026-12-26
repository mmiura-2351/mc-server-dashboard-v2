import { expect, test } from "@playwright/test";
import {
  createServer,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

// The Mods tab fits the window from 768 px, the narrowest width the UI supports
// (WEBUI_SPEC.md Section 8): the toolbar wraps, and the table scrolls inside its
// card. The e2e stack has no plugin store, so the browser answers the server's
// read as a Fabric server and the plugin reads with three mods.
test("the Mods tab fits the window with mods installed", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("mods");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Mods"),
  );
  const token = await login(request, owner.username, owner.password);
  const { id: serverId } = await createServer(request, token, communityId);
  const serverPath = `/api/communities/${communityId}/servers/${serverId}`;
  await page.route(
    (url) => url.pathname === serverPath,
    async (route) => {
      const response = await route.fetch();
      const server = await response.json();
      await route.fulfill({
        response,
        json: { ...server, server_type: "fabric" },
      });
    },
  );
  const reads: Record<string, unknown> = {
    "/plugins": {
      plugins: ["Sodium", "Lithium", "Journey"].map((name, i) => ({
        id: `00000000-0000-4000-8000-00000000000${i}`,
        server_id: serverId,
        rel_path: `mods/${name}.jar`,
        filename: `${name}.jar`,
        display_name: name,
        description: null,
        loader_type: "mod",
        source: "modrinth",
        source_project_id: name,
        source_version_id: name,
        version_number: "1.2.3",
        checksum_sha512: null,
        size_bytes: 123456,
        enabled: true,
        installed_by: null,
        created_at: "2026-06-20T00:00:00Z",
        updated_at: "2026-06-20T00:00:00Z",
        mod_identifier: name.toLowerCase(),
        side: "both",
      })),
    },
    "/plugins/updates": { updates: [] },
    "/plugins/validate": {
      missing_deps: [],
      missing_catalog_deps: [],
      version_unsatisfied: [],
      conflicts: [],
      mc_mismatch: [],
    },
  };
  for (const [path, json] of Object.entries(reads)) {
    await page.route(
      (url) => url.pathname === serverPath + path,
      (route) => route.fulfill({ json }),
    );
  }

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/servers/${serverId}#plugins`);
  await expect(page.locator(".plugins-table tbody tr")).toHaveCount(3);
  const mrpack = page.getByRole("button", { name: "Download .mrpack" });
  await expect(mrpack).toBeVisible();
  const lastAction = page.locator(".plugins-table tbody button").last();
  for (const width of [768, 900, 1024]) {
    await page.setViewportSize({ width, height: 900 });
    // Soft, so one run measures every width.
    expect
      .soft(
        await page.evaluate(() => document.documentElement.scrollWidth),
        `${width}px page`,
      )
      .toBe(width);
    await expect.soft(mrpack, `${width}px`).toBeInViewport({ ratio: 1 });
    // The card's scroller reaches the end of a row, short of a part of a pixel:
    // it scrolls by whole ones.
    await lastAction.scrollIntoViewIfNeeded();
    await expect.soft(lastAction, `${width}px`).toBeInViewport({ ratio: 0.99 });
  }
});
