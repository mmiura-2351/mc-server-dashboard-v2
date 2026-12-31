import { expect, test } from "@playwright/test";
import {
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// The drag-and-drop suites run only with MCD_E2E_HAS_WORKER=1, which neither
// scripts/run_webui_e2e.sh nor CI sets.
const HAS_WORKER = process.env.MCD_E2E_HAS_WORKER === "1";

// Create a user, community, and server, and return the IDs and credentials
// needed to drive the UI and clean up via the API.
async function setupServer(
  request: import("@playwright/test").APIRequestContext,
) {
  const owner = uniqueUser("filebrowser");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("FileBrowser"),
  );
  const token = await login(request, owner.username, owner.password);

  // Created over the API, which still checks the version against the real
  // catalog.
  const res = await request.post(
    `${API_URL}/api/communities/${communityId}/servers`,
    {
      headers: { authorization: `Bearer ${token}` },
      data: {
        name: uniqueName("dnd-test").toLowerCase(),
        server_type: "vanilla",
        mc_edition: "java",
        mc_version: "1.21.6",
        execution_backend: "container",
        // game_port omitted: the API auto-allocates a free in-range port, so
        // setups never collide on the global port space.
        eula_accepted: true,
      },
    },
  );
  expect(res.status(), await res.text()).toBe(201);
  const server = await res.json();

  return { owner, communityId, serverId: server.id, token };
}

async function openFilesBrowser(
  page: import("@playwright/test").Page,
  communityId: string,
  serverId: string,
) {
  await page.goto(`/communities/${communityId}/servers/${serverId}`);
  await page.getByRole("tab", { name: /Files/ }).click();
  // The file tree container may show loading, empty, or a listing.
  await expect(page.locator(".file-tree")).toBeVisible();
}

async function uploadFile(
  request: import("@playwright/test").APIRequestContext,
  communityId: string,
  serverId: string,
  token: string,
  fileName: string,
  content: string,
) {
  const form = new FormData();
  form.append("file", new Blob([content], { type: "text/plain" }), fileName);
  const res = await request.post(
    `${API_URL}/api/communities/${communityId}/servers/${serverId}/files/upload?path=&extract=false`,
    {
      headers: { authorization: `Bearer ${token}` },
      multipart: {
        file: {
          name: fileName,
          mimeType: "text/plain",
          buffer: Buffer.from(content),
        },
      },
    },
  );
  expect(res.ok(), await res.text()).toBeTruthy();
}

async function deleteFile(
  request: import("@playwright/test").APIRequestContext,
  communityId: string,
  serverId: string,
  token: string,
  path: string,
) {
  await request.delete(
    `${API_URL}/api/communities/${communityId}/servers/${serverId}/files?path=${encodeURIComponent(path)}`,
    { headers: { authorization: `Bearer ${token}` } },
  );
}

// Dispatch a synthetic drop event on the file tree with the given file:
// Playwright cannot drag one in from outside the browser.
async function dropFileOnTree(
  page: import("@playwright/test").Page,
  fileName: string,
  content: string,
) {
  await page.evaluate(
    ({ fileName, content }) => {
      const file = new File([content], fileName, { type: "text/plain" });
      const dt = new DataTransfer();
      dt.items.add(file);

      const dropZone = document.querySelector(".file-tree");
      if (!dropZone) throw new Error("drop zone not found");

      dropZone.dispatchEvent(
        new DragEvent("dragenter", { bubbles: true, dataTransfer: dt }),
      );
      dropZone.dispatchEvent(
        new DragEvent("drop", { bubbles: true, dataTransfer: dt }),
      );
    },
    { fileName, content },
  );
}

