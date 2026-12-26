import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import type { BrowserContext, Locator, Page } from "@playwright/test";
import { expect, fixtureStateDir, GLOBAL_STATE_TAG, ownerApi, test, type Member } from "./fixtures/isolation";
import { fulfilJson } from "./fixtures/intercept";

/*
 * What a person meets when work fails, runs or is paused, walked as they would: on a computer and a phone, in light and
 * dark, on two devices at once, and beside another person who must see none of it. The jobs and the kept requests are
 * real rows of the gateway (job_walks_seed.py). Only what the fixture has no engine for is answered here: the list of
 * models and workflows in Try, and the answer to a new request.
 */

const repo = path.resolve(__dirname, "../..");
const localPython = path.join(repo, "venv/bin/python");
const python = process.env.UI_E2E_PYTHON ?? (existsSync(localPython) ? localPython : "python3");
const LOOKS = [[1440, "light"], [1440, "dark"], [390, "light"], [390, "dark"]] as const;
type Scheme = "light" | "dark";
type Json = Record<string, unknown>;

/** What the gateway stores for a job that failed (gateway/frontend_shapes/media_job.py). The page tells it in words for people. */
const TOO_BUSY = "The gateway is too busy to run this job now. Try again later.";
const TOO_SLOW = "The backend did not finish this job in time.";
const NOT_ACCEPTED = "The gateway did not accept this job's inputs.";
const failedAs = (code: string, category: string, retryable: boolean) => ({
  error_info: { error_code: code, error_category: category, retryable },
});

function seed(baseURL: string, commands: { add?: Json[]; end?: Json[] }): string[] {
  const state = fixtureStateDir(Number(new URL(baseURL).port));
  return JSON.parse(execFileSync(python, [path.join(__dirname, "job_walks_seed.py"), state], {
    input: JSON.stringify(commands), encoding: "utf8", cwd: repo,
  }));
}

async function look(page: Page, width: number, scheme: Scheme) {
  await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await page.addInitScript((theme) => localStorage.setItem("theme", theme), scheme);
}

/** Another device of the same person: signed in, with nothing of the first one's tab. */
async function otherDevice(member: Member, open: BrowserContext[], width: number, scheme: Scheme) {
  const context = await member.context.browser()!.newContext({
    baseURL: new URL(member.page.url()).origin,
    storageState: { cookies: await member.context.cookies(), origins: [] },
  });
  open.push(context);
  const page = await context.newPage();
  await look(page, width, scheme);
  await answerTryLists(page);
  return page;
}

/** A capture to look at, of a page that does not scroll sideways and has no accessibility fault. */
async function shot(page: Page, name: string, width: number, scheme: Scheme) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect.soft(overflow, `${name}: no sideways scroll`).toBeLessThanOrEqual(0);
  const { violations } = await new AxeBuilder({ page }).include("main").analyze();
  expect.soft(violations.map((item) => `${item.id}: ${item.nodes[0]?.html}`), `${name}: accessibility`).toEqual([]);
  await page.screenshot({ path: path.resolve(__dirname, `../test-results/screens/job-walks/${name}-${width}-${scheme}.png`) });
}

const VIDEO = {
  id: "video.generate.demo-video", short_id: "demo-video", title: "Demo video", capability: "video", engine_binding: "comfyui",
  native_route: "/gateway/v1/workflows/demo-video/run",
  inputs: [
    { name: "prompt", type: "string", required: true, accepted: true },
    { name: "duration", type: "integer", default: 5, minimum: 1, maximum: 20, accepted: true, label: "length in seconds" },
  ],
  outputs: [{ kind: "video", media_type: "video/mp4" }],
  example_request: {
    method: "POST", path: "/v1/videos", content_type: "application/json", body: { model: "demo-video", prompt: "A teal clip." }, form: {}, files: {},
  },
  openapi: { execution: { async: {
    submit: { path: "/v1/videos" }, fields: { prompt: { in: "body", field: "prompt" }, duration: { in: "body", field: "duration" } },
    poll: { path: "/v1/videos/{video_id}" }, content: { path: "/v1/videos/{video_id}/content" },
  } } },
};
const SONG = {
  id: "audio.generate.demo-song", short_id: "demo-song", title: "Demo song", capability: "music", engine_binding: "comfyui",
  native_route: "/v1/audio/generate",
  inputs: [
    { name: "prompt", type: "string", required: true, accepted: true },
    { name: "lyrics", type: "string", accepted: true },
  ],
  outputs: [{ kind: "audio", media_type: "audio/mpeg" }],
  example_request: {
    method: "POST", path: "/v1/audio/generate", content_type: "application/json", body: { model: "demo-song", prompt: "A teal song." }, form: {}, files: {},
  },
};

