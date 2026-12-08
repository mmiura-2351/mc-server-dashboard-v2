import {
  type APIRequestContext,
  expect,
  type Locator,
  type Page,
  test,
} from "@playwright/test";
import {
  login,
  provisionCommunity,
  registerUser,
  uniqueName,
  uniqueUser,
} from "./api.ts";
import { signIn } from "./ui.ts";

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";

// A server card cuts a long MOTD line short instead of widening the dashboard
// (issue #1655, WEBUI_SPEC.md 6.2): at 768 and 1024 px, the narrowest widths
// the UI supports (Section 8), with a long ASCII and a long full-width first
// line, in either UI language. Servers are created over the API; creation
// checks the version against the real catalog, as the wizard spec's does.
test("a long MOTD line does not widen the dashboard", async ({
  page,
  request,
}) => {
  const owner = uniqueUser("motd");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("Motd"),
  );
  const token = await login(request, owner.username, owner.password);
  const motds = [
    "§6§lWelcome to Sakura SMP, survival and creative, open daily from 18:00 to 23:00 JST, events every weekend\n§7see you",
    "§bさくらサーバーへようこそ。サバイバルとクリエイティブを毎日十八時から二十三時まで開いています。週末にはイベントもあるので、ぜひ遊びに来てください\n§7またね",
    "§aSakura",
  ];
  for (const motd of motds) {
    const created = await request.post(
      `${API_URL}/api/communities/${communityId}/servers`,
      {
        headers: { authorization: `Bearer ${token}` },
        data: {
          name: uniqueName("motd").toLowerCase(),
          server_type: "vanilla",
          mc_edition: "java",
          mc_version: "1.21.6",
          config: { motd },
        },
      },
    );
    expect(created.status(), await created.text()).toBe(201);
  }

  await signIn(page, owner.username, owner.password);
  for (const language of ["en", "ja"]) {
    await page.evaluate(
      (lang) => localStorage.setItem("mcsd.lang", lang),
      language,
    );
    for (const width of [768, 1024]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`/communities/${communityId}`);
      await expect(page.locator(".server-card .motd")).toHaveCount(3);
      const fit = await page.evaluate(() => ({
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
        cardRights: Array.from(document.querySelectorAll(".server-card"), (c) =>
          Math.round(c.getBoundingClientRect().right),
        ),
      }));
      // Soft, so one run measures every language and width.
      expect
        .soft(fit.scrollWidth, `${language} ${width}px page`)
        .toBeLessThanOrEqual(fit.innerWidth);
      for (const right of fit.cardRights) {
        expect
          .soft(right, `${language} ${width}px card`)
          .toBeLessThanOrEqual(fit.innerWidth);
      }
    }
  }
});

// The MOTD text box on the Settings page of a new server whose MOTD is
// `§aAB§cCD`: a green AB and a red CD.
async function openMotdEditor(
  page: Page,
  request: APIRequestContext,
): Promise<Locator> {
  const owner = uniqueUser("motdedit");
  const { id: ownerId } = await registerUser(request, owner);
  const { id: communityId } = await provisionCommunity(
    request,
    ownerId,
    uniqueName("MotdEdit"),
  );
  const token = await login(request, owner.username, owner.password);
  const created = await request.post(
    `${API_URL}/api/communities/${communityId}/servers`,
    {
      headers: { authorization: `Bearer ${token}` },
      data: {
        name: uniqueName("motd").toLowerCase(),
        server_type: "vanilla",
        mc_edition: "java",
        mc_version: "1.21.6",
        config: { motd: "§aAB§cCD" },
      },
    },
  );
  expect(created.status(), await created.text()).toBe(201);
  const server: { id: string } = await created.json();

  await signIn(page, owner.username, owner.password);
  await page.goto(`/communities/${communityId}/servers/${server.id}`);
  await page.getByRole("tab", { name: "Settings" }).click();
  const box = page.getByRole("textbox", { name: "MOTD", exact: true });
  await expect(box).toHaveValue("ABCD");
  return box;
}

// The MOTD with its codes, as raw mode shows it.
async function expectRawMotd(page: Page, value: string): Promise<void> {
  await page.getByRole("button", { name: "Raw codes" }).click();
  await expect(
    page.getByRole("textbox", { name: "MOTD with its § codes" }),
  ).toHaveValue(value);
}

// The browser's menu Redo after a keyboard undo in the MOTD text box (issue
// #4386): it redoes, colours included. Chromium greys out its Redo, and fires
// no `historyRedo`, unless it made the undo itself. The test sends the Redo as
// the context menu does, as a Redo editing command, which only Chromium's
// DevTools protocol can send.
test("the browser's Redo redoes a keyboard undo in the MOTD text box", async ({
  page,
  request,
  browserName,
}) => {
  test.skip(browserName !== "chromium", "sends Redo over the CDP");
  const box = await openMotdEditor(page, request);

  // Delete the green B and the red C, then undo with the keyboard.
  await box.focus();
  await box.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(1, 3));
  await page.keyboard.press("Delete");
  await expect(box).toHaveValue("AD");
  await page.keyboard.press("Control+z");
  await expect(box).toHaveValue("ABCD");

  const cdp = await page.context().newCDPSession(page);
  const key = { key: "F13", code: "F13", windowsVirtualKeyCode: 124 };
  await cdp.send("Input.dispatchKeyEvent", {
    type: "rawKeyDown",
    ...key,
    commands: ["redo"],
  });
  await cdp.send("Input.dispatchKeyEvent", { type: "keyUp", ...key });
  await expect(box).toHaveValue("AD");
  await expectRawMotd(page, "§aA§cD");
});

// Undoing a recolour keeps the selection, so the toolbar acts on it again,
// also when the browser holds a step of its own for the text typed before.
test("undoing a recolour in the MOTD text box keeps the selection", async ({
  page,
  request,
}) => {
  const box = await openMotdEditor(page, request);
  await box.focus();
  await page.keyboard.press("End");
  await page.keyboard.type(" hi");
  await page.keyboard.press("Control+a");
  await page.getByRole("button", { name: "Gold", exact: true }).click();
  await page.keyboard.press("Control+z");
  await page.getByRole("button", { name: "Red", exact: true }).click();
  await expectRawMotd(page, "§cABCD hi");
});

// A redo with nothing to redo changes nothing and keeps the selection, also
// when the browser still holds a redo step that a recolour made stale.
test("a redo with nothing to redo in the MOTD text box keeps the selection", async ({
  page,
  request,
}) => {
  const box = await openMotdEditor(page, request);
  await box.focus();
  await page.keyboard.press("End");
  await page.keyboard.press("y");
  await page.keyboard.press("Control+z");
  await page.keyboard.press("Home");
  await page.keyboard.press("Shift+ArrowRight");
  await page.keyboard.press("Shift+ArrowRight");
  await page.getByRole("button", { name: "Gold", exact: true }).click();
  await page.keyboard.press("Control+Shift+z");
  await page.getByRole("button", { name: "Red", exact: true }).click();
  await expectRawMotd(page, "§cABCD");
});
