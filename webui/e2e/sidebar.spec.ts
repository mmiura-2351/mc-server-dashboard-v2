import { expect, test } from "@playwright/test";
import {
  addMember,
  adminCredentials,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

// A window shorter than a platform admin's sidebar, expanded and as the icon rail
// (WEBUI_SPEC.md 5): its last link is reached with the wheel over the sidebar, and
// comes into view when focused.
test("the sidebar's last link is reachable in a short window", async ({
  page,
  request,
}) => {
  // The sidebar has all its links once the admin is in a community.
  const owner = uniqueUser("owner");
  const { id: ownerId } = await registerUser(request, owner);
  const community = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Community"),
  );
  await addMember(
    request,
    await login(request, owner.username, owner.password),
    community.id,
    adminCredentials.username,
  );
  await signIn(page, adminCredentials.username, adminCredentials.password);
  const last = page.getByRole("link", { name: "Global audit" });

  for (const size of [
    { width: 1280, height: 480 },
    { width: 640, height: 360 },
  ]) {
    await page.setViewportSize(size);
    await page.goto("/account");
    await expect(last).not.toBeInViewport({ ratio: 1 });

    await page.locator(".sidebar").hover();
    await page.mouse.wheel(0, 1000);
    await expect(last).toBeInViewport({ ratio: 1 });

    await page.mouse.wheel(0, -1000);
    await expect(last).not.toBeInViewport({ ratio: 1 });
    await last.focus();
    await expect(last).toBeInViewport({ ratio: 1 });
  }
});