/** The fixture offers chat only. Add a model for pictures and a workflow for videos and for songs. */
async function answerTryLists(page: Page) {
  await page.route("**/me/api/models/catalog*", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await fulfilJson(route, { ...body, models: [...(body.models ?? []), {
      id: "demo-picture", name: "Demo picture", capability: "image", locality: "local",
      capabilities: [{ intent: "image.generate", input_modalities: ["text"] }],
    }] }, { response });
  });
  await page.route("**/me/api/workflows", (route) => fulfilJson(route, {
    schema_version: 1, object: "workflow.catalog", discovery_url: "/gateway/v1/workflows", workflows: [VIDEO, SONG],
  }));
}

const PICTURE_WORDS = "A lighthouse in a storm, painted in oil";
const VIDEO_WORDS = "A paper boat goes down a small stream";
const SONG_WORDS = "A slow song about the first snow";
const pictureRequest = { route: "/gateway/v1/media/jobs/image-generations", body: { model: "demo-picture", prompt: PICTURE_WORDS } };
const videoRequest = { route: "/v1/videos", body: { model: "demo-video", prompt: VIDEO_WORDS, duration: 12 } };
const songRequest = {
  route: "/gateway/v1/media/jobs",
  body: { intent: "audio.generate", request: { model: "demo-song", prompt: SONG_WORDS, lyrics: "White on the roof" } },
};

const open: BrowserContext[] = [];
test.afterEach(async ({ isolated: _isolated }) => {
  await Promise.all(open.splice(0).map((context) => context.close()));
});

const failures = (page: Page) => page.getByRole("region", { name: "Not finished" });
const cardOf = (page: Page, words: string): Locator => failures(page).getByRole("listitem").filter({ hasText: words });

async function start(member: Member, width: number, scheme: Scheme) {
  await look(member.page, width, scheme);
  await answerTryLists(member.page);
  await member.page.goto("/");
  await expect(member.page.getByRole("heading", { level: 1 })).toBeVisible();
}

