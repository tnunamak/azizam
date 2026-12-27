// Walks through the console. One JSON line for each claim: {name, ok, expected, saw}. Input: one JSON object on stdin.
import { createRequire } from "node:module";
import { readFileSync, writeFileSync } from "node:fs";

const told = JSON.parse(readFileSync(0, "utf8"));
const { chromium } = createRequire(told.web + "/package.json")("@playwright/test");
const browser = await chromium.launch(process.env.VERIFY_BROWSER ? { executablePath: process.env.VERIFY_BROWSER } : {});
const context = await browser.newContext({ baseURL: told.base, viewport: { width: 1280, height: 1000 }, reducedMotion: "reduce" });
if (told.cookies) await context.addCookies(told.cookies.map(([name, value]) => ({ name, value, url: told.base })));
const page = await context.newPage();
page.setDefaultTimeout(15000);
const broken = [];
page.on("pageerror", (error) => broken.push(String(error).slice(0, 200)));

const say = (name, ok, expected, saw, known = false) => console.log(JSON.stringify({ name, ok: Boolean(ok), expected, saw: String(saw).slice(0, 900), known }));
const words = async () => (await page.locator("main, [role=dialog]").allInnerTexts().catch(() => [])).join(" ").replace(/\s+/g, " ");
let number = 0;
/** Wait until the page says every fact; the claim names what it doesn't say. */
async function says(name, facts, { within = 15000, screen = true } = {}) {
  const end = Date.now() + within;
  let text = "", missing = facts;
  do {
    text = await words();
    missing = facts.filter((fact) => !(fact instanceof RegExp ? fact.test(text) : text.toLowerCase().includes(String(fact).toLowerCase())));
    if (missing.length) await page.waitForTimeout(250);
  } while (missing.length && Date.now() < end);
  if (screen) {
    number += 1;
    writeFileSync(`${told.evidence}/${String(number).padStart(2, "0")}-${name.replace(/\W+/g, "-")}.txt`, text);
    await page.screenshot({ path: `${told.evidence}/${String(number).padStart(2, "0")}-${name.replace(/\W+/g, "-")}.png` });
  }
  say(name, !missing.length, `the page says ${facts.join(", ")}`, missing.length ? `no ${missing.join(", ")} in: ${text}` : "all of it");
}
/** A part of the walk that can't go on is one red claim; the walk goes on with the next part. */
async function part(name, steps) {
  try { await steps(); } catch (error) { say(name, false, "this part of the walk reaches its end", String(error.message).split("\n").slice(0, 4).join(" ") + " | page: " + (await page.locator("body").innerText().catch(() => "")).replace(/\s+/g, " ").slice(0, 900)); await page.screenshot({ path: `${told.evidence}/stopped-${name.replace(/\W+/g, "-")}.png` }).catch(() => {}); }
}

/** What the gateway really answers, with one point changed: situations that no engine here can bring about. */
const changed = (address, change) => page.route(address, async (route) => {
  const response = await route.fetch();
  await route.fulfill({ response, json: change(await response.json()) });
});
const answer = (address, reply) => page.route(address, (route) => {
  const { status = 200, json, ...rest } = reply(route.request());
  return route.fulfill(json === undefined ? { status, ...rest } : { status, contentType: "application/json", body: JSON.stringify(json) });
});
const PICTURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
const run = () => page.getByRole("button", { name: "Run", exact: true }).click();
const prompt = (text) => page.getByRole("textbox", { name: /^(prompt|question|message|describe)/i }).first().fill(text);

