import { expect, test } from "@playwright/test";
import {
  adminCredentials,
  adminToken,
  loginStatus,
  registerUser,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// The platform admin deletes a user on the admin Users page (WEBUI_SPEC.md
// 6.12, 7.4, issue #1594). The confirm stays disabled until the exact username
// is typed, and Cancel keeps the user.
test("admin deletes a user after typing the username", async ({
  page,
  request,
}) => {
  const target = uniqueUser("userdel");
  await registerUser(request, target);
  const token = await adminToken(request);
  const res = await request.get(`${API_URL}/api/admin/users?limit=1`, {
    headers: { authorization: `Bearer ${token}` },
  });
  expect(res.ok(), await res.text()).toBeTruthy();
  const { total } = (await res.json()) as { total: number };

  await signIn(page, adminCredentials.username, adminCredentials.password);
  await page.goto("/admin/users");

  // The page lists users oldest first, 50 at a time, so the new user is on the
  // last page; a database kept from an earlier run has several.
  for (let from = 51; from <= total; from += 50) {
    await page.getByRole("button", { name: "next ›" }).click();
    await expect(page.getByText(new RegExp(`^${from}–`))).toBeVisible();
  }

  const row = page.getByRole("row", { name: new RegExp(target.username) });
  const dialog = page.getByRole("dialog", { name: "Delete user" });
  const phrase = dialog.getByLabel("Username");
  const confirm = dialog.getByRole("button", { name: "Delete user" });

  // A partial username keeps the confirm disabled; Cancel keeps the user.
  await row.getByRole("button", { name: "Delete" }).click();
  await expect(confirm).toBeDisabled();
  await phrase.fill(target.username.slice(0, -1));
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toBeVisible();
  expect(await loginStatus(request, target.username, target.password)).toBe(
    200,
  );

  // The exact username enables it; the deleted user can no longer sign in.
  await row.getByRole("button", { name: "Delete" }).click();
  await phrase.fill(target.username);
  await confirm.click();
  await expect(row).toBeHidden();
  expect(await loginStatus(request, target.username, target.password)).toBe(
    401,
  );
});