for (const [width, scheme] of LOOKS) {
  test(`failed work is on every device with its reason and words, fills the form in again, and goes everywhere when dismissed, at ${width} ${scheme}`, async ({ isolated, baseURL }) => {
    test.setTimeout(120_000);
    const member = await isolated.member({ name: "Robin" });
    seed(baseURL!, { add: [
      { person: member.userId, app: member.appId, intent: "image.generate", status: "failed", ago: 4000, error: TOO_SLOW, ...failedAs("timeout", "timeout", true), request: pictureRequest },
      { person: member.userId, app: member.appId, intent: "video.generate", status: "failed", ago: 2000, error: TOO_BUSY, ...failedAs("capacity", "capacity", true), request: videoRequest },
      { person: member.userId, app: member.appId, intent: "audio.generate", status: "failed", ago: 600, error: NOT_ACCEPTED, ...failedAs("invalid_input", "invalid_input", false), request: songRequest },
    ] });
    await start(member, width, scheme);
    const second = await otherDevice(member, open, width, scheme);
    await second.goto("/");
    for (const page of [member.page, second]) {
      await expect(cardOf(page, PICTURE_WORDS)).toBeVisible();
      await expect(cardOf(page, VIDEO_WORDS)).toBeVisible();
      await expect(cardOf(page, SONG_WORDS)).toBeVisible();
    }
    await shot(second, "1-home-failed", width, scheme);
    await expect.soft(cardOf(second, PICTURE_WORDS)).toContainText("This took too long, so it was stopped.");
    await expect.soft(cardOf(second, VIDEO_WORDS)).toContainText("The gateway was too busy to make this.");
    await expect.soft(cardOf(second, SONG_WORDS)).toContainText("Change it and try again.");
    // The same request can work later when the gateway was busy. One it did not accept has to be changed.
    await expect.soft(cardOf(second, VIDEO_WORDS).getByRole("link", { name: "Try again" })).toBeVisible();
    await expect.soft(cardOf(second, SONG_WORDS).getByRole("link", { name: "Edit and run again" })).toBeVisible();

    for (const [name, words, extra] of [["picture", PICTURE_WORDS, null], ["video", VIDEO_WORDS, "12"], ["song", SONG_WORDS, "White on the roof"]] as const) {
      await cardOf(second, words).getByRole("link", { name: /again/ }).click();
      await expect(second.getByRole("textbox", { name: /^prompt/i })).toHaveValue(words);
      await expect(second.getByRole("button", { name: "Run", exact: true })).toBeEnabled();
      if (extra) {
        const more = second.getByText("More options", { exact: true });
        if (await more.count()) await more.click();
        const value = name === "video" ? second.getByRole("spinbutton") : second.getByRole("textbox", { name: /lyrics/i });
        await expect(value).toHaveValue(extra);
      }
      await shot(second, `1-try-${name}-again`, width, scheme);
      await second.goto("/");
      await expect(cardOf(second, words), "nothing was sent, so the failure is still there").toBeVisible();
    }

    await cardOf(second, SONG_WORDS).getByRole("button", { name: /^Dismiss: / }).click();
    await expect(cardOf(second, SONG_WORDS)).toHaveCount(0);
    await member.page.reload();
    await expect(cardOf(member.page, VIDEO_WORDS)).toBeVisible();
    await expect(cardOf(member.page, SONG_WORDS)).toHaveCount(0);
    await member.page.goto("/library/");
    await expect(cardOf(member.page, VIDEO_WORDS)).toBeVisible();
    await shot(member.page, "1-library-failed", width, scheme);
  });

  test(`running work opens with its words and time and can be cancelled, also when an assistant started it, and nobody else sees it, at ${width} ${scheme}`, async ({ isolated, baseURL }) => {
    test.setTimeout(120_000);
    const member = await isolated.member({ name: "Robin" });
    const engine = `walk-${isolated.namespace}`;
    const other = await isolated.member({ name: "Kim" });
    const [ahead, waiting, song, picture] = seed(baseURL!, { add: [
      { person: other.userId, app: other.appId, intent: "video.generate", status: "queued", ago: 300, engine },
      { person: member.userId, app: member.appId, intent: "video.generate", status: "queued", ago: 200, engine, request: videoRequest },
      // An assistant's work: it carries the person, and no app of theirs.
      { person: member.userId, intent: "audio.generate", status: "running", ago: 160, making_for: 150, request: songRequest },
      { person: member.userId, app: member.appId, intent: "image.generate", status: "running", ago: 40, making_for: 30, reading: 40, request: pictureRequest },
    ] });
    try {
      await start(member, width, scheme);
      const page = member.page;
      const recent = page.getByRole("list", { name: "Recent work" });
      await expect(recent.getByText("Waiting its turn. 1 ahead of you.")).toBeVisible();
      await expect(recent.getByRole("progressbar")).toHaveCount(1);
      await shot(page, "2-home-running", width, scheme);

      await recent.getByRole("link", { name: /audio|song/i }).press("Enter");
      const job = page.getByRole("region", { name: "Job result" });
      await expect(job).toContainText(SONG_WORDS);
      await expect(job.getByText(/2 min so far\./)).toBeVisible();
      await shot(page, "2-job-running", width, scheme);
      const second = await otherDevice(member, open, width, scheme);
      await second.goto(`/library/?job=${song}`);
      await expect(second.getByRole("region", { name: "Job result" })).toContainText(SONG_WORDS);
      await job.getByRole("button", { name: "Cancel" }).click();
      const question = page.getByRole("dialog");
      await expect(question).toBeVisible();
      await shot(page, "2-cancel-question", width, scheme);
      await question.getByRole("button", { name: /^Cancel the/ }).click();
      await expect(question).toHaveCount(0);
      await expect(job.getByText(/^Stopping your/)).toBeVisible();
      await expect(page.getByRole("link", { name: /^Stopping your/ }), "its tile says it too").toBeVisible();
      await shot(page, "2-stopping", width, scheme);
      seed(baseURL!, { end: [{ job_id: song, status: "canceled" }] });
      await second.reload();
      await expect(second.getByRole("heading", { name: /was canceled/ })).toBeVisible();
      await expect(second.getByRole("link", { name: "Make it again" })).toBeVisible();
      const make = (await second.getByRole("link", { name: "Make it again" }).boundingBox())!;
      const sent = (await second.getByRole("link", { name: "See what you sent" }).boundingBox())!;
      expect.soft(sent.x - (make.x + make.width), "the two links stand apart").toBeGreaterThanOrEqual(8);
      await shot(second, "2-canceled", width, scheme);

      await page.goto(`/library/?job=${waiting}`);
      await expect(job).toContainText(VIDEO_WORDS);
      await shot(page, "2-job-waiting", width, scheme);
      await job.getByRole("button", { name: "Cancel" }).click();
      await page.getByRole("dialog").getByRole("button", { name: "Cancel the video" }).click();
      await expect(page.getByRole("heading", { name: "Video was canceled" })).toBeVisible();

      await start(other, width, scheme);
      await expect(other.page.getByText(PICTURE_WORDS)).toHaveCount(0);
      await expect(other.page.getByRole("list", { name: "Recent work" }).getByRole("listitem")).toHaveCount(1);
      await other.page.goto(`/library/?job=${picture}`);
      await expect(other.page.getByText("This is not here any more. If it finished, it is in your Library.")).toBeVisible();
      await expect(other.page.getByRole("button", { name: "Cancel" })).toHaveCount(0);
      await shot(other.page, "2-other-person", width, scheme);
      const session = await (await other.context.request.get("/me/api/session")).json();
      const refused = await other.context.request.post(`/me/api/jobs/${picture}/cancel`, {
        headers: { "x-azizam-user-action": "1", "x-azizam-csrf": session.csrf_token },
      });
      expect(refused.status(), "another person's job is not there").toBe(404);
    } finally {
      const left = [ahead, waiting, song, picture];
      for (const job_id of left) {
        try {
          seed(baseURL!, { end: [{ job_id, status: "canceled" }] });
        } catch {
          // It has ended already.
        }
      }
    }
  });

  test(`the Library shows a song and a 3D model while they are made, at ${width} ${scheme}`, async ({ isolated, baseURL }) => {
    const member = await isolated.member({ name: "Robin" });
    const jobs = seed(baseURL!, { add: [
      { person: member.userId, app: member.appId, intent: "audio.generate", status: "running", ago: 80, making_for: 70, request: songRequest },
      { person: member.userId, app: member.appId, intent: "mesh.generate", status: "running", ago: 50, making_for: 45 },
    ] });
    try {
      await start(member, width, scheme);
      await member.page.goto("/library/");
      await expect(member.page.getByRole("link", { name: "Making your 3D model" })).toBeVisible();
      await expect(member.page.getByRole("link", { name: /^Making your (song|audio)$/ })).toBeVisible();
      await shot(member.page, "3-library-making", width, scheme);
      await member.page.getByRole("link", { name: "Making your 3D model" }).click();
      const job = member.page.getByRole("region", { name: "Job result" });
      await expect(job.getByRole("heading", { name: "Your 3D model" })).toBeVisible();
      await expect(job.getByRole("button", { name: "Cancel" })).toBeVisible();
      await shot(member.page, "3-library-model-open", width, scheme);
    } finally {
      seed(baseURL!, { end: jobs.map((job_id) => ({ job_id, status: "canceled" })) });
    }
  });

  test(`a pause says until when, and what still works, at ${width} ${scheme}`, { tag: GLOBAL_STATE_TAG }, async ({ page, isolated, request }) => {
    test.setTimeout(120_000);
    const owner = await ownerApi(request);
    const member = await isolated.member({ name: "Robin" });
    const made = (await owner.send("POST", "/admin/api/engine-modes", {
      name: "Film evening", reason: "The computer is needed for a film.", engines: ["capture-engine", "litellm"],
    })) as { modes: { id: string; name: string }[] };
    const mode = made.modes.find((item) => item.name === "Film evening")!.id;
    try {
      await owner.send("POST", `/admin/api/engine-modes/${mode}/start`, { ends_at: Math.floor(Date.now() / 1000) + 7200 });
      await look(member.page, width, scheme);
      for (const [name, address] of [["home", "/"], ["status", "/status/"], ["models", "/models/"]] as const) {
        await member.page.goto(address);
        await expect(member.page.getByRole("heading", { level: 1 })).toBeVisible();
        await member.page.waitForLoadState("networkidle");
        // One of the two copies of the gateway's state is on screen at each width; Home on a phone shows neither.
        await expect.soft(member.page.getByText("Nothing turned on")).toHaveCount(0);
        if (name !== "models") await expect.soft(member.page.getByText(/^Chat is paused until about .+: The computer is needed for a film\.$/).first()).toBeVisible();
        await shot(member.page, `4-${name}-paused`, width, scheme);
      }
      await member.page.goto("/try/");
      await member.page.getByRole("textbox", { name: /^(Prompt|Question|Message)/ }).first().fill("What can I cook with leeks?");
      await member.page.getByRole("button", { name: "Run", exact: true }).click();
      await expect.soft(member.page.getByText(/paused until about/).first()).toBeVisible();
      await shot(member.page, "4-try-paused", width, scheme);
      await look(page, width, scheme);
      await page.goto("/status/");
      await page.waitForLoadState("networkidle");
      await shot(page, "4-status-owner-paused", width, scheme);
    } finally {
      await owner.send("POST", "/admin/api/engine-modes/normal", {});
      await owner.send("DELETE", `/admin/api/engine-modes/${mode}`);
    }
  });
}

