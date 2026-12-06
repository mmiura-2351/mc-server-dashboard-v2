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

// Owner deletes a player group in community settings (WEBUI_SPEC.md 6.10,
// issue #1594). The group is attached to no server. The dialog asks for no
// typed phrase, so Cancel is its guard: it keeps the group.
test("owner deletes a player group", async ({ page, request }) => {
  const owner = uniqueUser("groupdel");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("GroupDelete"),
  );
  const token = await login(request, owner.username, owner.password);
  const groupsUrl = `${API_URL}/api/communities/${communityId}/groups`;
  const headers = { authorization: `Bearer ${token}` };
  const created = await request.post(groupsUrl, {
    headers,
    data: { name: uniqueName("Doomed"), kind: "op" },
  });
  expect(created.status(), await created.text()).toBe(201);
  const group = (await created.json()) as { id: string; name: string };
  const groupIds = async () => {
    const res = await request.get(groupsUrl, { headers });
    expect(res.ok(), await res.text()).toBeTruthy();
    return ((await res.json()) as Array<{ id: string }>).map((g) => g.id);
  };

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);
  await page.getByRole("tab", { name: "Groups" }).click();

  const item = page.getByRole("listitem").filter({ hasText: group.name });
  const dialog = page.getByRole("dialog", { name: "Delete group" });

  // Cancel keeps the group.
  await item.getByRole("button", { name: "Delete" }).click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(item).toBeVisible();
  expect(await groupIds()).toContain(group.id);

  // Confirming deletes it.
  await item.getByRole("button", { name: "Delete" }).click();
  await dialog.getByRole("button", { name: "Delete group" }).click();
  await expect(item).toBeHidden();
  expect(await groupIds()).not.toContain(group.id);
});
