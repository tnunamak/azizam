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
    say("record-says-it-cost-nothing", /\bLocal\b/.test(record) && !/Cost not recorded/.test(record), "a request to the person's own engine is local, without a charge", record);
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
      await says("planted-reply-" + title, facts);
    });
  },

  /** While the owner keeps the engine out of use, and after that. */
  async pause() {
    for (const [name, address] of [["home", "/"], ["status", "/status/"], ["models", "/models/"]]) {
      await part(name, async () => { await page.goto(address); await says("paused/" + name, told.facts[name]); });
    }
  },
};

/** Every page, tab and details panel, written down as a person sees it: what it says, in which order and state, and
 * what the layout does to it. seen.py compares the lines with those kept in the repository. */
const PAGES = ["/", "/status/", "/library/", "/activity/", "/usage/", "/providers/", "/models/", "/engines/", "/try/",
  "/workflows/", "/categories/", "/apps/", "/people/", "/connect/", "/settings/", "/account/"];
const MOST_OPENED = 20; // different things to open on one page
/** What is never the same twice, by kind: the kind stays, so a value that disappears is still a difference. */
const SAME = [
  [/(Technical fields |code: ")\{ ?\\?".*\}/g, "$1<raw fields>"], // a dump of raw fields: their order is chance, and the page says the same in words
  [/\?expires=\S+/g, "?<signed>"],
  [/\b\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?/g, "<date and time>"],
  [/https?:\/\/(127\.0\.0\.1|localhost):\d+/g, "<address>"], [/\b(127\.0\.0\.1|localhost):\d+/g, "<address>"],
  [/\b(req|mj|app|key|job|img|vid|aud|usr|svc|cred|conn|resp|plan|person|mode)_[0-9a-zA-Z]{6,}/g, "<$1 id>"],
  [/\b[0-9a-f]{8}-[0-9a-f-]{27}\b/g, "<id>"], [/\b[0-9a-f]{12,}\b/g, "<id>"], [/\bopk_\S+/g, "<key>"],
  [/\b(just now|less than a minute ago|(about |over )?(a|an|\d+) ?(s|sec|m|min|h|hr|d|second|minute|hour|day)s?\.? ago)\b/gi, "<ago>"],
  [/\bin (about )?(a|an|\d+) ?(s|m|h|d|min|second|minute|hour|day)s?\b/gi, "<until>"],
  [/Good (morning|afternoon|evening|night)/g, "Good <time of day>"], [/\b(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\b|\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b/g, "<day>"], [/\b(Today|Yesterday|Tomorrow)\b/g, "<day>"],
  [/\b(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.? \d{1,2}(, \d{4})?\b/g, "<date>"],
  [/\b\d{4}-\d\d-\d\d\b/g, "<date>"], [/\b\d{1,2}:\d\d(:\d\d)?( ?[AP]M)?\b/g, "<time>"],
  [/\bResets <day> <time>/g, "Resets <time>"], // the page names the day only when the reset falls after midnight
  [/(?<![\d.])(?!2\.5 s\b)\b\d[\d.,]* ?(ms|s|sec|seconds?|milliseconds?)\b/g, "<duration>"], [/\/\S+\/source\/cache\/images\b/g, "<folder>"], [/\b\d[\d.,]* ?(KB|MB|GB|TB|KiB|MiB|GiB|TiB)\b/g, "<size>"],
];
const same = (line) => SAME.reduce((text, [what, kind]) => text.replace(what, kind), line);

/** What the layout does to the words: run inside the page. */
function layout() {
  const out = new Set(), wide = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > wide + 1) out.add("the page is wider than the screen");
  const top = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].filter((box) => box.getClientRects().length);
  for (const root of top.length ? top : document.querySelectorAll("main")) {
    for (const el of root.querySelectorAll("*")) {
      const box = el.getBoundingClientRect(), style = getComputedStyle(el);
      if (!box.width || !box.height || style.visibility === "hidden") continue;
      if (el.getAttribute("role") === "progressbar" && el.firstElementChild) {
        const part = el.firstElementChild.getBoundingClientRect();
        const filled = Math.max(0, Math.min(part.right, box.right) - Math.max(part.left, box.left)) / box.width;
        out.add(`bar "${el.getAttribute("aria-label") || el.getAttribute("aria-valuetext") || ""}" says ${el.getAttribute("aria-valuenow") ?? "nothing"}, filled ${Math.round(filled * 20) * 5}%`);
      }
      if (el.tagName === "IMG" && el.complete && !el.naturalWidth) out.add(`picture "${el.alt}" is missing`);
      const own = [...el.childNodes].filter((node) => node.nodeType === 3 && node.data.trim());
      if (!own.length || box.width <= 2 || box.height <= 2) continue;
      const text = own.map((node) => node.data).join(" ").replace(/\s+/g, " ").trim().slice(0, 80);
      if (el.scrollWidth > el.clientWidth + 1 && el.clientWidth && style.overflowX !== "visible") out.add(`cut: "${text}"`);
      if (el.scrollHeight > el.clientHeight + 3 && el.clientHeight && style.overflowY === "hidden") out.add(`cut below: "${text}"`);
      if (style.overflowX === "visible") {
        // The words can also be cut by a frame further out.
        const words = document.createRange();
        words.selectNodeContents(el);
        const end = words.getBoundingClientRect().right;
        for (let frame = el.parentElement; frame && frame !== document.body; frame = frame.parentElement) {
          const how = getComputedStyle(frame).overflowX, edge = frame.getBoundingClientRect();
          if (/auto|scroll/.test(how) || edge.width <= 2) break;
          if (/hidden|clip/.test(how) && end > edge.right + 1) { out.add(`cut by its frame: "${text}"`); break; }
        }
      }
      if (box.right > wide + 1 && !el.closest('[class*="overflow-x"], pre')) out.add(`off the screen: "${text}"`);
      for (const node of own) {
        for (const word of node.data.matchAll(/[\p{L}\p{N}]*\p{L}[\p{L}\p{N}]+/gu)) {
          const range = document.createRange();
          range.setStart(node, word.index);
          range.setEnd(node, word.index + word[0].length);
          const lines = new Set([...range.getClientRects()].filter((rect) => rect.width > 0).map((rect) => Math.round(rect.top)));
          if (lines.size > 1) out.add(`broken word: "${word[0]}" in "${text}"`);
        }
      }
    }
  }
  return [...out];
}

