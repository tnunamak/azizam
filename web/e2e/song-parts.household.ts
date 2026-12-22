import { spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { expect, test, type APIRequestContext, type BrowserContext, type Page } from "@playwright/test";

/*
 * A recording made by one of the person's other apps is split into parts from the Library, and a file is split from
 * Try, against a real gateway and the stand-in separator (tests/support/stems_engine_app.py). The household's owner
 * adds that engine through the route the web page uses, and takes it away at the end.
 */
test.describe.configure({ mode: "serial" });

const repo = path.resolve(__dirname, "../..");
const localPython = path.join(repo, "venv/bin/python");
const python = process.env.UI_E2E_PYTHON ?? (existsSync(localPython) ? localPython : "python3");
const ENGINE = "song-splitter";
let engine: ChildProcess;
let engineUrl: string;
let signedIn: Awaited<ReturnType<BrowserContext["storageState"]>>;
let page: Page;
type Plan = { id: string; plan: { name: string; can_use: unknown } };
let listedPlan: Plan | undefined;

/** Six seconds of a 220 Hz tone, as the WAV a person would upload. */
function songWav(): Buffer {
  const rate = 8000;
  const data = Buffer.alloc(rate * 6 * 2);
  for (let n = 0; n < rate * 6; n += 1)
    data.writeInt16LE(Math.round(8000 * Math.sin(n / 9000) * Math.sin((2 * Math.PI * 220 * n) / rate)), n * 2);
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + data.length, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(rate, 24);
  head.writeUInt32LE(rate * 2, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(data.length, 40);
  return Buffer.concat([head, data]);
}

async function ownerHeaders(request: APIRequestContext, revision?: string) {
  const session = await (await request.get("/admin/api/session")).json();
  return { "x-azizam-csrf": session.actor.csrf_token, "x-azizam-user-action": "1", ...(revision ? { "if-match": revision } : {}) };
}
const registryRevision = async (request: APIRequestContext) =>
  (await request.get("/admin/api/operator/service-registry")).headers().etag;

async function setPlan(request: APIRequestContext, { id }: Plan, plan: Plan["plan"]) {
  const saved = await request.put(`/admin/api/access-plans/${id}`, { headers: await ownerHeaders(request), data: plan });
  expect(saved.ok(), await saved.text()).toBe(true);
}

test.beforeAll(async ({ baseURL, browser }, testInfo) => {
  const port = Number(new URL(baseURL!).port);
  engineUrl = `http://127.0.0.1:${port + 2}`;
  engine = spawn(
    python,
    ["-m", "uvicorn", "tests.support.stems_engine_app:app", "--port", new URL(engineUrl).port, "--lifespan", "off"],
    { cwd: repo, stdio: "ignore", env: { NODE_ENV: "test", PATH: process.env.PATH, HOME: testInfo.outputDir, PYTHONPATH: repo, PYTHONDONTWRITEBYTECODE: "1" } },
  );
  await expect.poll(() => fetch(`${engineUrl}/v1/models`).then((r) => r.status, () => 0), { timeout: 30_000 }).toBe(200);
  const seed = JSON.parse(await readFile(path.resolve(__dirname, `../test-results/household-manifest-${port}.json`), "utf8"));
  const context = await browser.newContext({ baseURL, extraHTTPHeaders: { origin: baseURL! } });
  const signIn = await context.newPage();
  await signIn.goto("/sign-in/");
  await signIn.getByLabel("Email", { exact: true }).fill(seed.owner_email);
  await signIn.getByLabel("Password", { exact: true }).fill(seed.password);
  await signIn.getByRole("button", { name: "Sign in", exact: true }).click();
  await signIn.waitForURL((url) => !url.pathname.includes("/sign-in"));
  signedIn = await context.storageState();
  const added = await signIn.request.post("/admin/api/operator/services", {
    headers: await ownerHeaders(signIn.request, await registryRevision(signIn.request)),
    data: {
      id: ENGINE, definition: "openai-compatible", name: ENGINE, disabled: true, capabilities: ["audio.separate"],
      models: ["two-parts", "four-parts"].map((id) => ({ id, public_name: id })),
      values: { address: engineUrl, dispatch: "protocol", protocol_description: "audio-separate" },
    },
  });
  expect(added.ok(), await added.text()).toBe(true);
  const enabled = await signIn.request.patch(`/admin/api/operator/services/${ENGINE}`, {
    headers: await ownerHeaders(signIn.request, await registryRevision(signIn.request)),
    data: { enabled: true },
  });
  expect(enabled.ok(), await enabled.text()).toBe(true);
  // Work an engine adds is open to a plan for every type of work, and to no plan that lists its types.
  const plans = (await (await signIn.request.get("/admin/api/access-plans")).json()).access_plans as Plan[];
  listedPlan = plans.find((row) => row.plan.name === "Builder")!;
  await setPlan(signIn.request, listedPlan, { ...listedPlan.plan, can_use: "all" });
  await context.close();
});
test.afterAll(async ({ playwright, baseURL }) => {
  const owner = await playwright.request.newContext({ baseURL, storageState: signedIn, extraHTTPHeaders: { origin: baseURL! } });
  await owner.delete(`/admin/api/operator/services/${ENGINE}`, { headers: await ownerHeaders(owner, await registryRevision(owner)) });
  if (listedPlan) await setPlan(owner, listedPlan, listedPlan.plan);
  await owner.dispose();
  engine?.kill("SIGTERM");
});
test.beforeEach(async ({ browser, baseURL }) => {
  const context = await browser.newContext({ baseURL, storageState: signedIn, extraHTTPHeaders: { origin: baseURL! } });
  page = await context.newPage();
});
test.afterEach(() => page.context().close());

const finishSplit = () => fetch(`${engineUrl}/test/finish`, { method: "POST" });

/** Playback really moves: the browser fetched the part's own file and decoded it. */
const plays = (page: Page) =>
  expect.poll(() => page.evaluate(() =>
    Array.from(document.querySelectorAll("audio")).some((audio) => !audio.paused && audio.currentTime > 0)));

test("a recording in the Library is split, the page is left and opened again, and the parts play next to the song", async () => {
  const { assets } = await (await page.request.get("/me/api/media?limit=40&kind=audio")).json();
  const song = assets[0].asset_id as string;
  await page.goto(`/library/?asset=${song}`);
  await page.getByRole("button", { name: "Split into parts" }).click();
  const ask = page.getByRole("dialog", { name: "Split into parts" });
  await ask.getByRole("radio", { name: "Vocals, drums, bass and the rest" }).click();
  await ask.getByRole("button", { name: "Split into parts" }).click();
  await expect(page.getByText("Splitting your song…")).toBeVisible();

  await page.goto("/account/");
  await page.goto(`/library/?asset=${song}`);
  await expect(page.getByText("Splitting your song…")).toBeVisible();
  await finishSplit();
  const parts = page.getByRole("group", { name: "Made from this" });
  await expect(parts.getByRole("button", { name: /^Play / })).toHaveCount(4, { timeout: 30_000 });
  for (const name of ["Vocals", "Drums", "Bass", "Other"])
    await expect(parts.getByRole("button", { name: new RegExp(`^Open ${name}`) })).toBeVisible();
  // Four new items and no second copy of the recording.
  const after = await (await page.request.get("/me/api/media?limit=40&kind=audio")).json();
  expect(after.assets).toHaveLength(assets.length + 4);
  await parts.getByRole("button", { name: /^Play Drums/ }).click();
  await plays(page).toBe(true);
});

test("Try splits an uploaded song into two named parts that play and download", async () => {
  await page.goto("/try/");
  await page.getByRole("tab", { name: "Song parts" }).click();
  const panel = page.getByRole("tabpanel", { name: "Song parts" });
  // The forms of the other tasks stay loaded, but only this one shows.
  await expect(page.getByRole("tabpanel")).toHaveCount(1);
  await panel.locator("[data-media-file-input]").setInputFiles({ name: "song.wav", mimeType: "audio/wav", buffer: songWav() });
  await expect(panel.getByRole("combobox", { name: "Which parts" })).toHaveText("Vocals and instruments");
  await panel.getByRole("button", { name: "Split into parts" }).click();
  await expect(panel.getByText("Splitting your song…")).toBeVisible();
  await finishSplit();
  await expect(panel.getByRole("group", { name: "Accompaniment" })).toBeVisible({ timeout: 30_000 });
  const download = page.waitForEvent("download");
  await panel.getByRole("link", { name: "Download Vocals" }).click();
  expect((await download).suggestedFilename()).toMatch(/\.wav$/);
  await panel.getByRole("group", { name: "Vocals" }).locator("audio").evaluate((audio: HTMLAudioElement) => {
    audio.muted = true;
    return audio.play();
  });
  await plays(page).toBe(true);
});
