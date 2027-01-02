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

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// The Files editor's save round trip (WEBUI_SPEC.md 6.6): the text saved in the
// browser is what a reload reads back from the API's store. No Worker runs, so
// the server is at rest and the API reads and writes its files in storage.
test("a file saved in the Files editor shows the new text after a reload", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("filesave");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("FileSave"),
  );
  const token = await login(request, owner.username, owner.password);
  const server = await createServer(request, token, communityId);
  const put = await request.put(
    `${API_URL}/api/communities/${communityId}/servers/${server.id}/files?path=notes.txt`,
    {
      headers: { authorization: `Bearer ${token}` },
      data: { content_base64: Buffer.from("before\n").toString("base64") },
    },
  );
  expect(put.status(), await put.text()).toBe(204);

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/servers/${server.id}`);
  await page.getByRole("tab", { name: "Files" }).click();
  await page.locator(".file-name", { hasText: "notes.txt" }).click();
  const editor = page.getByRole("textbox", { name: "File contents" });
  await expect(editor).toHaveValue("before\n");

  await editor.fill("after さくら\n");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByText("File saved.")).toBeVisible();

  // The URL keeps the tab and the open file, so the reload reopens it with the
  // text read from the API.
  await page.reload();
  await expect(editor).toHaveValue("after さくら\n");
});