// During a bulk download the toolbar keeps the selection count on one line at
// 768 px, the narrowest width the UI supports (WEBUI_SPEC.md Section 8), in
// either UI language, and does not widen the page. The browser answers the
// listing itself, so the server needs none of these files, and holds the
// download unanswered, which keeps the progress label up.
test("the bulk toolbar keeps the selection count on one line at 768 px", async ({
  page,
  request,
}) => {
  const { owner, communityId, serverId } = await setupServer(request);
  await page.route(
    (url) =>
      url.pathname.endsWith(`/servers/${serverId}/files`) &&
      url.searchParams.get("list") === "true",
    (route) =>
      route.fulfill({
        json: {
          path: "",
          truncated: false,
          entries: [
            { name: "a.txt", kind: "file", size: 10 },
            { name: "b.txt", kind: "file", size: 10 },
          ],
        },
      }),
  );
  await page.route(
    (url) => url.pathname.endsWith(`/servers/${serverId}/files/download`),
    () => {},
  );

  await page.setViewportSize({ width: 768, height: 900 });
  await signIn(page, owner.username, owner.password);
  for (const [language, tab, download] of [
    ["en", "Files", "Download selected"],
    ["ja", "ファイル", "選択項目をダウンロード"],
  ]) {
    await page.evaluate(
      (lang) => localStorage.setItem("mcsd.lang", lang),
      language,
    );
    await page.goto(`/communities/${communityId}/servers/${serverId}`);
    await page.getByRole("tab", { name: tab }).click();
    await page.getByRole("checkbox", { name: "a.txt" }).click();
    await page.getByRole("checkbox", { name: "b.txt" }).click();
    await page.getByRole("button", { name: download }).click();
    await expect(page.locator(".bulk-progress")).toBeVisible();
    const fit = await page.evaluate(() => {
      const toolbar = document.querySelector(".files-toolbar") as Element;
      const count = document.querySelector(".files-selected-count") as Node;
      const range = document.createRange();
      range.selectNodeContents(count);
      return {
        countLines: new Set(
          Array.from(range.getClientRects(), (r) => Math.round(r.top)),
        ).size,
        toolbarScrollWidth: toolbar.scrollWidth,
        toolbarClientWidth: toolbar.clientWidth,
        pageScrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
      };
    });
    // Soft, so one run measures both languages.
    expect.soft(fit.countLines, `${language} count lines`).toBe(1);
    expect
      .soft(fit.toolbarScrollWidth, `${language} toolbar`)
      .toBeLessThanOrEqual(fit.toolbarClientWidth);
    expect
      .soft(fit.pageScrollWidth, `${language} page`)
      .toBeLessThanOrEqual(fit.innerWidth);
  }
});

// The Files context menu is fixed at the pointer, so it has to be kept inside
// the window wherever it opens. The browser answers the listing itself, so the
// server needs none of these files: 11 files and, last, a .zip, whose menu has
// the most items.
async function openStubbedFilesAt(
  page: import("@playwright/test").Page,
  request: import("@playwright/test").APIRequestContext,
) {
  const { owner, communityId, serverId } = await setupServer(request);
  const entries = [
    ...Array.from({ length: 11 }, (_, i) => ({
      name: `file-${String(i + 1).padStart(2, "0")}.txt`,
      kind: "file",
      size: 10,
    })),
    { name: "zz-archive.zip", kind: "file", size: 10 },
  ];
  await page.route(
    (url) =>
      url.pathname.endsWith(`/servers/${serverId}/files`) &&
      url.searchParams.get("list") === "true",
    (route) => route.fulfill({ json: { path: "", truncated: false, entries } }),
  );
  await signIn(page, owner.username, owner.password);
  return async (width: number, height: number) => {
    await page.setViewportSize({ width, height });
    await page.goto(`/communities/${communityId}/servers/${serverId}`);
    await page.getByRole("tab", { name: "Files" }).click();
    await expect(page.locator(".file-row")).toHaveCount(entries.length);
    return page.locator(".file-row");
  };
}

// The open menu's items that are not wholly inside the window.
async function menuItemsOutsideWindow(page: import("@playwright/test").Page) {
  await expect(page.locator(".file-context-menu")).toBeVisible();
  return page.evaluate(() =>
    Array.from(
      document.querySelectorAll(".file-context-menu [role=menuitem]"),
      (item) => ({ name: item.textContent, r: item.getBoundingClientRect() }),
    )
      .filter(
        ({ r }) =>
          r.top < 0 ||
          r.left < 0 ||
          r.bottom > window.innerHeight ||
          r.right > window.innerWidth,
      )
      .map(({ name }) => name),
  );
}

