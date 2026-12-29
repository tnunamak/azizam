import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const composer = readFileSync(new URL("../../src/app/_home/home-composer.tsx", import.meta.url), "utf8");
const models = readFileSync(new URL("../../src/app/models/models-client.tsx", import.meta.url), "utf8");

test("the phone composer shows the full reason a request is waiting", () => {
  const line = composer.split("\n").find((line) => line.includes(">{waitingFor}</p>"));
  assert.ok(line);
  assert.match(line, /break-words/);
  assert.doesNotMatch(line, /\btruncate\b/);
});
test("the existing reason is associated with the submit button", () => {
  assert.match(composer, /const waitingForId = useId\(\)/);
  assert.match(composer, /<p id=\{waitingForId\}[^\n]+>\{waitingFor\}<\/p>/);
  assert.match(composer, /aria-describedby=\{runnable && waitingFor \? waitingForId : undefined\}/);
});
test("the phone composer facts line can wrap instead of hiding its tail", () => {
  const line = composer.split("\n").find((line) => line.includes(">{factsLine}</p>"));
  assert.ok(line);
  assert.match(line, /break-words/);
  assert.doesNotMatch(line, /\btruncate\b/);
});
test("catalog loading placeholder is constrained to the phone content width", () => {
  const line = models.split("\n").find((line) => line.includes('Skeleton className="h-8 w-80'));
  assert.ok(line);
  assert.match(line, /max-w-full/);
});
