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

// The file browser requires a worker-assigned server — skip in environments
// that only run the API (the default CI setup). Set MCD_E2E_HAS_WORKER=1 to
// enable.
const HAS_WORKER = process.env.MCD_E2E_HAS_WORKER === "1";

// Helper: create a user, community, and server for file-browser tests. Returns
// the IDs and credentials needed to drive the UI and clean up via API.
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

  // Create a stopped Vanilla server via API (avoids the wizard flow and its
  // external catalog dependency).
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
        // parallel/sequential setups never collide on the global port space.
        eula_accepted: true,
      },
    },
  );
  expect(res.status(), await res.text()).toBe(201);
  const server = await res.json();

  return { owner, communityId, serverId: server.id, token };
}

// Helper: open the file browser tab for a given server.
async function openFilesBrowser(
  page: import("@playwright/test").Page,
  communityId: string,
  serverId: string,
) {
  await page.goto(`/communities/${communityId}/servers/${serverId}`);
  await page.getByRole("tab", { name: /Files/ }).click();
  // Wait for the file tree container to appear (may show loading, empty, or
  // a listing depending on worker state).
  await expect(page.locator(".file-tree")).toBeVisible();
}

// Helper: upload a file via the API (bypasses the UI for reliable test setup).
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

// Helper: delete a file via the API.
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

// Dispatch a synthetic drop event on the file tree with the given file.
// This is the most reliable way to simulate drag-and-drop in Playwright
// since real drag-and-drop from outside the browser is not supported.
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
// either UI language, and does not widen the page (issue #4268). No worker
// runs here, so the browser answers the listing itself and holds the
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

    // Wait for the uploaded file to appear in the listing.
    await expect(page.locator("text=e2e-dnd-test.txt")).toBeVisible({
      timeout: 15_000,
    });

    // Clean up: delete the uploaded file.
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

    // Upload initial file.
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

    // Drop same filename.
    await dropFileOnTree(page, "ow-confirm.txt", "updated");

    // Confirm overwrite.
    await expect(page.locator(".modal")).toBeVisible({ timeout: 10_000 });
    await page
      .locator(".modal button")
      .filter({ hasText: /Overwrite|上書き/ })
      .click();

    // Dialog should close and file should still be in the listing.
    await expect(page.locator(".modal")).not.toBeVisible({ timeout: 5_000 });
    await expect(page.locator("text=ow-confirm.txt")).toBeVisible();

    // Clean up.
    await deleteFile(request, communityId, serverId, token, "ow-confirm.txt");
  });

  test("skips the file when user clicks skip", async ({ page, request }) => {
    const { owner, communityId, serverId, token } = await setupServer(request);
    await signIn(page, owner.username, owner.password);

    // Upload initial file.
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

    // Drop same filename.
    await dropFileOnTree(page, "ow-skip.txt", "should-be-skipped");

    // Click Skip.
    await expect(page.locator(".modal")).toBeVisible({ timeout: 10_000 });
    await page
      .locator(".modal button")
      .filter({ hasText: /Skip|スキップ/ })
      .click();

    // Dialog should close.
    await expect(page.locator(".modal")).not.toBeVisible({ timeout: 5_000 });

    // Clean up.
    await deleteFile(request, communityId, serverId, token, "ow-skip.txt");
  });
});