const MENU_VIEWPORTS = [
  [1280, 720],
  [1366, 768],
] as const;

test("the Files context menu opens inside the window on every row", async ({
  page,
  request,
}) => {
  const openFilesAt = await openStubbedFilesAt(page, request);
  for (const [width, height] of MENU_VIEWPORTS) {
    const rows = await openFilesAt(width, height);
    // The end of the page puts the last row lowest in the window.
    await page.evaluate(() =>
      window.scrollTo(0, document.documentElement.scrollHeight),
    );
    for (let i = 0; i < (await rows.count()); i++) {
      const row = rows.nth(i);
      await row.click({ button: "right" });
      expect
        .soft(await menuItemsOutsideWindow(page), `${width}x${height} row ${i}`)
        .toEqual([]);
      await page.keyboard.press("Escape");
      await expect(page.locator(".file-context-menu")).toHaveCount(0);
      await row.locator(".file-name").focus();
      await page.keyboard.press("Shift+F10");
      expect
        .soft(
          await menuItemsOutsideWindow(page),
          `${width}x${height} row ${i} Shift+F10`,
        )
        .toEqual([]);
      await page.keyboard.press("Escape");
      await expect(page.locator(".file-context-menu")).toHaveCount(0);
    }
  }
});

test("the Files context menu opened at a row's right end stays inside the window", async ({
  page,
  request,
}) => {
  const openFilesAt = await openStubbedFilesAt(page, request);
  for (const [width, height] of MENU_VIEWPORTS) {
    const row = (await openFilesAt(width, height)).first();
    const box = await row.boundingBox();
    if (box === null) throw new Error("first row has no box");
    await row.click({
      button: "right",
      position: { x: box.width - 1, y: box.height / 2 },
    });
    expect
      .soft(await menuItemsOutsideWindow(page), `${width}x${height}`)
      .toEqual([]);
  }
});

// A toast shows over the Files context menu, so the menu has to open clear of
// the toast stack at the window's bottom right. It is opened on the last row's
// right end with the Copy toast showing, then with an error toast showing: a
// paste of a file only the stubbed listing holds fails, and an error stays.
async function expectLastRowMenuClearOfToasts(
  page: import("@playwright/test").Page,
  request: import("@playwright/test").APIRequestContext,
  width: number,
  height: number,
) {
  const rows = await (await openStubbedFilesAt(page, request))(width, height);
  const openLastRowMenu = async () => {
    await page.evaluate(() =>
      window.scrollTo(0, document.documentElement.scrollHeight),
    );
    const box = await rows.last().boundingBox();
    if (box === null) throw new Error("last row has no box");
    // Inside its rounded top right corner: a toast covers the rest of the
    // row's right end.
    await rows.last().click({
      button: "right",
      position: { x: box.width - 6, y: 6 },
    });
    await expect(page.locator(".file-context-menu")).toBeVisible();
  };
  // The items whose centre is under another element, such as a toast.
  const coveredItems = () =>
    page.evaluate(() =>
      Array.from(
        document.querySelectorAll(".file-context-menu [role=menuitem]"),
        (item) => {
          const r = item.getBoundingClientRect();
          const at = document.elementFromPoint(
            r.left + r.width / 2,
            r.top + r.height / 2,
          );
          return at === item ? null : item.textContent;
        },
      ).filter((name) => name !== null),
    );

  await rows.first().click({ button: "right" });
  await page.getByRole("menuitem", { name: "Copy" }).click();
  await openLastRowMenu();
  expect.soft(await coveredItems(), "Copy toast").toEqual([]);
  const copied = page.locator(".toast.success");
  await expect(copied).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(copied).toBeHidden();

  await rows.first().click({ button: "right" });
  await page.getByRole("menuitem", { name: "Paste" }).click();
  await page.getByRole("button", { name: "Overwrite" }).click();
  await expect(page.locator(".toast.error")).toBeVisible();
  await openLastRowMenu();
  expect.soft(await coveredItems(), "error toast").toEqual([]);
}

