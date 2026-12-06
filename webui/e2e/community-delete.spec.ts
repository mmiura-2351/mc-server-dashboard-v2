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

// Owner deletes their community from the General tab of community settings
// (WEBUI_SPEC.md 6.10, 7.4, issue #1594). The community holds no server, the
// state the API deletes in. The confirm stays disabled until the exact
// community name is typed, and Cancel keeps the community.
test("owner deletes a community after typing its name", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("commdel");
  const { id: ownerId } = await registerUser(request, owner);
  const name = uniqueName("CommunityDelete");
  const { id: communityId } = await provisionCommunity(request, ownerId, name);
  const token = await login(request, owner.username, owner.password);
  const communityIds = async () => {
    const res = await request.get(`${API_URL}/api/communities`, {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(res.ok(), await res.text()).toBeTruthy();
    return ((await res.json()) as Array<{ id: string }>).map((c) => c.id);
  };

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);
  await page.getByRole("tab", { name: "General" }).click();

  const openDialog = page.getByRole("button", { name: "Delete…" });
  const dialog = page.getByRole("dialog", { name: "Delete community" });
  const phrase = dialog.getByLabel(
    "Type the community name to enable deletion",
  );
  const confirm = dialog.getByRole("button", { name: "Delete community" });

  // A partial name keeps the confirm disabled; Cancel keeps the community.
  await openDialog.click();
  await expect(confirm).toBeDisabled();
  await phrase.fill(name.slice(0, -1));
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(await communityIds()).toContain(communityId);

  // The exact name enables it.
  await openDialog.click();
  await phrase.fill(name);
  await confirm.click();
  await expect(page.getByText("Community deleted.")).toBeVisible();
  expect(await communityIds()).not.toContain(communityId);
});
