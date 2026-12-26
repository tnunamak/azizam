import { type Page } from "@playwright/test";
import { expect, test } from "./fixtures/isolation";
import { fulfilJson } from "./fixtures/intercept";
import { seedWork } from "./fixtures/work-seed";

// What a person asked for and did not get stays on Home and in the Library until they dismiss it, and work in
// progress can be opened: its time and Cancel, which asks first.
const reason = "The engine couldn't finish this request. Try a smaller request.";
const seconds = () => Math.floor(Date.now() / 1000);
// The time so far needs `making_started_at`, which the gateway does not send yet: job-card.spec.tsx has it.
const making = () => ({
  job_id: "mj_making", intent: "video.generate", status: "running", phase: "making", created_at: seconds() - 90,
  updated_at: seconds(), typical_seconds: 120, assets: [],
});

async function show(page: Page, width: number, scheme: "light" | "dark") {
  await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await page.addInitScript((theme) => localStorage.setItem("theme", theme), scheme);
}

async function serve(page: Page, width: number, scheme: "light" | "dark") {
  await show(page, width, scheme);
  await page.route(/\/me\/api\/jobs(\?.*)?$/, (route) => fulfilJson(route, {
    jobs: [],
    next_cursor: null,
  }));
}

test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

for (const [width, scheme] of [[390, "light"], [390, "dark"], [1440, "light"], [1440, "dark"]] as const) {
  test(`a failure stays on Home and in the Library until it is dismissed at ${width} ${scheme}`, async ({ isolated, baseURL }) => {
    // Real failures of a real person: the gateway keeps the dismissal, so a made-up list would bring them back.
    const { page, userId: person, appId: app } = await isolated.member({ name: "Robin" });
    await show(page, width, scheme);
    const failed = { person, app, intent: "video.generate", status: "failed" };
    seedWork(baseURL!, { add: [
      { ...failed, ago: 3600, error: "CUDA out of memory" }, // told as `reason`
      { ...failed, ago: 7200, error: "Stopped at step 4" }, // no words for people, so no reason
    ] });
    await page.goto("/");
    const cards = page.getByRole("region", { name: "Not finished" });
    await expect(cards.getByText("Your video didn’t finish:")).toHaveCount(2);
    await expect(cards.getByText(reason)).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow, "no sideways scroll").toBeLessThanOrEqual(0);
    await page.screenshot({ path: test.info().outputPath(`home-unfinished-${width}-${scheme}.png`) });

    // The card goes before the gateway has answered, so each dismissal is awaited before the page is left.
    const kept = () => page.waitForResponse((answer) => answer.url().endsWith("/me/api/jobs/dismiss") && answer.ok());
    let answered = kept();
    await cards.getByRole("button", { name: /^Dismiss: / }).first().press("Enter");
    await expect(cards.getByText("Your video didn’t finish:")).toHaveCount(1);
    await expect(cards.getByRole("button", { name: /^Dismiss: / })).toBeFocused();
    await answered;

    await page.goto("/library/");
    await expect(cards.getByText("Your video didn’t finish:")).toHaveCount(1);
    await expect(cards.getByText(reason)).toHaveCount(0);
    await page.screenshot({ path: test.info().outputPath(`library-unfinished-${width}-${scheme}.png`) });
    answered = kept();
    await cards.getByRole("button", { name: /^Dismiss: / }).click();
    await expect(cards).toHaveCount(0);
    await answered;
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
    await expect(job.getByText("Making your video. Usually about 2 min.")).toBeVisible();
    await job.getByRole("button", { name: "Cancel" }).click();
    const question = page.getByRole("dialog", { name: "Cancel this video?" });
    await expect(question).toBeVisible();
    await page.screenshot({ path: test.info().outputPath(`library-job-cancel-${width}-${scheme}.png`) });
    await question.getByRole("button", { name: "Keep making it" }).click();
    await expect(question).toHaveCount(0);
    await expect(job.getByRole("button", { name: "Cancel" })).toBeVisible();
  });

  test(`work that waits its turn says so, with no bar, on Home and in the Library at ${width} ${scheme}`, async ({ page }) => {
    await serve(page, width, scheme);
    const jobs = [
      { ...making(), job_id: "mj_waiting", phase: "waiting", queue_position: 2 },
      making(),
    ];
    await page.route(/\/me\/api\/jobs\?.*watch=1/, (route) => fulfilJson(route, { jobs, next_cursor: null, polled_at: seconds() }));
    await page.route("**/me/api/home", async (route) => {
      const response = await route.fetch();
      await fulfilJson(route, {
        ...(await response.json()),
        receipts: jobs.map((job) => ({
          request_id: `r_${job.job_id}`, job_id: job.job_id, intent: job.intent, path: "/v1/videos", status: "running",
          accepted_at_ms: (seconds() - 90) * 1000,
        })),
      }, { response });
    });
    await page.goto("/");
    const recent = page.getByRole("list", { name: "Recent work" });
    await expect(recent.getByText("Waiting its turn. 2 ahead of you.")).toBeVisible();
    await expect(recent.getByText("Usually about 2 min", { exact: true })).toBeVisible();
    await expect(recent.getByRole("progressbar")).toHaveCount(0);
    await page.screenshot({ path: test.info().outputPath(`home-waiting-${width}-${scheme}.png`) });

    await page.goto("/library/");
    const waiting = page.getByRole("link", { name: "Your video: Waiting its turn" });
    await expect(waiting).toBeVisible();
    await expect(page.getByRole("link", { name: "Making your video" })).toBeVisible();
    const tile = page.locator("div.aspect-square", { has: waiting }).first();
    const fits = await tile.evaluate((node) => node.scrollHeight <= node.clientHeight + 1 && node.scrollWidth <= node.clientWidth + 1);
    expect(fits, "the words fit the tile").toBe(true);
    await page.screenshot({ path: test.info().outputPath(`library-waiting-${width}-${scheme}.png`) });
  });
}
