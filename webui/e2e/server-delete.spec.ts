import { expect, test } from "@playwright/test";
import {
  createServer,
  listServers,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

// Owner deletes a server from its Settings tab (WEBUI_SPEC.md 6.9, 7.4, issue
// #1594). No Worker runs, so the server is at rest and unassigned, the state
// the API deletes in. The confirm stays disabled until the exact server name
// is typed, and Cancel keeps the server.
test("owner deletes a server after typing its name", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("srvdel");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("ServerDelete"),
  );
  const token = await login(request, owner.username, owner.password);
  const server = await createServer(request, token, communityId);
  const serverIds = async () =>
    (await listServers(request, token, communityId)).map((s) => s.id);

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/servers/${server.id}`);
  await page.getByRole("tab", { name: "Settings" }).click();

  const openDialog = page.getByRole("button", { name: "Delete…" });
  const dialog = page.getByRole("dialog", { name: "Delete server" });
  const phrase = dialog.getByLabel("Type the server name to enable deletion");
  const confirm = dialog.getByRole("button", { name: "Delete server" });

  // A partial name keeps the confirm disabled; Cancel keeps the server.
  await openDialog.click();
  await expect(confirm).toBeDisabled();
  await phrase.fill(server.name.slice(0, -1));
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(await serverIds()).toContain(server.id);

  // The exact name enables it; the delete routes back to the dashboard.
  await openDialog.click();
  await phrase.fill(server.name);
  await confirm.click();
  await expect(page).toHaveURL(new RegExp(`/communities/${communityId}$`));
  expect(await serverIds()).not.toContain(server.id);
});
