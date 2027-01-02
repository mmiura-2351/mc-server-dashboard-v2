import { expect, test } from "@playwright/test";
import { uniqueUser } from "./api.ts";
import { register, signIn } from "./ui.ts";

// register (auto-login) -> reload keeps session -> logout -> manual login, all
// through the UI (WEBUI_SPEC.md 6.1). A fresh user per run keeps the flow
// independent and idempotent.
test("register auto-signs-in, reload keeps the session, logout, login", async ({
  page,
}) => {
  const user = uniqueUser("auth");

  // On success the app logs the user in and lands on the authenticated shell
  // (not /login).
  await register(page, user);

  // Reload: the httpOnly refresh cookie re-bootstraps the session, so we stay
  // signed in (not bounced to /login).
  await page.reload();
  await expect(page).not.toHaveURL(/\/login/);

  await page.goto("/account");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/login/);

  // Session is gone: a protected route bounces back to /login.
  await page.goto("/account");
  await expect(page).toHaveURL(/\/login/);

  await signIn(page, user.username, user.password);
});

// An F5 storm must NOT cost the session. The bootstrap exchanges the refresh
// cookie for an access token via the NON-rotating /api/auth/session probe, so
// rapid reloads cannot race an in-flight rotation and leave a revoked
// predecessor cookie in the jar (which, replayed past the reuse grace, revokes
// the whole token family and bounces the user to /login).
test("rapid reloads keep the session", async ({ page }) => {
  const user = uniqueUser("auth-f5");

  await register(page, user);
  const refreshCookie = async () =>
    (await page.context().cookies()).find((c) => c.path === "/api/auth")?.value;
  const before = await refreshCookie();
  expect(before).toBeTruthy();

  for (let i = 0; i < 5; i++) {
    await page.reload();
  }
  // The shell's Account link shows only once the session is restored. Without
  // `exact`, the sign-in page's "No account? Register" link matches too.
  await expect(
    page.getByRole("link", { name: "Account", exact: true }),
  ).toBeVisible();
  // No page load rotated the refresh token.
  expect(await refreshCookie()).toBe(before);
});

// Switching the UI language must NOT cost the session. The switch re-renders in
// place rather than reloading, so it never tears down an in-flight refresh
// rotation that would leave a revoked token in the cookie jar and sign the user
// out.
test("switching the language keeps the session", async ({ page }) => {
  const user = uniqueUser("auth-lang");

  await register(page, user);
  const landed = page.url();

  await page.locator(".lang-switcher").selectOption("ja");

  // The Japanese label proves the live re-render applied, and that we are still
  // signed in (not bounced to /login).
  await expect(page.getByRole("link", { name: "アカウント" })).toBeVisible();
  await expect(page).not.toHaveURL(/\/login/);
  expect(new URL(page.url()).pathname).toBe(new URL(landed).pathname);
});
