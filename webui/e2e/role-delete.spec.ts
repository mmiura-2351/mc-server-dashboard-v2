import { expect, test } from "@playwright/test";
import {
  createRole,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// Owner deletes a custom role in community settings (WEBUI_SPEC.md 6.10,
// issue #1594). The dialog asks for no typed phrase, so Cancel is its guard:
// it keeps the role.
test("owner deletes a custom role", async ({ page, request }) => {
  const owner = uniqueUser("roledel");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("RoleDelete"),
  );
  const token = await login(request, owner.username, owner.password);
  const role = await createRole(
    request,
    token,
    communityId,
    uniqueName("Doomed"),
  );
  const roleIds = async () => {
    const res = await request.get(
      `${API_URL}/api/communities/${communityId}/roles`,
      { headers: { authorization: `Bearer ${token}` } },
    );
    expect(res.ok(), await res.text()).toBeTruthy();
    return ((await res.json()) as Array<{ id: string }>).map((r) => r.id);
  };

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);
  await page.getByRole("tab", { name: "Roles" }).click();

  const row = page.getByRole("row", { name: new RegExp(role.name) });
  const dialog = page.getByRole("dialog", { name: "Delete role" });

  // Cancel keeps the role.
  await row.getByRole("button", { name: "Delete" }).click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toBeVisible();
  expect(await roleIds()).toContain(role.id);

  // Confirming deletes it.
  await row.getByRole("button", { name: "Delete" }).click();
  await dialog.getByRole("button", { name: "Delete role" }).click();
  await expect(row).toBeHidden();
  expect(await roleIds()).not.toContain(role.id);
});
