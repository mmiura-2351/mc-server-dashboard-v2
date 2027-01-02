import {
  type APIRequestContext,
  expect,
  type Page,
  test,
} from "@playwright/test";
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
const MARKER = "e2e-marker.txt";

// Backups tab delete and restore (WEBUI_SPEC.md 6.7, 7.4). No Worker runs, so
// the server is at rest: the API writes its files, takes its backups and
// restores them in storage, with no Worker involved.

// A server whose authoritative copy holds MARKER = "backed up", and one backup
// of it.
async function setupBackup(request: APIRequestContext) {
  const owner = uniqueUser("backup");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Backups"),
  );
  const token = await login(request, owner.username, owner.password);
  const server = await createServer(request, token, communityId);
  const serverUrl = `${API_URL}/api/communities/${communityId}/servers/${server.id}`;
  const headers = { authorization: `Bearer ${token}` };

  const writeMarker = async (text: string) => {
    const res = await request.put(`${serverUrl}/files?path=${MARKER}`, {
      headers,
      data: { content_base64: Buffer.from(text).toString("base64") },
    });
    expect(res.status(), await res.text()).toBe(204);
  };
  const readMarker = async () => {
    const res = await request.get(`${serverUrl}/files?path=${MARKER}`, {
      headers,
    });
    expect(res.ok(), await res.text()).toBeTruthy();
    const { content_base64 } = await res.json();
    return Buffer.from(content_base64, "base64").toString();
  };
  const backupIds = async () => {
    const res = await request.get(`${serverUrl}/backups`, { headers });
    expect(res.ok(), await res.text()).toBeTruthy();
    const { backups } = (await res.json()) as {
      backups: Array<{ id: string }>;
    };
    return backups.map((b) => b.id);
  };

  await writeMarker("backed up");
  const created = await request.post(`${serverUrl}/backups`, { headers });
  expect(created.status(), await created.text()).toBe(201);
  const backup = (await created.json()) as { id: string };

  return {
    owner,
    path: `/communities/${communityId}/servers/${server.id}`,
    backup,
    writeMarker,
    readMarker,
    backupIds,
  };
}

// The requests the page sends from now on with this method and path. A flow that
// cancels once and confirms once sends one.
function sentRequests(page: Page, method: string, path: RegExp): string[] {
  const sent: string[] = [];
  page.on("request", (r) => {
    if (r.method() === method && path.test(new URL(r.url()).pathname)) {
      sent.push(r.url());
    }
  });
  return sent;
}

// The confirm stays disabled until DELETE is typed, and Cancel keeps the
// backup.
test("owner deletes a backup after typing DELETE", async ({
  page,
  request,
}) => {
  const { owner, path, backup, backupIds } = await setupBackup(request);
  const sent = sentRequests(page, "DELETE", /\/backups\/[^/]+$/);

  await signIn(page, owner.username, owner.password);
  await page.goto(path);
  await page.getByRole("tab", { name: "Backups" }).click();

  const row = page.getByRole("row", { name: new RegExp(owner.username) });
  const dialog = page.getByRole("dialog", { name: "Delete backup" });
  const phrase = dialog.getByLabel("Type DELETE to confirm");
  const confirm = dialog.getByRole("button", { name: "Delete backup" });

  // The phrase in the wrong case keeps the confirm disabled; Cancel keeps the
  // backup.
  await row.getByRole("button", { name: "Delete" }).click();
  await expect(confirm).toBeDisabled();
  await phrase.fill("delete");
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toBeVisible();
  expect(await backupIds()).toContain(backup.id);

  // DELETE enables it; the row leaves the table.
  await row.getByRole("button", { name: "Delete" }).click();
  await phrase.fill("DELETE");
  await confirm.click();
  await expect(page.getByText("No backups yet.")).toBeVisible();
  expect(sent).toHaveLength(1);
  expect(await backupIds()).not.toContain(backup.id);
});

// The confirm stays disabled until RESTORE is typed, and Cancel leaves the
// files as they are. The restore puts back the files the backup holds.
test("owner restores a backup after typing RESTORE", async ({
  page,
  request,
}) => {
  const { owner, path, writeMarker, readMarker } = await setupBackup(request);
  await writeMarker("changed since");
  const sent = sentRequests(page, "POST", /\/restore$/);

  await signIn(page, owner.username, owner.password);
  await page.goto(path);
  await page.getByRole("tab", { name: "Backups" }).click();

  const row = page.getByRole("row", { name: new RegExp(owner.username) });
  const dialog = page.getByRole("dialog", { name: "Restore backup" });
  const phrase = dialog.getByLabel("Type RESTORE to confirm");
  const confirm = dialog.getByRole("button", { name: "Restore backup" });

  // The phrase in the wrong case keeps the confirm disabled; Cancel leaves the
  // files as they are.
  await row.getByRole("button", { name: "Restore" }).click();
  await expect(confirm).toBeDisabled();
  await phrase.fill("restore");
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(await readMarker()).toBe("changed since");

  // RESTORE enables it; the backed-up file is back.
  await row.getByRole("button", { name: "Restore" }).click();
  await phrase.fill("RESTORE");
  await confirm.click();
  await expect(dialog).toBeHidden();
  expect(await readMarker()).toBe("backed up");
  expect(sent).toHaveLength(1);
});
