import { expect, type Page, test } from "@playwright/test";
import {
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

// A server in each state the dashboard's actions are drawn for: one button,
// plus a menu when more applies (WEBUI_SPEC.md 6.2). The widest pair is the
// held crashed server's: a disabled Start labelled Restart, and the menu.
function servers(communityId: string) {
  const base = {
    community_id: communityId,
    mc_edition: "java",
    mc_version: "1.21.6",
    server_type: "vanilla",
    config: {},
    memory_limit_mb: null,
    cpu_millis: null,
    game_port: 25565,
    join_hostname: null,
    bedrock_address: null,
    bedrock_port: null,
    observed_at: null,
    crash_reason: null,
    crash_detail: null,
    crash_not_restarted: false,
    final_snapshot_refusal: null,
    final_snapshot_failure: null,
    final_snapshot_failed_worker_id: null,
    working_set_condition: null,
    creation_incomplete: false,
    working_set_torn_worker_id: null,
    has_enabled_backup_schedule: false,
  };
  return [
    ["survival", "running", "running", "worker01"],
    ["creative", "stopped", "stopped", null],
    ["lobby", "stopped", "crashed", null],
    ["skyblock", "stopped", "stopped", "worker01"],
    ["hardcore", "stopped", "crashed", "worker01"],
    ["minigames", "running", "crashed", "worker01"],
  ].map(([name, desired, observed, worker], i) => ({
    ...base,
    id: `server-${i}`,
    name,
    slug: name,
    desired_state: desired,
    observed_state: observed,
    assigned_worker_id: worker,
  }));
}

// Sign a new community owner in, with the dashboard's list answered by the
// servers above. No Worker runs here, so the event stream's status and
// snapshot frames are dropped, which would patch the real state back in.
async function openDashboard(
  page: Page,
  request: Parameters<typeof registerUser>[0],
): Promise<string> {
  const owner = uniqueUser("actions");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Actions"),
  );
  await page.route(
    (url) => url.pathname === `/api/communities/${communityId}/servers`,
    (route) => route.fulfill({ json: servers(communityId) }),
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
  return communityId;
}

async function show(
  page: Page,
  communityId: string,
  language: string,
  view: "cards" | "table",
) {
  await page.evaluate(
    ([lang, mode]) => {
      localStorage.setItem("mcsd.lang", lang);
      localStorage.setItem("mcsd.dashboard.viewMode", mode);
    },
    [language, view],
  );
  await page.goto(`/communities/${communityId}`);
  await expect(page.getByRole("link", { name: "minigames" })).toBeVisible();
}

const MORE = {
  en: "More actions for survival",
  ja: "survival のその他の操作",
} as const;

// The table view's Actions cell holds its controls, inside the card, in a row
// it fills, and the page does not scroll sideways: at 1280, 1024 and 768 px,
// in either UI language. The open menu stays inside the window too.
test("the table view's server actions fit their cell", async ({
  page,
  request,
}) => {
  const communityId = await openDashboard(page, request);
  for (const language of ["en", "ja"] as const) {
    await show(page, communityId, language, "table");
    await expect(page.locator(".dashboard-table tbody tr")).toHaveCount(6);
    for (const width of [1280, 1024, 768]) {
      await page.setViewportSize({ width, height: 900 });
      const fit = await page.evaluate(() => {
        const card = document
          .querySelector(".dashboard-table")
          ?.getBoundingClientRect();
        const rows = Array.from(
          document.querySelectorAll(".dashboard-table tbody tr"),
        );
        return {
          pageScrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          outside: rows.flatMap((row) => {
            const cell = row.lastElementChild?.getBoundingClientRect();
            return Array.from(
              row.lastElementChild?.querySelectorAll("button") ?? [],
              (button) => ({
                name: `${row.firstElementChild?.textContent} ${button.textContent}`,
                r: button.getBoundingClientRect(),
              }),
            )
              .filter(
                ({ r }) =>
                  cell === undefined ||
                  card === undefined ||
                  r.left < cell.left ||
                  r.right > cell.right ||
                  r.top < cell.top ||
                  r.bottom > cell.bottom ||
                  r.right > card.right,
              )
              .map(({ name }) => name);
          }),
          short: rows
            .filter(
              (row) =>
                Math.abs(
                  (row.lastElementChild?.getBoundingClientRect().height ?? 0) -
                    row.getBoundingClientRect().height,
                ) > 0.5,
            )
            .map((row) => row.firstElementChild?.textContent),
        };
      });
      const at = `${language} ${width}px`;
      // Soft, so one run measures every language and width.
      expect
        .soft(fit.pageScrollWidth, `${at} page`)
        .toBeLessThanOrEqual(fit.innerWidth);
      expect.soft(fit.outside, `${at} controls outside`).toEqual([]);
      expect.soft(fit.short, `${at} cells shorter than the row`).toEqual([]);
    }
  }
  for (const language of ["en", "ja"] as const) {
    await show(page, communityId, language, "table");
    for (const width of [1280, 1024, 768]) {
      await page.setViewportSize({ width, height: 900 });
      const at = `${language} ${width}px`;
      await page.getByRole("button", { name: MORE[language] }).click();
      const menu = page.getByRole("menu");
      await expect(menu).toBeVisible();
      const open = await menu.evaluate((el) => ({
        pageScrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
        right: el.getBoundingClientRect().right,
      }));
      expect
        .soft(open.pageScrollWidth, `${at} page, menu open`)
        .toBeLessThanOrEqual(open.innerWidth);
      expect
        .soft(open.right, `${at} menu`)
        .toBeLessThanOrEqual(open.innerWidth);
      await page.keyboard.press("Escape");
      await expect(menu).toBeHidden();
    }
  }
});

// At 390 px the cards stay inside the window, and a card's button and its
// menu can both be used. The table view at that width is outside Section 8's
// range.
test("a server card's actions can be used at 390 px", async ({
  page,
  request,
}) => {
  const communityId = await openDashboard(page, request);
  await page.setViewportSize({ width: 390, height: 900 });
  for (const [language, stop, restart] of [
    ["en", "Stop survival", "Restart survival"],
    ["ja", "survival を停止", "survival を再起動"],
  ] as const) {
    await show(page, communityId, language, "cards");
    const fit = await page.evaluate(() => ({
      pageScrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect
      .soft(fit.pageScrollWidth, `${language} page`)
      .toBeLessThanOrEqual(fit.innerWidth);

    // A trial click checks the control is visible, enabled and not covered,
    // without sending the stop.
    await page.getByRole("button", { name: stop }).click({ trial: true });
    await page.getByRole("button", { name: MORE[language] }).click();
    const item = page.getByRole("menuitem", { name: restart });
    await item.click({ trial: true });
    const open = await item.evaluate((el) => ({
      pageScrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      right: el.getBoundingClientRect().right,
    }));
    expect
      .soft(open.pageScrollWidth, `${language} page, menu open`)
      .toBeLessThanOrEqual(open.innerWidth);
    expect
      .soft(open.right, `${language} menu item`)
      .toBeLessThanOrEqual(open.innerWidth);
  }
});
