import { expect, type Locator, test } from "@playwright/test";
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
// view with the field it is about, top edge included, whatever part of the
// dialog's scrolling body the user was looking at. At 1280x800 each body
// overflows below its checkboxes or its retention step.
test.use({ viewport: { width: 1280, height: 800 } });

// Each of `elements` shows whole in the window, clipped by the dialog's body.
async function expectInView(...elements: Locator[]) {
  for (const element of elements) {
    await expect(element).toBeInViewport({ ratio: 1 });
  }
}

// Scrolls the dialog's body to its top or its end.
async function scrollBody(dialog: Locator, to: "top" | "end") {
  await dialog.locator(".modal-body").evaluate((body, end) => {
    body.scrollTop = end ? body.scrollHeight : 0;
  }, to === "end");
}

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

  // Role: the API refuses the taken name, Saved from the top and from the end.
  await page.getByRole("tab", { name: "Roles" }).click();
  await page.getByRole("button", { name: "New role…" }).click();
  let dialog = page.getByRole("dialog", { name: "New role" });
  const roleName = dialog.getByRole("textbox", { name: "Role name" });
  await roleName.fill(role.name);
  for (const from of ["top", "end"] as const) {
    await scrollBody(dialog, from);
    await dialog.getByRole("button", { name: "Save role" }).click();
    await expect(dialog.getByRole("alert")).toHaveText(
      "That name is already taken.",
    );
    await expectInView(roleName, dialog.getByRole("alert"));
  }
  await dialog.getByRole("button", { name: "Cancel" }).click();

  // Grant: nothing picked, Saved from the top and from the end.
  await page.getByRole("tab", { name: "Grants" }).click();
  await page.getByRole("button", { name: "Grant access…" }).click();
  dialog = page.getByRole("dialog", { name: "Grant per-server access" });
  for (const from of ["top", "end"] as const) {
    await scrollBody(dialog, from);
    await dialog.getByRole("button", { name: "Create grant" }).click();
    await expect(dialog.getByRole("alert")).toHaveText(
      "Pick a member, a server, and at least one permission.",
    );
    await expectInView(
      dialog.getByRole("combobox").nth(0),
      dialog.getByRole("combobox").nth(1),
      dialog.getByRole("alert"),
    );
  }
  await dialog.getByRole("button", { name: "Cancel" }).click();

  // Schedule: the API refuses the taken name, Saved from the end of the body
  // once the preview has grown it.
  await page.goto(`/communities/${communityId}/servers/${server.id}`);
  await page.getByRole("tab", { name: "Schedules" }).click();
  await page.getByRole("button", { name: "+ Create schedule" }).click();
  dialog = page.getByRole("dialog", { name: "Create schedule" });
  const scheduleField = dialog.getByRole("textbox", { name: "Name" });
  await scheduleField.fill(scheduleName);
  await dialog.getByLabel("Action", { exact: true }).selectOption("backup");
  await expect(
    dialog.getByTestId("next-runs-preview").getByRole("listitem").first(),
  ).toBeVisible();
  await scrollBody(dialog, "end");
  await dialog.getByRole("button", { name: "Create schedule" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "A schedule with that name already exists.",
  );
  await expectInView(scheduleField, dialog.getByRole("alert"));
});
