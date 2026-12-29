import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";

// Load the two pure presentation modules in memory. No gateway, browser or account is involved.
const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const jsUrl = (source) => `data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(source)).toString("base64")}`;
const history = jsUrl(read("../../src/lib/request-history.ts"));
const source = read("../../src/lib/request-content.ts").replace('from "./request-history"', `from "${history}"`);
const { contentOf } = await import(jsUrl(source));
const view = read("../../src/app/history/history-kinds.tsx");

const fixture = (status, received) => ({
  summary: { route: "/v1/chat/completions", status },
  parts: {
    accepted: { body: { messages: [{ role: "user", content: "Invented question" }] } },
    ...(received === undefined ? {} : { received }),
  },
});

test("failed conversation status is displayed when reply body was not kept", () => {
  const content = contentOf(fixture(503));
  assert.equal(content.reply.failure, "Failed (503)");
  assert.equal(content.reply.kept, false);
});
test("known failure uses the kept error message when the reply has no own status", () => {
  const content = contentOf(fixture(400, { body: { error: { message: "Invented context limit." } } }));
  assert.equal(content.reply.failure, "Invented context limit.");
});
test("ordinary success and explicit reply status are unchanged", () => {
  assert.equal(contentOf(fixture(200)).reply.failure, null);
  assert.equal(contentOf(fixture(503, { status: 502, body: { omitted: "fixture" } })).reply.failure, "Failed (502)");
});
test("a kept reply with no readable words or tool lines has a neutral display", () => {
  assert.match(view, /reply\.kept && !reply\.failure && !reply\.text && reply\.lines\.length === 0/);
  assert.match(view, /No readable reply text was kept\./);
});
