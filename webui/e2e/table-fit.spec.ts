import { expect, type Page, test } from "@playwright/test";
import {
  adminCredentials,
  adminToken,
  createServer,
  provisionCommunity,
  uniqueName,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// Five tables keep each cell's content in its cell, and the page no wider than
// the window, from 768 px, the narrowest width the UI supports (WEBUI_SPEC.md
// Section 8), in English and Japanese. The browser answers each table's read
// with long values: a 20-character name, a long join address, a long time zone
// and an IPv6 address. In the cards that scroll their table, the control Tab
// reaches shows whole. Each time in the Schedules table keeps its zone name,
// such as "GMT-5", on one line.

const NAME = "minecraft_builder_20";
const EMAIL = "minecraft.builder.twenty@mail.example.org";
const JOIN_HOSTNAME = "survival-world.minecraft-club.example.net";
const TIMEZONE = "America/Los_Angeles";
const IPV6 = "2001:db8:85a3:1f2e:8d4c:e7a2:5b1f:9c3e";
const AT = "2026-12-31T23:59:59Z";
const WIDTHS = [768, 1024, 1280];

// How far, in px, a cell's visible content runs into the cell beside it, for
// every pair of adjacent cells in the table. The content is its text and its
// elements, each cut to the boxes between it and the cell that clip it.
function overlaps(table: Element): string[] {
  const clipped = (rect: DOMRect, from: Element, cell: Element) => {
    let left = rect.left;
    let right = rect.right;
    for (let el: Element | null = from; el !== null; el = el.parentElement) {
      if (getComputedStyle(el).overflowX !== "visible") {
        const box = el.getBoundingClientRect();
        left = Math.max(left, box.left + el.clientLeft);
        right = Math.min(right, box.left + el.clientLeft + el.clientWidth);
      }
      if (el === cell) break;
    }
    return { left, right };
  };
  const content = (cell: Element) => {
    let left = Number.POSITIVE_INFINITY;
    let right = Number.NEGATIVE_INFINITY;
    const add = (rect: DOMRect, from: Element) => {
      if (rect.width === 0 || rect.height === 0) return;
      const box = clipped(rect, from, cell);
      if (box.right <= box.left) return;
      left = Math.min(left, box.left);
      right = Math.max(right, box.right);
    };
    const walker = document.createTreeWalker(
      cell,
      NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
    );
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node instanceof Text) {
        const range = document.createRange();
        range.selectNodeContents(node);
        for (const rect of range.getClientRects()) {
          add(rect, node.parentElement as Element);
        }
      } else if (
        node instanceof Element &&
        !node.classList.contains("col-resize-handle") &&
        getComputedStyle(node).display !== "inline"
      ) {
        add(node.getBoundingClientRect(), node.parentElement as Element);
      }
    }
    return { left, right };
  };
  const found: string[] = [];
  const headers = [...table.querySelectorAll("thead th")].map((th) =>
    (th.textContent ?? "").trim(),
  );
  for (const row of table.querySelectorAll("tr")) {
    const cells = [...row.children];
    for (let i = 0; i + 1 < cells.length; i++) {
      const a = cells[i].getBoundingClientRect();
      const b = cells[i + 1].getBoundingClientRect();
      const into = Math.max(
        content(cells[i]).right - b.left,
        a.right - content(cells[i + 1]).left,
      );
      if (into > 0.5) {
        found.push(
          `${headers[i] || `#${i + 1}`} | ${headers[i + 1] || `#${i + 2}`}: ${Math.round(into)} px`,
        );
      }
    }
  }
  return found;
}

// The Last run and Next run cells of the Schedules table whose zone name, the
// text after the cell's last space, runs over two lines.
function splitZones(table: Element): string[] {
  const found: string[] = [];
  for (const cell of table.querySelectorAll(
    "tbody td:nth-child(6), tbody td:nth-child(7)",
  )) {
    const tops: number[] = [];
    const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      for (let i = 0; i < (node.textContent ?? "").length; i++) {
        const range = document.createRange();
        range.setStart(node, i);
        range.setEnd(node, i + 1);
        tops.push(Math.round(range.getBoundingClientRect().top));
      }
    }
    const text = cell.textContent ?? "";
    if (new Set(tops.slice(text.search(/\S+$/))).size > 1) found.push(text);
  }
  return found;
}

async function check(page: Page, name: string, table: string) {
  await expect(page.locator(`${table} tbody tr`).first()).toBeVisible();
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    // Soft, so one run measures every table at every width.
    expect
      .soft(await page.locator(table).evaluate(overlaps), `${name} ${width}px`)
      .toEqual([]);
    expect
      .soft(
        await page.evaluate(() => document.documentElement.scrollWidth),
        `${name} ${width}px page`,
      )
      .toBeLessThanOrEqual(width);
  }
}

