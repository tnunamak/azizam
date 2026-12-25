import { expect, test } from "vitest";
import { refusalSentence, sameRequestCanWork, sentenceForPeople } from "./failure-words";

test.each([
  "This photo is too small. Choose a larger one.",
  "Video is paused until 6:30. Try again then.",
  "Your Starter plan does not include this model. Choose a model on your plan.",
])("a sentence for people is shown: %s", (text) => {
  expect(sentenceForPeople(` ${text} `)).toBe(text);
});

test.each([
  "upstream_trace_internal_failure",
  "media job executor error: The run stopped.",
  "RuntimeError: Expected all tensors to be on the same device.",
  "Out of memory. Tried to allocate 2 GiB.",
  "The node at http://engine.example:9 did not answer.",
  "The value input_reference is missing.",
  "Prompt failed validation",
  "Failed.",
  '{"error": "The run stopped."}',
  "", null, 4,
])("text for a program is not: %s", (text) => {
  expect(sentenceForPeople(text)).toBeNull();
});

test("a refusal gives the gateway's sentence, and nothing when it has none", () => {
  const body = (message: string, details?: object) => ({ error: { message, details } });
  expect(refusalSentence(400, body("Choose a larger photo."))).toBe("Choose a larger photo.");
  expect(refusalSentence(503, body("Video is off right now."))).toBe("Video is off right now.");
  expect(refusalSentence(502, body("The sampler stopped at step 4."))).toBeNull();
  expect(refusalSentence(502, body("The engine is not running.", { layer: "engine" }))).toBe("The engine is not running.");
  expect(refusalSentence(400, body("sampler: bad size", { layer: "request", ui_message: "The size is not right. Choose another." })))
    .toBe("The size is not right. Choose another.");
  expect(refusalSentence(400, body("We couldn’t tell where this stopped.", { layer: "unknown" }))).toBeNull();
  expect(refusalSentence(400, null)).toBeNull();
  expect(refusalSentence(400, { error: "text" })).toBeNull();
});

test("the same request is offered again only when it can work", () => {
  expect([400, 401, 403, 404, 413, 422].filter(sameRequestCanWork)).toEqual([]);
  expect([408, 409, 429, 500, 502, 503].filter(sameRequestCanWork)).toHaveLength(6);
});
