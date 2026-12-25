import { expect, test } from "vitest";
import { capabilityTryHelp } from "@/lib/capability-words";
import { isKnownWord, requestedKind, wordTab } from "./requested-kind";

const NONE: ReadonlySet<string> = new Set();

// What Try's own table said before the words moved to the gateway's data (main cc607f3d5).
test.each([
  ["video", "video", ["video"], "Showing video workflows.", false],
  ["music", "music", ["music"], "Showing music workflows.", false],
  ["sfx", "sound effects", ["sfx"], "Showing sound effects workflows.", false],
  ["sound_effects", "sound effects", ["sfx"], "Showing sound effects workflows.", false],
  ["audio", "audio", ["music", "sfx", "audio"], "Choose an audio workflow to make music or sound effects.", false],
  ["rerank", "reranking", ["rerank"], "Showing reranking workflows.", true],
])("a link for %s asks for the same work as before", (word, noun, capabilities, showing, untryable) => {
  expect(requestedKind(word, NONE)).toEqual({ noun, capabilities, showing, untryable });
});

test.each([...Object.keys(capabilityTryHelp), "images", "voice", "tts", "stt", "embeddings", "workflow"])(
  "%s opens a tab of its own, not a kind of workflow",
  (word) => {
    expect(wordTab(word)).toBeDefined();
    expect(requestedKind(word, new Set(["image", "mesh"]))).toBeNull();
  },
);

test("a word nobody ships is a kind once a listed workflow makes it, and nothing before that", () => {
  expect(isKnownWord("scent_blend")).toBe(false);
  expect(requestedKind("scent_blend", NONE)).toBeNull();
  expect(requestedKind("scent_blend", new Set(["scent_blend"]))).toEqual({
    noun: "scent blend",
    capabilities: ["scent_blend"],
    showing: "Showing scent blend workflows.",
    untryable: false,
  });
});

test("work Try could not run becomes runnable with a workflow that does it", () => {
  expect(requestedKind("rerank", new Set(["rerank"]))?.untryable).toBe(false);
});

test("a built-in object name in a link is no word", () => {
  expect(wordTab("constructor")).toBeUndefined();
  expect(isKnownWord("constructor")).toBe(false);
});