// Tab from the first control in the card, scrolled to its start, to the last:
// every control the focus reaches is whole inside the card's visible box.
async function checkFocus(page: Page, name: string, card: string) {
  const controls = page.locator(
    `${card} :is(button:not(:disabled), input:not(:disabled), a[href])`,
  );
  const count = await controls.count();
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    await page.locator(card).evaluate((box) => {
      box.scrollLeft = 0;
    });
    // In from the keyboard, as a user tabbing through the page arrives.
    await controls.first().focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab");
    const cut: string[] = [];
    let reached = 0;
    for (let i = 0; i <= count; i++) {
      const found = await page.locator(card).evaluate((box) => {
        const control = document.activeElement;
        if (control === null || !box.contains(control)) return null;
        const b = box.getBoundingClientRect();
        const left = b.left + box.clientLeft;
        const right = left + box.clientWidth;
        const r = control.getBoundingClientRect();
        if (r.left >= left - 1 && r.right <= right + 1) return "";
        const shown = Math.min(r.right, right) - Math.max(r.left, left);
        return `${(control.textContent ?? "").trim() || control.tagName}: ${Math.max(0, Math.round(shown))} of ${Math.round(r.width)} px`;
      });
      if (found === null) break;
      reached += 1;
      if (found !== "") cut.push(found);
      await page.keyboard.press("Tab");
    }
    expect.soft(reached, `${name} ${width}px controls reached`).toBe(count);
    expect.soft(cut, `${name} ${width}px focus`).toEqual([]);
  }
}

for (const lang of ["en", "ja"] as const) {
  test.describe(lang, () => {
    test.use({ locale: lang === "ja" ? "ja-JP" : "en-US" });

    test("five tables keep each cell's content in its cell", async ({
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
        uniqueName("Tables"),
      );
      const { id: serverId } = await createServer(request, token, communityId);
      const serversPath = `/api/communities/${communityId}/servers`;
      const serverPath = `${serversPath}/${serverId}`;

      await page.route(
        (url) => url.pathname === serversPath,
        async (route) => {
          if (route.request().method() !== "GET") return route.fallback();
          const response = await route.fetch();
          const servers = (await response.json()) as object[];
          await route.fulfill({
            response,
            json: servers.map((s) => ({
              ...s,
              name: NAME,
              join_hostname: JOIN_HOSTNAME,
            })),
          });
        },
      );
      const reads: Record<string, unknown> = {
        "/backups": {
          backups: [
            ["manual", "healthy"],
            ["scheduled", "unreadable"],
            ["uploaded", "quarantined"],
          ].map(([source, health], i) => ({
            id: `00000000-0000-4000-8000-00000000000${i}`,
            server_id: serverId,
            created_at: AT,
            created_by: adminId,
            created_by_username: NAME,
            health,
            size_bytes: 1234567890,
            source,
          })),
        },
        "/schedules": [
          ["restart", "0 4 * * *", TIMEZONE, AT],
          ["command", "30 23 * * 1,3,5", TIMEZONE, AT],
          ["backup", "15 */6 * * *", TIMEZONE, AT],
          // 04:00 in New York: a one-digit hour leaves room for the start of
          // the zone name on the time's line.
          ["restart", "0 4 * * *", "America/New_York", "2027-01-02T09:00:00Z"],
        ].map(([action, cron, timezone, at], i) => ({
          id: `00000000-0000-4000-8000-00000000001${i}`,
          server_id: serverId,
          name: NAME,
          action,
          command: action === "command" ? "say hello" : null,
          cron,
          interval_seconds: null,
          timezone,
          enabled: true,
          only_when_running: null,
          last_run_at: at,
          next_run_at: at,
          created_at: AT,
          created_by: adminId,
          updated_at: AT,
          warning_steps: [],
        })),
        "/sessions": {
          sessions: [AT, null].map((ended, i) => ({
            id: `00000000-0000-4000-8000-00000000002${i}`,
            source: "java",
            hostname: JOIN_HOSTNAME,
            player_ip: IPV6,
            player_uuid: null,
            username: NAME,
            started_at: AT,
            ended_at: ended,
          })),
        },
      };
      for (const [path, json] of Object.entries(reads)) {
        await page.route(
          (url) => url.pathname === serverPath + path,
          (route) =>
            route.request().method() === "GET"
              ? route.fulfill({ json })
              : route.fallback(),
        );
      }
      await page.route(
        (url) => url.pathname === "/api/admin/users",
        (route) =>
          route.request().method() === "GET"
            ? route.fulfill({
                json: {
                  total: 2,
                  users: [true, false].map((yes, i) => ({
                    id: `00000000-0000-4000-8000-00000000003${i}`,
                    username: NAME,
                    email: EMAIL,
                    active: yes,
                    is_platform_admin: yes,
                    created_at: AT,
                  })),
                },
              })
            : route.fallback(),
      );

      await page.goto("/login");
      await page.evaluate(() => localStorage.setItem("mcsd.lang", "en"));
      await signIn(page, adminCredentials.username, adminCredentials.password);
      await page.evaluate((l) => {
        localStorage.setItem("mcsd.lang", l);
        localStorage.setItem("mcsd.dashboard.viewMode", "table");
      }, lang);

      const detail = `/communities/${communityId}/servers/${serverId}`;
      await page.goto(`/communities/${communityId}`);
      await check(page, "Dashboard", ".dashboard-table table");
      await page.goto(`${detail}#backups`);
      await check(page, "Backups", ".backups-table table");
      await checkFocus(page, "Backups", ".backups-table");
      await page.goto(`${detail}#schedules`);
      await check(page, "Schedules", ".schedules-table table");
      for (const width of WIDTHS) {
        await page.setViewportSize({ width, height: 900 });
        expect
          .soft(
            await page.locator(".schedules-table table").evaluate(splitZones),
            `Schedules ${width}px zone names`,
          )
          .toEqual([]);
      }
      await checkFocus(page, "Schedules", ".schedules-table");
      await page.goto(`${detail}#players`);
      await check(page, "Players", "table.sessions-table");
      await page.goto("/admin/users");
      await check(page, "Admin Users", ".admin-users table");
      await checkFocus(page, "Admin Users", ".admin-users .users-table");
    });
  });
}