walks.seen = async () => {
  const lines = {};
  // Nothing is changed by looking: a button that would change something gets no further than this browser.
  // No engine here works at a set pace: how far the work is, and how long a queue is, are put into the gateway's answers.
  // Whether the first look at LiteLLM fell before or after its start is chance: every look found it working.
  const started = (part, name = "") => {
    if (!part || typeof part !== "object") return;
    if (/litellm/i.test(`${name} ${part.name ?? ""} ${part.id ?? ""}`)) for (const point of part.history?.status_series ?? []) point[1] = 1;
    for (const [key, value] of Object.entries(part)) started(value, key);
  };
  // Every request took 2.5 seconds: that value is compared, all other times are not.
  const every = (part, change) => {
    if (!part || typeof part !== "object") return;
    change(part);
    for (const value of Object.values(part)) every(value, change);
  };
  const took = (body) => every(body, (part) => { for (const key of ["latency_ms", "elapsed_ms"]) if (typeof part[key] === "number") part[key] = 2500; });
  // A month of a busy household, in numbers that are too long for a narrow card.
  const busy = (body) => { took(body); if (typeof body.requests === "number") body.requests = 98765432109876; };
  // A plan that told the reasoning count of last week and not of today.
  const counted = (body) => every(body, (part) => {
    if (part.day?.requests > 0 && part.week?.requests > 0) { part.week.reasoning_tokens = 1200; delete part.day.reasoning_tokens; }
  });
  // An engine that splits songs: its form stays on the page behind the chosen one.
  const splitter = (body) => { body.jobs = [{ id: "audio.separate", label: "Split a song", words: { action: "Split into parts", running: "Splitting the song", choice: "How to split" },
    files: [{ name: "audio", accepts: ["audio/*"], required: true }], models: [{ id: "stems-a" }, { id: "two-parts", name: "Vocals and instruments" }] }]; };
  // Every picture was made from a photo whose name has many words and does not fit in one line of a phone.
  const madeFrom = (body) => every(body, (part) => {
    if (Array.isArray(part.source_assets) && /^image/.test(part.media_type ?? "")) part.source_assets = [{ asset_id: part.asset_id, name: "Holiday photograph from the northern harbour with the lighthouse keeper and fishermen" }];
  });
  const paced = {
    "/me/api/media": madeFrom, "/me/api/usage/summary": busy, "/me/api/models/catalog": splitter, "/admin/api/subscriptions": counted,
    "/me/api/jobs": (body) => { for (const job of body.jobs ?? []) if (job.status === "running") Object.assign(job, { phase: "making", progress: 40, typical_seconds: 300 }); },
    // How warm and how full this computer is, is not what is checked here.
    "/admin/api/status": (body) => { const health = body.status?.current_health; if (health?.signals) health.signals = health.signals.filter((signal) => /provider/i.test(signal.source)); started(body); },
    "/me/api/home": (body) => { for (const row of body.capabilities ?? []) if (row.typical_seconds) row.wait_seconds = 125; },
  };
  await context.route("**/*", async (route) => {
    const asks = new URL(route.request().url()).pathname;
    const put = paced[asks] ?? (/^\/(me|admin)\/api\/(activity|receipts?|requests)\b/.test(asks) ? took : null);
    if (!["GET", "HEAD"].includes(route.request().method())) return route.abort();
    if (!put) return route.fallback();
    try {
      const response = await route.fetch(), body = await response.json();
      put(body);
      await route.fulfill({ response, json: body });
    } catch { await route.abort().catch(() => {}); } // the page was left in the meantime
  });
  // A sound of two seconds may end between two looks: here it plays until the page is left.
  await context.addInitScript(() => {
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () { this.loop = true; return play.call(this); };
  });
  const asked = new Map(); // what each open page still waits for; a live feed never ends and does not count
  async function look(view) {
    const read = async () => {
      // The news change with every release: that they are there is enough.
      await view.evaluate(() => {
        const news = [...document.querySelectorAll("main section")].find((part) => part.querySelector("h2")?.innerText === "What's new");
        for (const part of news?.querySelectorAll("li, button") ?? []) part.style.display = "none";
        // The folded parts of an opened window are read too.
        for (const part of document.querySelectorAll('[role="dialog"] details:not([open])')) part.open = true;
      }).catch(() => {});
      const boxes = view.locator('[role="dialog"]:visible, [role="alertdialog"]:visible, [role="menu"]:visible, [role="listbox"]:visible');
      const roots = (await boxes.count()) ? await boxes.all() : [view.locator("main").first()];
      return (await Promise.all(roots.map((root) => root.ariaSnapshot({ timeout: 4000 }).catch(() => "nothing here")))).join("\n");
    };
    // Settled: nothing asked for is still on its way, no part is loading or says that it is, and the page says the same twice.
    const loading = /\b(Loading|Checking|Opening|Asking|Preparing|Reading|Getting)\b[^"]*…/;
    let before = null, now = "";
    for (let tries = 0; tries < 60 && (now !== before || loading.test(now)); tries += 1) {
      await view.waitForFunction(() => !document.querySelector('[aria-busy="true"]'), null, { timeout: 8000 }).catch(() => {});
      before = now || null;
      await view.waitForTimeout(120);
      for (let wait = 0; wait < 80 && asked.get(view)?.size; wait += 1) await view.waitForTimeout(50);
      // A film is there once its first picture is known, or once the browser gave it up.
      await view.waitForFunction(() => [...document.querySelectorAll("video[src], audio[src]")].every((media) => media.error || media.readyState > 0 || media.networkState !== 2), null, { timeout: 4000 }).catch(() => {});
      now = await read();
    }
    // Only what a person sees counts: words that keep changing or still say that they are loading.
    const restless = now !== before || loading.test(now);
    const over = await view.locator('[role="dialog"]:visible, [role="alertdialog"]:visible, [role="menu"]:visible, [role="listbox"]:visible').count();
    return { over: over > 0, said: now.split("\n").map(same), layout: [...(await view.evaluate(layout)).map(same).sort(), ...(restless ? ["the page never came to rest"] : [])] };
  }
  /** Lines of a that b does not have, each as often as it is missing there. */
  const without = (a, b) => {
    const left = [...b];
    return a.filter((line) => { const at = left.indexOf(line); if (at < 0) return true; left.splice(at, 1); return false; });
  };
  async function describe(view, base) {
    const desktop = await look(view);
    await view.setViewportSize({ width: 390, height: 900 });
    const phone = await look(view);
    await view.setViewportSize({ width: 1280, height: 1000 });
    const trim = (list) => list.map((line) => line.trim());
    // Of an opened part only what it adds to the page or takes away; of a panel over the page the whole panel.
    const inPage = base && !desktop.over;
    const news = (now, was) => (inPage ? without(now, was) : now);
    const own = news(desktop.said, base?.desktop.said), small = news(phone.said, base?.phone.said);
    return { desktop, phone, text: [
      ...own, ...(inPage ? without(base.desktop.said, desktop.said).map((line) => `no longer: ${line.trim()}`) : []),
      ...news(desktop.layout, base?.desktop.layout),
      ...without(trim(own), trim(small)).map((line) => `not on a phone: ${line}`),
      ...without(trim(small), trim(own)).map((line) => `only on a phone: ${line}`),
      ...news(phone.layout, base?.phone.layout).map((line) => `on a phone: ${line}`)] };
  }
  async function visit(address) {
    const view = await context.newPage();
    view.setDefaultTimeout(8000);
    view.on("pageerror", (error) => broken.push(`${address}: ${String(error).slice(0, 200)}`));
    const open = new Set();
    asked.set(view, open);
    view.on("request", (request) => { if (["fetch", "xhr", "script", "image"].includes(request.resourceType()) && !/stream|events/.test(request.url())) open.add(request); });
    for (const end of ["requestfinished", "requestfailed"]) view.on(end, (request) => open.delete(request));
    const found = [];
    try {
      await view.goto(address);
      const base = await describe(view);
      found.push([address, base.text]);
      // Everything on the page that opens something: tabs, buttons, folded parts, links to the same page.
      const openers = await view.evaluate((path) => [...document.querySelectorAll('main [role="tab"], main button, main summary, main a[href]')]
        .map((el, at) => ({ at, el }))
        .filter(({ el }) => el.getClientRects().length && !el.disabled && !el.closest('[aria-hidden="true"]')
          && (el.tagName !== "A" || (new URL(el.href).pathname === path && (new URL(el.href).search || new URL(el.href).hash))))
        .map(({ at, el }) => ({ at, name: (el.getAttribute("aria-label") || el.innerText || el.title || "").replace(/\s+/g, " ").trim().slice(0, 70) })), address);
      const names = new Set();
      for (const { at, name } of openers) {
        const kind = same(name);
        if (!kind || names.has(kind) || names.size >= MOST_OPENED || /sign out|download|copy|refresh/i.test(kind)) continue;
        names.add(kind);
        const thing = view.locator('main [role="tab"], main button, main summary, main a[href]').nth(at);
        if (!(await thing.click({ timeout: 3000 }).then(() => true, () => false))) { found.push([`${address} > ${kind}`, ["cannot be pressed"]]); continue; }
        await look(view);
        const now = new URL(view.url()).pathname;
        if (now !== address) { found.push([`${address} > ${kind}`, [`goes to ${same(now)}`]]); await view.goto(address); await look(view); continue; }
        const state = await describe(view, base);
        if (state.text.length) found.push([`${address} > ${kind}`, state.text]);
        // Back to the page as it was: a panel closes with Escape, anything else by opening the page again.
        if (state.desktop.over) await view.keyboard.press("Escape");
        if (!state.desktop.over || (await look(view)).said.join("\n") !== base.desktop.said.join("\n") || new URL(view.url()).search) {
          await view.goto(address);
          await look(view);
        }
      }
    } catch (error) {
      found.push([address, [`the walk stopped: ${same(String(error.message).split("\n")[0])}`]]);
    }
    await view.close();
    lines[address] = found.flatMap(([name, text]) => [`## ${name}`, ...text.filter((line) => line.trim())]);
  }
  const waiting = [...PAGES];
  await Promise.all([1, 2, 3, 4].map(async () => { while (waiting.length) await visit(waiting.shift()); }));
  console.log(JSON.stringify({ name: "lines", ok: true, lines: PAGES.flatMap((address) => lines[address] ?? []) }));
};

const walk = process.argv[2];
await part(walk, walks[walk]);
say("no-page-broke", !broken.length, "no error inside a page", broken.join(" | ") || "none");
await browser.close();
