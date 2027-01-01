import { expect, test } from "@playwright/test";
import {
  createRole,
  createServer,
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// A refused Save in the role, grant and schedule dialogs shows its error in
// view, whatever part of the dialog's scrolling body the user was looking at.
// At 1280x800 each body overflows: the role and grant errors sit below their
// checkboxes, the schedule's name error above its retention step.
test.use({ viewport: { width: 1280, height: 800 } });

test("a refused Save shows its error in view", async ({ page, request }) => {
  const owner = uniqueUser("dlgerr");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("DialogErrors"),
  );
  const token = await login(request, owner.username, owner.password);
  const role = await createRole(
    request,
    token,
    communityId,
    uniqueName("Taken"),
  );
  const server = await createServer(request, token, communityId);
  const scheduleName = uniqueName("nightly");
  const res = await request.post(
    `${API_URL}/api/communities/${communityId}/servers/${server.id}/schedules`,
    {
      headers: { authorization: `Bearer ${token}` },
      data: {
        action: "start",
        name: scheduleName,
        interval_seconds: 3600,
        timezone: "UTC",
        enabled: true,
      },
    },
  );
  expect(res.status(), await res.text()).toBe(201);

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/settings`);

  // Role: the API refuses the taken name.
  await page.getByRole("tab", { name: "Roles" }).click();
  await page.getByRole("button", { name: "New role…" }).click();
  let dialog = page.getByRole("dialog", { name: "New role" });
  await dialog.getByRole("textbox").fill(role.name);
  await dialog.getByRole("button", { name: "Save role" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "That name is already taken.",
  );
  await expect(dialog.getByRole("alert")).toBeInViewport({ ratio: 1 });
  await dialog.getByRole("button", { name: "Cancel" }).click();

  // Grant: nothing picked.
  await page.getByRole("tab", { name: "Grants" }).click();
  await page.getByRole("button", { name: "Grant access…" }).click();
  dialog = page.getByRole("dialog", { name: "Grant per-server access" });
  await dialog.getByRole("button", { name: "Create grant" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "Pick a member, a server, and at least one permission.",
  );
  await expect(dialog.getByRole("alert")).toBeInViewport({ ratio: 1 });
  await dialog.getByRole("button", { name: "Cancel" }).click();

  // Schedule: the API refuses the taken name, Saved from the end of the body.
  await page.goto(`/communities/${communityId}/servers/${server.id}`);
  await page.getByRole("tab", { name: "Schedules" }).click();
  await page.getByRole("button", { name: "+ Create schedule" }).click();
  dialog = page.getByRole("dialog", { name: "Create schedule" });
  await dialog.getByRole("textbox", { name: "Name" }).fill(scheduleName);
  await dialog.getByLabel("Action", { exact: true }).selectOption("backup");
  await dialog.locator(".modal-body").evaluate((body) => {
    body.scrollTop = body.scrollHeight;
  });
  await dialog.getByRole("button", { name: "Create schedule" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "A schedule with that name already exists.",
  );
  await expect(dialog.getByRole("alert")).toBeInViewport({ ratio: 1 });
});
