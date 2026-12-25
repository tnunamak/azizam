import { type Page } from "@playwright/test";
import { expect, test } from "./fixtures/isolation";
import { fulfilJson } from "./fixtures/intercept";

// What a person asked for and did not get stays on Home and in the Library until they dismiss it, and work in
// progress can be opened: its time and Cancel, which asks first.
const seconds = () => Math.floor(Date.now() / 1000);
const failed = (id: string, error: string) => ({
  job_id: id, intent: "video.generate", status: "failed", created_at: seconds() - 7200, updated_at: seconds() - 3600, assets: [], error,
});
const making = () => ({
  job_id: "mj_making", intent: "video.generate", status: "running", phase: "making", created_at: seconds() - 90,
  updated_at: seconds(), making_started_at: seconds() - 40, typical_seconds: 120, assets: [],
});

async function serve(page: Page, width: number, scheme: "light" | "dark") {
  await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await page.addInitScript((theme) => localStorage.setItem("theme", theme), scheme);
  await page.route(/\/me\/api\/jobs(\?.*)?$/, (route) => fulfilJson(route, {
    jobs: [
      failed("mj_a", "There was not enough room to make this video. Try again in a minute."),
      failed("mj_b", "This took too long, so it was stopped."),
    ],
    next_cursor: null,
  }));
}

test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

for (const [width, scheme] of [[390, "light"], [390, "dark"], [1440, "light"], [1440, "dark"]] as const) {
  test(`a failure stays on Home and in the Library until it is dismissed at ${width} ${scheme}`, async ({ page }) => {
    await serve(page, width, scheme);
    await page.goto("/");
    const cards = page.getByRole("region", { name: "Not finished" });
    await expect(cards.getByText("Your video didn’t finish:")).toHaveCount(2);
    await expect(cards.getByText("There was not enough room to make this video. Try again in a minute.")).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow, "no sideways scroll").toBeLessThanOrEqual(0);
    await page.screenshot({ path: test.info().outputPath(`home-unfinished-${width}-${scheme}.png`) });

    await cards.getByRole("button", { name: /^Dismiss: / }).first().press("Enter");
    await expect(cards.getByText("Your video didn’t finish:")).toHaveCount(1);
    await expect(cards.getByRole("button", { name: /^Dismiss: / })).toBeFocused();

    await page.goto("/library/");
    await expect(cards.getByText("This took too long, so it was stopped.")).toBeVisible();
    await expect(cards.getByText("There was not enough room to make this video. Try again in a minute.")).toHaveCount(0);
    await page.screenshot({ path: test.info().outputPath(`library-unfinished-${width}-${scheme}.png`) });
    await cards.getByRole("button", { name: /^Dismiss: / }).click();
    await expect(cards).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Library" })).toBeVisible();
    await expect(cards).toHaveCount(0);
  });

  test(`work in progress opens with its time and a Cancel that asks first at ${width} ${scheme}`, async ({ page }) => {
    await serve(page, width, scheme);
    await page.route("**/me/api/jobs/mj_making", (route) => fulfilJson(route, { job: making() }));
    await page.goto("/library/?job=mj_making");
    const job = page.getByRole("region", { name: "Job result" });
    await expect(job.getByRole("heading", { name: "Your video" })).toBeVisible();
    await expect(job.getByText(/Usually about 2 min; \d+ s so far\./)).toBeVisible();
    await job.getByRole("button", { name: "Cancel" }).click();
    const question = page.getByRole("dialog", { name: "Cancel this video?" });
    await expect(question).toBeVisible();
    await page.screenshot({ path: test.info().outputPath(`library-job-cancel-${width}-${scheme}.png`) });
    await question.getByRole("button", { name: "Keep making it" }).click();
    await expect(question).toHaveCount(0);
    await expect(job.getByRole("button", { name: "Cancel" })).toBeVisible();
  });
}
