import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import * as presentation from "../src/app/_home/presentation.ts";

test("Home truthfully explains required files beyond its shown slots", () => {
  assert.equal(typeof presentation.homeMediaLimitNotice, "function");
  for (const shown of [0, 1, 2, 3]) {
    assert.equal(presentation.homeMediaLimitNotice(shown, shown), null);
  }
  assert.equal(presentation.homeMediaLimitNotice(undefined, 3), null);
  assert.equal(presentation.homeMediaLimitNotice(4, 3),
    "This needs 4 files. Home supports 3. Finish in Try.");
  assert.equal(presentation.homeMediaLimitNotice(6, 3),
    "This needs 6 files. Home supports 3. Finish in Try.");
});

test("composer uses the limit notice for the same existing Make affordance", () => {
  const source = readFileSync(new URL("../src/app/_home/home-composer.tsx", import.meta.url), "utf8");
  assert.match(source, /homeMediaLimitNotice\(selected\?\.required_media_inputs\?\.length, inputs\.media\.length\)/);
  assert.match(source, /const canMake = runnable && !mediaLimitNotice &&/);
  assert.match(source, /const waitingFor = mediaLimitNotice \?\? /);
  assert.match(source, /factsLine && !mediaLimitNotice &&/);
});

test("README makes overlap settings persistent like the first-run guide", () => {
  const root = new URL("../../", import.meta.url);
  const readme = readFileSync(new URL("README.md", root), "utf8");
  const guide = readFileSync(new URL("docs/FIRST_RUN_SETUP.md", root), "utf8");
  assert.match(guide, /Write them in `\.env`/);
  const note = readme.split("\n").find(line => line.includes("Pool overlaps"));
  assert.match(note, /Write them in `\.env`.*next start uses the old ones/);
});
