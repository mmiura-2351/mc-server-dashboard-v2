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

// The server page's head keeps every action inside the window while a stop
// still holds the server, which adds the release note beside Start. At 768
// px, the narrowest width the UI supports (WEBUI_SPEC.md Section 8), at 901
// px, the narrowest the full sidebar is shown at, and at 960 and 1024 px, in
// either UI language. Held twice: plainly, and after final snapshots that met
// the end of the host's session, which adds the release button, the widest
// row the head has. No Worker runs here, so the browser answers the server's
// read with it held, and keeps the event streams from patching the real state
// back in.
test("the server head fits the window while a stop holds the server", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("head");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Head"),
  );
  const token = await login(request, owner.username, owner.password);
  const { id: serverId } = await createServer(request, token, communityId);
  let held: Record<string, unknown> = {};
  await page.route(
    (url) =>
      url.pathname === `/api/communities/${communityId}/servers/${serverId}`,
    async (route) => {
      const response = await route.fetch();
      const server = await response.json();
      await route.fulfill({
        response,
        json: {
          ...server,
          name: "Sakura SMP",
          desired_state: "stopped",
          observed_state: "stopped",
          assigned_worker_id: "0f0e0d0c-0b0a-4908-8706-050403020100",
          ...held,
        },
      });
    },
  );
  await page.routeWebSocket(/\/events(\?|$)/, (ws) => {
    const server = ws.connectToServer();
    server.onMessage((message) => {
      if (!/"stream":\s*"(status|snapshot)"/.test(String(message))) {
        ws.send(message);
      }
    });
  });

  await signIn(page, owner.username, owner.password);
  for (const language of ["en", "ja"]) {
    await page.evaluate(
      (lang) => localStorage.setItem("mcsd.lang", lang),
      language,
    );
    for (const [variant, fields] of [
      ["held", {}],
      ["session ended", { final_snapshot_failure: "session_ended" }],
    ] as const) {
      held = fields;
      await page.goto(`/communities/${communityId}/servers/${serverId}`);
      await expect(page.locator(".page-head .start-held")).toBeVisible();
      await expect(page.locator(".page-head .btn.danger")).toHaveCount(
        variant === "held" ? 0 : 1,
      );
      for (const width of [768, 901, 960, 1024]) {
        await page.setViewportSize({ width, height: 900 });
        const fit = await page.evaluate(() => ({
          pageScrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          outside: Array.from(
            document.querySelectorAll(".page-head .actions > *"),
            (el) => ({ text: el.textContent, r: el.getBoundingClientRect() }),
          )
            .filter(({ r }) => r.left < 0 || r.right > window.innerWidth)
            .map(({ text }) => text),
        }));
        const at = `${language} ${variant} ${width}px`;
        // Soft, so one run measures every language, variant and width.
        expect
          .soft(fit.pageScrollWidth, `${at} page`)
          .toBeLessThanOrEqual(fit.innerWidth);
        expect.soft(fit.outside, `${at} actions outside`).toEqual([]);
      }
    }
  }
});