const walks = {
  /** A new owner: an account, an engine, a chat, and the record of it. */
  async "set-up"() {
    await page.goto("/setup/");
    await page.getByLabel("Email or username").fill("owner@example.test");
    await page.getByLabel("Password", { exact: true }).fill(told.password);
    await page.getByLabel("Confirm password").fill(told.password);
    await page.getByRole("button", { name: "Create owner account" }).click();
    await page.getByRole("link", { name: "Add an engine" }).first().click();
    await page.waitForURL(/\/engines\/?$/).catch(() => {});
    say("owner-account-leads-to-engines", /\/engines\/?$/.test(page.url()), "the page Engines", page.url().replace(told.base, ""));
    await page.getByRole("button", { name: "Add engine", exact: true }).first().click();
    const dialog = page.getByRole("dialog", { name: "Add engine" });
    await dialog.getByRole("button", { name: /Any OpenAI-compatible server/ }).click();
    await dialog.getByLabel(/^Address/).fill(told.engine);
    await dialog.getByRole("button", { name: "Continue" }).click();
    await dialog.getByRole("heading", { name: "What this server can do" }).waitFor({ timeout: 30000 });
    // This engine only says "bad request" to an empty question, so the person asks for a real test.
    await dialog.getByRole("button", { name: "Run a real test" }).first().click();
    const chat = dialog.getByRole("checkbox", { name: "Chat" });
    for (let i = 0; i < 60 && !(await chat.isChecked()); i += 1) await page.waitForTimeout(250);
    say("a-real-test-finds-chat", await chat.isChecked(), "Chat is chosen after the test", (await dialog.innerText()).replace(/\s+/g, " "));
    if (!(await chat.isChecked())) await chat.check();
    await dialog.getByRole("button", { name: "Continue" }).click();
    const listed = await dialog.getByText(told.model, { exact: true }).waitFor().then(() => true, () => false);
    say("the-engine-s-model-is-listed", listed, told.model, listed ? "listed" : await dialog.innerText());
    await dialog.getByRole("button", { name: "Continue" }).click();
    await dialog.getByLabel(/^Name/).fill("My first engine");
    await dialog.getByRole("button", { name: "Add engine", exact: true }).click();
    await page.getByRole("heading", { level: 1, name: "My first engine" }).waitFor();
    await page.goto("/try/");
    await prompt(told.question);
    // The chat sidecar of this run starts when the engine is there; a person would wait and press Run again.
    const reply = page.getByText(told.answer, { exact: true }).first();
    for (let i = 0; i < 20 && !(await reply.isVisible()); i += 1) {
      const button = page.getByRole("button", { name: "Run", exact: true });
      if (await button.isEnabled().catch(() => false)) await button.click();
      await reply.waitFor({ timeout: 4000 }).catch(() => {});
    }
    await says("chat-answer", [told.answer, "Chat result"]);
    await page.getByRole("link", { name: "View receipt" }).click();
    await says("record-of-the-request", ["Request receipt", "owner@example.test", "Fixture Upstream", "Completed"]);
    let record = "";
    for (let i = 0; i < 10 && !record.includes("Local"); i += 1) {
      await page.waitForTimeout(1500);
      await page.reload();
      await page.getByRole("dialog").getByText("Outcome").waitFor().catch(() => {});
      record = (await page.getByRole("dialog").innerText().catch(() => "")).replace(/\s+/g, " ");
    }
    say("record-says-it-cost-nothing", /\bLocal\b/.test(record) && !/Cost not recorded/.test(record), "a request to the person's own engine is local, without a charge", record,
      /Spend Cost not recorded Azizam didn.t record where this request ran, so it can.t say whether it cost money\./.test(record));
  },

  /** An owner's day: finished and failed work, their changes, a pause, a picture and a video. */
  async work() {
    await part("home", async () => {
      await page.goto("/");
      await says("home", ["audio didn’t finish", "Change it and try again", "Edit and run again", "video didn’t finish", "too busy", "Try again later", "Dismiss", "Fixture Public"]);
    });
    await part("library", async () => {
      await page.goto("/library/");
      await says("library", ["Library1", "Your picture", "Your video didn’t finish", "private to you"]);
      await page.getByRole("button", { name: /video.+\d/i }).first().click();
      const viewer = page.getByRole("dialog");
      await viewer.getByText("Details", { exact: true }).click();
      const text = (await viewer.innerText()).replace(/\s+/g, " ");
      const facts = Object.values(told.video), missing = facts.filter((fact) => !text.includes(fact));
      say("library-item-details", !missing.length, facts.join(", "), missing.length ? `no ${missing.join(", ")} in: ${text}` : "all of it");
    });
    await part("activity", async () => {
      await page.goto("/activity/");
      await says("activity-requests", ["Chat", "Fixture Public", "Completed", "Personal access"]);
      await page.getByRole("tab", { name: "Changes" }).click();
      await says("activity-changes", told.changes);
      const text = await words(), vague = text.match(/Recorded a change/g) ?? [];
      say("every-change-is-named", !vague.length, "each change of the owner in words", `${vague.length} times only "Recorded a change": ${text}`);
    });
    await part("everywhere", async () => {
      const bad = [], wide = [];
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        for (const address of ["/", "/status/", "/library/", "/activity/", "/models/", "/apps/", "/engines/", "/usage/", "/people/", "/settings/", "/try/"]) {
          await page.goto(address);
          await page.getByRole("heading", { level: 1 }).first().waitFor();
          await page.waitForFunction(() => !document.querySelector('main [aria-busy="true"]'), null, { timeout: 8000 }).catch(() => {});
          const text = await words();
          for (const word of text.match(/\bundefined\b|\bNaN\b|\[object Object\]|Invalid Date|\bnull\b|(Something went wrong|couldn’t load)/g) ?? []) bad.push(`${address} ${word}`);
          if (await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth) > 0) wide.push(`${address} at ${width}`);
        }
      }
      await page.setViewportSize({ width: 1280, height: 1000 });
      say("whole-words-on-every-page", !bad.length, "no value that went missing and no page that failed", bad.join(", ") || "none");
      say("every-page-fits-a-phone", !wide.length, "no page wider than the screen", wide.join(", ") || "none");
    });
    await part("picture", async () => {
      await changed("**/me/api/models/catalog*", (body) => ({ ...body, models: [...(body.models ?? []), { id: "fixture-picture", name: "Fixture picture", capability: "image", locality: "local", capabilities: [{ intent: "image.generate", input_modalities: ["text"] }] }] }));
      // The picture is accepted, then the gateway is away for a moment, then the picture is ready.
      const asked = [];
      await answer("**/gateway/v1/media/jobs/image-generations", () => ({ status: 202, json: { id: "mj_fixture", job_id: "mj_fixture", status: "queued" } }));
      await answer("**/gateway/v1/media/jobs/mj_fixture", () => {
        asked.push(1);
        if (asked.length === 1) return { json: { object: "media.job", id: "mj_fixture", job_id: "mj_fixture", status: "running" } };
        if (asked.length === 2) return { status: 503, json: { error: { message: "The gateway is starting.", type: "server_error", code: "starting" } } };
        return { json: { object: "media.job", id: "mj_fixture", job_id: "mj_fixture", status: "succeeded" } };
      });
      await answer("**/gateway/v1/media/jobs/mj_fixture/content*", () => ({ json: { created: 1, data: [{ b64_json: PICTURE }] } }));
      await page.goto("/try/?capability=image&model=fixture-picture");
      await prompt("A lighthouse");
      await run();
      const shown = await page.getByRole("link", { name: "Download picture" }).waitFor({ timeout: 25000 }).then(() => true, () => false);
      await says("picture-after-a-short-outage", shown ? ["Download picture"] : ["the finished picture"], { within: 1 });
    });
    for (const [title, job, facts] of told.failures) await part(title, async () => {
      await answer("**/me/api/workflows", () => ({ json: told.workflows }));
      const body = { object: "media.job", id: "mj_" + title.replace(/\W/g, ""), job_id: "mj_" + title.replace(/\W/g, ""), status: "failed", created_at: told.now, updated_at: told.now, ...job };
      await answer("**/v1/videos", () => ({ status: 202, json: body }));
      await page.goto("/try/?capability=video&model=fixture-video");
      await prompt("A paper boat");
      await run();
      await says(title, facts);
    });
  },

  /** While the owner keeps the engine out of use, and after that. */
  async pause() {
    for (const [name, address] of [["home", "/"], ["status", "/status/"], ["models", "/models/"]]) {
      await part(name, async () => { await page.goto(address); await says("paused/" + name, told.facts[name]); });
    }
  },
};

const walk = process.argv[2];
await part(walk, walks[walk]);
say("no-page-broke", !broken.length, "no error inside a page", broken.join(" | ") || "none");
await browser.close();
