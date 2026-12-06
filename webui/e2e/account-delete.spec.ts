import { expect, test } from "@playwright/test";
import { loginStatus, registerUser, uniqueUser } from "./api.ts";
import { signIn } from "./ui.ts";

// A user deletes their own account from the account page (WEBUI_SPEC.md 6.11,
// 7.4, issue #1594). The confirm needs the typed username and the password,
// and Cancel keeps the account.
test("a user deletes their account after typing the username and password", async ({
  page,
  request,
}) => {
  const user = uniqueUser("acctdel");
  await registerUser(request, user);

  await signIn(page, user.username, user.password);
  await page.goto("/account");

  const openDialog = page.getByRole("button", { name: "Delete…" });
  const dialog = page.getByRole("dialog", { name: "Delete your account" });
  const phrase = dialog.getByLabel("Type your username to enable deletion");
  const password = dialog.getByLabel("Confirm your password", { exact: true });
  const confirm = dialog.getByRole("button", { name: "Delete account" });

  // The username alone keeps the confirm disabled; Cancel keeps the account.
  await openDialog.click();
  await expect(confirm).toBeDisabled();
  await phrase.fill(user.username);
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(await loginStatus(request, user.username, user.password)).toBe(200);

  // Username and password together enable it; the deleted user is signed out.
  await openDialog.click();
  await phrase.fill(user.username);
  await password.fill(user.password);
  await confirm.click();
  await expect(page).toHaveURL(/\/login/);
  expect(await loginStatus(request, user.username, user.password)).toBe(401);
});
