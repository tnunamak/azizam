import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures/isolation";

// A person makes, sees and revokes their own management keys on their settings page, and the owner sees
// everyone's on Apps & keys. The secret shows once. jsdom checks the states (management-keys-section.spec.tsx);
// this keeps what only a browser can: the real gateway's answers, the layout at 390 px, and axe in both themes.
const noHorizontalScroll = () => document.documentElement.scrollWidth <= innerWidth;
async function expectNoSeriousViolations(page: Page) {
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.filter((v) => ["serious", "critical"].includes(v.impact ?? ""))).toEqual([]);
}

for (const [width, theme] of [
  [1440, "light"],
  [390, "dark"],
] as const) {
  test(`management keys: make, see once, list, revoke, and the owner's view (${width} ${theme})`, async ({
    page,
    isolated,
  }) => {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    await page.emulateMedia({ colorScheme: theme, reducedMotion: "reduce" });
    await page.addInitScript((value) => localStorage.setItem("theme", value), theme);
    const name = isolated.name("Build agent");

    await page.goto("/account/");
    const section = page.getByRole("region", { name: "Management keys" });
    await expect(section).toBeVisible();
    await section.getByRole("button", { name: "Make a key" }).click();

    const form = page.getByRole("dialog", { name: "Make a management key" });
    await form.getByRole("textbox", { name: "Key name" }).fill(name);
    // The kind that only sets up apps says what it can and cannot do, and still fits a phone.
    await form.getByRole("radio", { name: /Set up new apps/ }).click();
    await expect(form.getByRole("list", { name: "This key can’t" })).toContainText("Make another management key");
    await form.getByRole("button", { name: "Make key" }).scrollIntoViewIfNeeded();
    await expect(form.getByRole("button", { name: "Make key" })).toBeInViewport({ ratio: 1 });
    await expect.poll(() => page.evaluate(noHorizontalScroll)).toBe(true);
    await expectNoSeriousViolations(page);
    await page.screenshot({ path: `test-results/management-keys-apps-${width}-${theme}.png` });
    await form.getByRole("radio", { name: /Read only/ }).click();
    await form.getByRole("combobox", { name: "Lasts for" }).click();
    await page.getByRole("option", { name: "30 days" }).click();
    await expectNoSeriousViolations(page);
    await form.getByRole("button", { name: "Make key" }).click();

    // The secret is on screen once, and Escape does not drop it.
    const reveal = page.getByRole("dialog", { name: "Your new key" });
    await expect(reveal.getByRole("textbox", { name: "Management key" })).toHaveValue(/\S{20,}/);
    await expect(reveal).toContainText("You can’t view it again after closing this step.");
    await page.keyboard.press("Escape");
    await expect(reveal).toBeVisible();
    await expect.poll(() => page.evaluate(noHorizontalScroll)).toBe(true);
    await expectNoSeriousViolations(page);
    await page.screenshot({ path: `test-results/management-keys-reveal-${width}-${theme}.png` });
    await reveal.getByRole("button", { name: "I’ve saved it" }).click();
    await expect(reveal).toHaveCount(0);

    // It is listed with its access and no secret.
    const row = section.locator("[data-slot=setting-row]").filter({ hasText: name });
    await expect(row).toContainText("Read only");
    await expect(row).toContainText("Last used never");
    await expect(row.getByRole("button", { name: `Revoke ${name}` })).toBeVisible();
    await expect.poll(() => page.evaluate(noHorizontalScroll)).toBe(true);
    await expectNoSeriousViolations(page);
    await page.screenshot({ path: `test-results/management-keys-list-${width}-${theme}.png` });

    // The same key can last until it is revoked.
    await row.getByRole("button", { name: `Change expiry of ${name}` }).click();
    const expiry = page.getByRole("dialog", { name: new RegExp(`Change expiry of .${name}`) });
    await expiry.getByRole("combobox", { name: "Lasts for" }).click();
    await page.getByRole("option", { name: "Until you revoke it" }).click();
    await expect.poll(() => page.evaluate(noHorizontalScroll)).toBe(true);
    await expectNoSeriousViolations(page);
    await page.screenshot({ path: `test-results/management-keys-expiry-${width}-${theme}.png` });
    await expiry.getByRole("button", { name: "Save" }).click();
    await expect(row).toContainText("Never expires");
    await page.screenshot({ path: `test-results/management-keys-never-${width}-${theme}.png` });

    // The owner sees it, by person, on Apps & keys.
    await page.goto("/apps/");
    const ownerView = page.getByRole("region", { name: "Management keys" });
    await expect(ownerView.locator("[data-slot=setting-row]").filter({ hasText: name })).toBeVisible();
    await expect.poll(() => page.evaluate(noHorizontalScroll)).toBe(true);
    await expectNoSeriousViolations(page);

    // Revoke asks first, then ends the key.
    await page.goto("/account/");
    await section.getByRole("button", { name: `Revoke ${name}` }).click();
    const confirm = page.getByRole("dialog", { name: new RegExp(`Revoke .${name}`) });
    await expect(confirm).toContainText("Anything using this key stops working right away.");
    await confirm.getByRole("button", { name: "Revoke key" }).click();
    await expect(row).toContainText("Revoked");
    await expect(row.getByRole("button", { name: `Revoke ${name}` })).toHaveCount(0);
  });
}