test("the Files context menu at the last row's right end opens clear of a toast", async ({
  page,
  request,
}) => {
  await expectLastRowMenuClearOfToasts(page, request, 1280, 720);
});

test("the Files context menu on the last row opens clear of a toast at 390 px wide", async ({
  page,
  request,
}) => {
  await expectLastRowMenuClearOfToasts(page, request, 390, 844);
});

// A 64-character username, the most the API accepts, in a History drawer row
// leaves both of the row's buttons inside the dialog, which does not scroll
// sideways, in either UI language. The browser answers the listing, the file
// and its history, so the server needs none of them. "W" is the widest Latin
// letter. Of the file operations, a rollback has the longest label in English
// and an upload in Japanese.
test("a History row with a 64-character username fits the dialog", async ({
  page,
  request,
}) => {
  const { owner, communityId, serverId } = await setupServer(request);
  const username = "W".repeat(64);
  await page.route(
    (url) => url.pathname.endsWith(`/servers/${serverId}/files`),
    (route) =>
      route.fulfill({
        json:
          new URL(route.request().url()).searchParams.get("list") === "true"
            ? {
                path: "",
                truncated: false,
                entries: [{ name: "a.txt", kind: "file", size: 3 }],
              }
            : { path: "a.txt", content_base64: "aGkK" },
      }),
  );
  const origin = {
    size: 3,
    changed_by: "0b6f3c1e-1111-4222-8333-944455556666",
    changed_by_username: username,
  };
  await page.route(
    (url) => url.pathname.endsWith(`/servers/${serverId}/files/history`),
    (route) =>
      route.fulfill({
        json: {
          path: "a.txt",
          versions: [
            {
              version_id: "01750939200000000000-b2c3d4e5",
              operation: "file:rollback",
              ...origin,
            },
            {
              version_id: "01750852800000000000-a1b2c3d4",
              operation: "file:upload",
              ...origin,
            },
          ],
        },
      }),
  );

  await signIn(page, owner.username, owner.password);
  for (const width of [1280, 768]) {
    await page.setViewportSize({ width, height: 900 });
    for (const [language, tab, history, title] of [
      ["en", "Files", "History", "Version history"],
      ["ja", "ファイル", "履歴", "バージョン履歴"],
    ]) {
      await page.evaluate(
        (lang) => localStorage.setItem("mcsd.lang", lang),
        language,
      );
      await page.goto(`/communities/${communityId}/servers/${serverId}`);
      await page.getByRole("tab", { name: tab }).click();
      await page.locator(".file-name", { hasText: "a.txt" }).click();
      await page.getByRole("button", { name: history, exact: true }).click();
      const dialog = page.getByRole("dialog", { name: title });
      await expect(dialog.locator(".files-history-row")).toHaveCount(2);
      const fit = await dialog.evaluate((d) => {
        const body = d.querySelector(".modal-body") as HTMLElement;
        const box = body.getBoundingClientRect();
        const right = box.left + body.clientWidth;
        return {
          scrollWidth: body.scrollWidth,
          clientWidth: body.clientWidth,
          // Both buttons of each row: two rows, with the rollback permission.
          buttons: d.querySelectorAll(".files-history-row .btn").length,
          outside: Array.from(
            d.querySelectorAll(".files-history-row .btn"),
            (b) => ({ name: b.textContent, r: b.getBoundingClientRect() }),
          )
            .filter(({ r }) => r.left < box.left || r.right > right)
            .map(({ name }) => name),
        };
      });
      // Soft, so one run measures every width and language.
      const at = `${width}px ${language}`;
      expect.soft(fit.buttons, `${at} buttons`).toBe(4);
      expect
        .soft(fit.scrollWidth, `${at} dialog body`)
        .toBeLessThanOrEqual(fit.clientWidth);
      expect.soft(fit.outside, `${at} buttons outside`).toEqual([]);
    }
  }
});

