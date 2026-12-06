import { expect, test } from "@playwright/test";
import {
  addMember,
  listMembers,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

// Owner removes a member in community settings (WEBUI_SPEC.md 6.10, issue
// #1594). The dialog asks for no typed phrase, so Cancel is its guard: it keeps
// the member.
test("owner removes a member", async ({ page, request }) => {
  const owner = uniqueUser("rmowner");
  const member = uniqueUser("leaver");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: memberId } = await registerUser(request, member);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("MemberRemove"),
  );
  const token = await login(request, owner.username, owner.password);
  await addMember(request, token, communityId, member.username);
  const memberIds = async () =>
    (await listMembers(request, token, communityId)).map((m) => m.user_id);

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);

  const row = page.getByRole("row", { name: new RegExp(member.username) });
  const dialog = page.getByRole("dialog", { name: "Remove member" });
  const openDialog = row.getByRole("button", { name: "Remove", exact: true });

  // Cancel keeps the member.
  await openDialog.click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toBeVisible();
  expect(await memberIds()).toContain(memberId);

  // Confirming removes them.
  await openDialog.click();
  await dialog.getByRole("button", { name: "Remove member" }).click();
  await expect(row).toBeHidden();
  expect(await memberIds()).not.toContain(memberId);
});
