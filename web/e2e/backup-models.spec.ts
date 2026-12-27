import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { expect, GLOBAL_STATE_TAG, test } from "./fixtures/isolation";

const seriousIn = async (page: Page) =>
  (await new AxeBuilder({ page }).analyze()).violations.filter(({ impact }) => impact === "serious" || impact === "critical");

for (const width of [1440, 390]) {
  test(`the owner makes, changes and removes a list of backup models at ${width}`, { tag: GLOBAL_STATE_TAG }, async ({ page }, info) => {
    const name = `backup-${width}`;
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
    await page.goto("/models/");
    const section = page.getByRole("region", { name: "Backup models" });
    await section.getByRole("button", { name: "Make a list" }).click();
    const editor = page.getByRole("dialog");
    await editor.getByLabel("Name apps will use").fill(name);
    const offered = editor.getByRole("list", { name: "Chat models" }).getByRole("button");
    await offered.first().click();
    await offered.first().click();
    await editor.locator("summary").first().click();
    expect(await seriousIn(page)).toEqual([]);
    await page.screenshot({ path: info.outputPath(`editor-${width}.png`) });
    await editor.getByRole("button", { name: "Save" }).click();
    await expect(section.getByText(`Saved. Apps can now ask for ${name}.`)).toBeVisible();
    // Apps find the name in the same list as every other model.
    await expect(page.locator("li[data-model]").getByRole("button", { name, exact: true })).toBeVisible();
    expect(await seriousIn(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: info.outputPath(`list-${width}.png`) });

    await expect(section.getByText("No answers in the last 7 days.")).toBeVisible();
    const order = await section.locator("li p").first().innerText();
    await section.getByRole("button", { name: `Actions for ${name}` }).click();
    await page.getByRole("menuitem", { name: "Edit" }).click();
    await editor.getByRole("button", { name: /^Move .* down$/ }).first().click();
    await editor.getByRole("button", { name: "Save" }).click();
    await expect(section.locator("li p").first()).toHaveText(order.split(" → ").reverse().join(" → "));

    await section.getByRole("button", { name: `Actions for ${name}` }).click();
    await page.getByRole("menuitem", { name: "Remove" }).click();
    await page.getByRole("alertdialog").or(page.getByRole("dialog")).getByRole("button", { name: "Remove" }).click();
    await expect(section.getByText(`Removed ${name}.`)).toBeVisible();
    await expect(page.locator("li[data-model]").getByRole("button", { name, exact: true })).toHaveCount(0);
  });
}

test("the owner puts decision models in order", { tag: GLOBAL_STATE_TAG }, async ({ page }, info) => {
  const name = "decide-order";
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
  // The test gateway has no decision engines, so give it two. They need not run: this is about the order.
  const engines = await Promise.all([page.request.get("/admin/api/session"), page.request.get("/admin/api/config/sections/model_aliases")]);
  const [session, aliases] = await Promise.all(engines.map((response) => response.json()));
  const added = await page.request.patch("/admin/api/config/changes", {
    headers: { "x-azizam-csrf": session.actor.csrf_token, "x-azizam-admin-action": "1" },
    data: { if_match: { model_aliases: aliases.revision }, items: ["Card", "Processor"].map((label) => ({
      section: "model_aliases", pointer: `/decisions/engines/${label.toLowerCase()}`, op: "set",
      value: { service: "fixture", model: `${label}-v1`, display_name: `${label} decisions` } })) },
  });
  expect(added.ok(), await added.text()).toBe(true);
  await page.goto("/models/");
  const section = page.getByRole("region", { name: "Backup models" });
  await section.getByRole("button", { name: "Make a list" }).click();
  const editor = page.getByRole("dialog");
  await editor.getByLabel("Name apps will use").fill(name);
  await editor.getByRole("combobox", { name: "What it answers" }).click();
  await page.getByRole("option", { name: "Decisions" }).click();
  const offered = editor.getByRole("list", { name: "Decision models" }).getByRole("button");
  await offered.first().click();
  await offered.first().click();
  await editor.locator("summary").first().click();
  await editor.getByLabel("Move on after").fill("2.5");
  expect(await seriousIn(page)).toEqual([]);
  await page.screenshot({ path: info.outputPath("decision-editor.png") });
  await editor.getByRole("button", { name: "Save" }).click();
  await expect(section.getByText(`Saved. Apps can now ask for ${name}.`)).toBeVisible();
  await page.reload(); // what the gateway saved, not what the page remembers
  const row = section.getByRole("list", { name: "Decisions lists" }).getByRole("listitem").filter({ hasText: name });
  await expect(row).toContainText("(moves on after 2.5 s) → ");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await expect(row).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("decision-list.png") });
  await row.getByRole("button", { name: `Actions for ${name}` }).click();
  await page.getByRole("menuitem", { name: "Remove" }).click();
  await page.getByRole("alertdialog").or(page.getByRole("dialog")).getByRole("button", { name: "Remove" }).click();
  await expect(section.getByText(`Removed ${name}.`)).toBeVisible();
});
