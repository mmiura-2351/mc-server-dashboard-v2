import { expect, test } from "@playwright/test";
import {
  addMember,
  createServer,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// Owner revokes a member's per-server grant in community settings
// (WEBUI_SPEC.md 6.10, issue #1594). No Worker runs, so the server stays
// stopped and unassigned; a grant needs only its row. The dialog asks for no
// typed phrase, so Cancel is its guard: it keeps the grant.
test("owner revokes a grant", async ({ page, request }) => {
  const owner = uniqueUser("grantowner");
  const member = uniqueUser("grantee");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: memberId } = await registerUser(request, member);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("GrantRevoke"),
  );
  const token = await login(request, owner.username, owner.password);
  await addMember(request, token, communityId, member.username);
  const server = await createServer(request, token, communityId);
  const grantsUrl = `${API_URL}/api/communities/${communityId}/grants`;
  const headers = { authorization: `Bearer ${token}` };
  const created = await request.post(grantsUrl, {
    headers,
    data: {
      user_id: memberId,
      resource_type: "server",
      resource_id: server.id,
      permissions: ["server:read"],
    },
  });
  expect(created.status(), await created.text()).toBe(201);
  const grant = (await created.json()) as { id: string };
  const grantIds = async () => {
    const res = await request.get(grantsUrl, { headers });
    expect(res.ok(), await res.text()).toBeTruthy();
    return ((await res.json()) as Array<{ id: string }>).map((g) => g.id);
  };

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);
  await page.getByRole("tab", { name: "Grants" }).click();

  const row = page.getByRole("row", { name: new RegExp(member.username) });
  const dialog = page.getByRole("dialog", { name: "Revoke grant" });

  // Cancel keeps the grant.
  await row.getByRole("button", { name: "Revoke" }).click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toBeVisible();
  expect(await grantIds()).toContain(grant.id);

  // Confirming revokes it.
  await row.getByRole("button", { name: "Revoke" }).click();
  await dialog.getByRole("button", { name: "Revoke grant" }).click();
  await expect(row).toBeHidden();
  expect(await grantIds()).not.toContain(grant.id);
});