test.describe("file browser drag-and-drop upload", () => {
  test.skip(
    !HAS_WORKER,
    "requires MCD_E2E_HAS_WORKER=1 (worker-assigned server)",
  );

  test("drag-and-drop file upload works", async ({ page, request }) => {
    const { owner, communityId, serverId, token } = await setupServer(request);
    await signIn(page, owner.username, owner.password);
    await openFilesBrowser(page, communityId, serverId);

    await dropFileOnTree(page, "e2e-dnd-test.txt", "hello");

    await expect(page.locator("text=e2e-dnd-test.txt")).toBeVisible({
      timeout: 15_000,
    });

    await deleteFile(request, communityId, serverId, token, "e2e-dnd-test.txt");
  });

  test("drag-and-drop ZIP file upload works", async ({ page, request }) => {
    const { owner, communityId, serverId, token } = await setupServer(request);
    await signIn(page, owner.username, owner.password);
    await openFilesBrowser(page, communityId, serverId);

    await page.evaluate(() => {
      // Minimal ZIP file bytes (empty archive).
      const zipBytes = new Uint8Array([
        0x50, 0x4b, 0x05, 0x06, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        0, 0,
      ]);
      const file = new File([zipBytes], "e2e-dnd-test.zip", {
        type: "application/zip",
      });
      const dt = new DataTransfer();
      dt.items.add(file);

      const dropZone = document.querySelector(".file-tree");
      if (!dropZone) throw new Error("drop zone not found");

      dropZone.dispatchEvent(
        new DragEvent("dragenter", { bubbles: true, dataTransfer: dt }),
      );
      dropZone.dispatchEvent(
        new DragEvent("drop", { bubbles: true, dataTransfer: dt }),
      );
    });

    await expect(page.locator("text=e2e-dnd-test.zip")).toBeVisible({
      timeout: 15_000,
    });

    await deleteFile(request, communityId, serverId, token, "e2e-dnd-test.zip");
  });
});

test.describe("file browser drag-and-drop overwrite", () => {
  test.skip(
    !HAS_WORKER,
    "requires MCD_E2E_HAS_WORKER=1 (worker-assigned server)",
  );

  test("overwrites the file when user confirms", async ({ page, request }) => {
    const { owner, communityId, serverId, token } = await setupServer(request);
    await signIn(page, owner.username, owner.password);

    await uploadFile(
      request,
      communityId,
      serverId,
      token,
      "ow-confirm.txt",
      "original",
    );

    await openFilesBrowser(page, communityId, serverId);
    await expect(page.locator("text=ow-confirm.txt")).toBeVisible({
      timeout: 15_000,
    });

    await dropFileOnTree(page, "ow-confirm.txt", "updated");

    await expect(page.locator(".modal")).toBeVisible({ timeout: 10_000 });
    await page
      .locator(".modal button")
      .filter({ hasText: /Overwrite|上書き/ })
      .click();

    await expect(page.locator(".modal")).not.toBeVisible({ timeout: 5_000 });
    await expect(page.locator("text=ow-confirm.txt")).toBeVisible();

    await deleteFile(request, communityId, serverId, token, "ow-confirm.txt");
  });

  test("skips the file when user clicks skip", async ({ page, request }) => {
    const { owner, communityId, serverId, token } = await setupServer(request);
    await signIn(page, owner.username, owner.password);

    await uploadFile(
      request,
      communityId,
      serverId,
      token,
      "ow-skip.txt",
      "original",
    );

    await openFilesBrowser(page, communityId, serverId);
    await expect(page.locator("text=ow-skip.txt")).toBeVisible({
      timeout: 15_000,
    });

    await dropFileOnTree(page, "ow-skip.txt", "should-be-skipped");

    await expect(page.locator(".modal")).toBeVisible({ timeout: 10_000 });
    await page
      .locator(".modal button")
      .filter({ hasText: /Skip|スキップ/ })
      .click();

    await expect(page.locator(".modal")).not.toBeVisible({ timeout: 5_000 });

    await deleteFile(request, communityId, serverId, token, "ow-skip.txt");
  });
});
