import assert from "node:assert/strict";
import { test } from "vitest";
import { acceptedJobAnswer } from "./accepted-job-answer";

test("an accepted job's 503 answer offers the human pause sentence", () => {
  const message = "Videos are paused until about 9:00 PM.";
  assert.equal(
    acceptedJobAnswer({ status: 503, payload: { error: { message, details: { layer: "gateway" } } } }),
    message,
  );
});

test("an accepted job's 429 answer offers the human busy sentence", () => {
  const message = "The computer is busy. Try again soon.";
  assert.equal(
    acceptedJobAnswer({ status: 429, payload: { error: { message, details: { layer: "gateway" } } } }),
    message,
  );
});

test("a 502 without a sentence does not supply a temporary reason", () => {
  assert.equal(acceptedJobAnswer({ status: 502, payload: {} }), null);
});

test("a disconnected request does not supply a temporary reason", () => {
  assert.equal(acceptedJobAnswer(new Error("fixture connection failed")), undefined);
});
