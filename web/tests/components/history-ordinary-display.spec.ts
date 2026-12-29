import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "vitest";
import { contentOf } from "@/lib/request-content";

const view = readFileSync("src/app/history/history-kinds.tsx", "utf8");

const fixture = (status: number, received?: unknown) => ({
  summary: { route: "/v1/chat/completions", status },
  parts: {
    accepted: { body: { messages: [{ role: "user", content: "Invented question" }] } },
    ...(received === undefined ? {} : { received }),
  },
});

function conversationOf(record: ReturnType<typeof fixture>) {
  const content = contentOf(record as never);
  assert.ok("reply" in content);
  return content;
}

test("failed conversation status is displayed when reply body was not kept", () => {
  const content = conversationOf(fixture(503));
  assert.equal(content.reply.failure, "Failed (503)");
  assert.equal(content.reply.kept, false);
});
test("known failure uses the kept error message when the reply has no own status", () => {
  const content = conversationOf(fixture(400, { body: { error: { message: "Invented context limit." } } }));
  assert.equal(content.reply.failure, "Invented context limit.");
});
test("ordinary success and explicit reply status are unchanged", () => {
  assert.equal(conversationOf(fixture(200)).reply.failure, null);
  assert.equal(conversationOf(fixture(503, { status: 502, body: { omitted: "fixture" } })).reply.failure, "Failed (502)");
});
test("a kept reply with no readable words or tool lines has a neutral display", () => {
  assert.match(view, /reply\.kept && !reply\.failure && !reply\.text && reply\.lines\.length === 0/);
  assert.match(view, /No readable reply text was kept\./);
});
