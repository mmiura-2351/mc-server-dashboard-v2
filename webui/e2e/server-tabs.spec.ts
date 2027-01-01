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

// At 768 px, the narrowest width the UI supports (WEBUI_SPEC.md Section 8),
// the server page in Japanese keeps each tab label on one line and the page no
// wider than the window. The browser answers the server's read as a Paper
// server, which has all eight tabs.
test("the server tabs keep each label on one line at 768 px in Japanese", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("tabs");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Tabs"),
  );
  const token = await login(request, owner.username, owner.password);
  const { id: serverId } = await createServer(request, token, communityId);
  await page.route(
    (url) =>
      url.pathname === `/api/communities/${communityId}/servers/${serverId}`,
    async (route) => {
      const response = await route.fetch();
      const server = await response.json();
      await route.fulfill({
        response,
        json: { ...server, server_type: "paper" },
      });
    },
  );

  await signIn(page, owner.username, owner.password);
  await page.evaluate(() => localStorage.setItem("mcsd.lang", "ja"));
  await page.setViewportSize({ width: 768, height: 900 });
  await page.goto(`/communities/${communityId}/servers/${serverId}`);
  const tabs = page.locator(".tabs [role=tab]");
  await expect(tabs).toHaveCount(8);
  await expect(tabs.last()).toHaveText("設定");

  const fit = await page.evaluate(() => ({
    pageScrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    wrapped: Array.from(document.querySelectorAll(".tabs [role=tab]"))
      .filter((tab) => {
        const range = document.createRange();
        range.selectNodeContents(tab);
        const tops = Array.from(range.getClientRects(), (r) =>
          Math.round(r.top),
        );
        return new Set(tops).size > 1;
      })
      .map((tab) => tab.textContent),
  }));
  expect.soft(fit.wrapped, "labels on more than one line").toEqual([]);
  expect(fit.pageScrollWidth, "page").toBeLessThanOrEqual(fit.innerWidth);
});