for (const [width, scheme] of [LOOKS[0], LOOKS[3]] as const) {
  test(`a refused Try again keeps the failure, and an accepted one puts it away everywhere, at ${width} ${scheme}`, async ({ isolated, baseURL }) => {
    test.setTimeout(120_000);
    const member = await isolated.member({ name: "Robin" });
    await start(member, width, scheme);
    const page = member.page;
    const queued = () => seed(baseURL!, { add: [{ person: member.userId, app: member.appId, intent: "image.generate", status: "queued" }] })[0];
    const [first, again] = [queued(), queued()];
    let answer: { status: number; body: Json } = { status: 202, body: { id: first, job_id: first, status: "queued" } };
    await page.route("**/gateway/v1/media/jobs/image-generations", (route) => fulfilJson(route, answer.body, { status: answer.status }));
    try {
      await page.goto("/try/?capability=image&model=demo-picture");
      await page.getByRole("textbox", { name: /^prompt/i }).fill(PICTURE_WORDS);
      await page.getByRole("button", { name: "Run", exact: true }).click();
      await expect(page.getByText("We couldn’t make this").or(page.getByRole("button", { name: "Run", exact: true })).first()).toBeVisible();
      seed(baseURL!, { end: [
        { job_id: first, status: "running" },
        { job_id: first, status: "failed", error: TOO_BUSY, ...failedAs("capacity", "capacity", true) },
      ] });
      await expect.soft(page.getByText(/^The gateway was too busy to make this\./).first()).toBeVisible({ timeout: 40_000 });
      await shot(page, "5-try-picture-failed", width, scheme);

      const home = page.getByRole("link", { name: "Home", exact: true }).first();
      await home.click();
      await expect(cardOf(page, PICTURE_WORDS)).toBeVisible();
      answer = { status: 503, body: { error: { message: "Pictures are paused until about 9:00 PM: A film is on.", type: "server_error", code: "engine_held" } } };
      await cardOf(page, PICTURE_WORDS).getByRole("link", { name: "Try again" }).click();
      await expect(page.getByText("Pictures are paused until about 9:00 PM: A film is on.", { exact: true }).first()).toBeVisible();
      await expect(page.getByRole("textbox", { name: /^prompt/i })).toHaveValue(PICTURE_WORDS);
      await shot(page, "5-try-again-refused", width, scheme);
      await home.click();
      await expect(cardOf(page, PICTURE_WORDS), "a refused request does not end the failure").toBeVisible();
      const second = await otherDevice(member, open, width, scheme);
      await second.goto("/");
      await expect(failures(second)).toBeVisible();

      answer = { status: 202, body: { id: again, job_id: again, status: "queued" } };
      const dismissed = page.waitForResponse((response) => response.url().endsWith("/me/api/jobs/dismiss"));
      await cardOf(page, PICTURE_WORDS).getByRole("link", { name: "Try again" }).click();
      expect((await dismissed).ok()).toBe(true);
      await home.click();
      await expect(page.getByRole("list", { name: "Recent work" })).toBeVisible();
      await expect(failures(page)).toHaveCount(0);
      await shot(page, "5-home-sent-again", width, scheme);
      await second.reload();
      await expect(second.getByRole("list", { name: "Recent work" })).toBeVisible();
      await expect(failures(second)).toHaveCount(0);
    } finally {
      seed(baseURL!, { end: [{ job_id: again, status: "canceled" }] });
    }
  });
}
