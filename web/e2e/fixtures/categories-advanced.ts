import { expect, type Page } from "@playwright/test";

/** The old per-person and per-app rules sit in a closed section under the plain category list. */
export async function openAdvanced(page: Page) {
  const summary = page.locator('details > summary:text-is("Advanced: rules for specific people and apps")');
  await expect(summary).toBeVisible();
  const open = await summary.evaluate((node) => (node.parentElement as HTMLDetailsElement).open);
  // Open it with the keyboard. The category list above loads late and moves this line down, so a
  // mouse click can miss it when the list arrives between the press and the release.
  if (!open) await summary.press("Enter");
  await expect(summary.locator("..")).toHaveAttribute("open", "");
}
