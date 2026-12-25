import { expect, test } from "vitest";
import type { LongJob } from "./job-notices";
import { jobView, madeNoun, soFarWords, usualWords, waitingWords } from "./job-view";

const job = (patch: Partial<LongJob>): LongJob => ({
  job_id: "mj_1", intent: "video.generate", status: "running", created_at: 1, updated_at: 1, assets: [], ...patch,
});

test.each([
  ["queued", "waiting"], ["running", "making"], ["in_progress", "making"], ["cancel_requested", "making"],
  ["succeeded", "done"], ["completed", "done"], ["failed", "failed"], ["canceled", "canceled"], ["cancelled", "canceled"],
])("the status %s means %s", (status, state) => {
  expect(jobView(job({ status })).state).toBe(state);
});

test("the gateway's own phase decides whether the turn has come, until the job has ended", () => {
  expect(jobView(job({ phase: "waiting", progress: 40 })).state).toBe("waiting");
  expect(jobView(job({ status: "queued", phase: "making" })).state).toBe("making");
  expect(jobView(job({ status: "succeeded", phase: "making" })).state).toBe("done");
});

test("without a phase, a video that was handed over and reported nothing still waits", () => {
  expect(jobView(job({ progress: 5 })).state).toBe("waiting");
  expect(jobView(job({ progress: 6 })).state).toBe("making");
  expect(jobView(job({ intent: "image.generate", progress: 5 })).state).toBe("making");
});

test("the place is told only while it waits, and the time only from the real start", () => {
  expect(jobView(job({ status: "queued", queue_position: 2, making_started_at: 100 }))).toMatchObject({ ahead: 2, makingSince: null });
  expect(jobView(job({ queue_position: 2, making_started_at: 100 }))).toMatchObject({ ahead: null, makingSince: 100 });
  expect(jobView(job({}))).toMatchObject({ makingSince: null, typicalSeconds: null });
});

test("the job's own usual time wins over the workflow's", () => {
  expect(jobView(job({ typical_seconds: 90 }), 30).typicalSeconds).toBe(90);
  expect(jobView(job({}), 30).typicalSeconds).toBe(30);
});

test("the words leave out what is not known", () => {
  expect(waitingWords(null)).toBe("Waiting its turn.");
  expect(waitingWords(0)).toBe("Waiting its turn. You are next.");
  expect(waitingWords(2)).toBe("Waiting its turn. 2 ahead of you.");
  expect(usualWords(120)).toBe("Usually about 2 min");
  expect(usualWords(null)).toBeNull();
  expect(soFarWords(null, 100)).toBeNull();
  expect(soFarWords(60, 100)).toBe("40 s so far");
  expect(soFarWords(100, 90)).toBe("0 s so far");
  expect(soFarWords(0.5, 200)).toBe("3 min so far");
  expect(soFarWords(1, 3_800)).toBe("1 h 3 min so far");
});

test("what is made is named by the most exact kind that has a word", () => {
  expect(madeNoun("music", "audio")).toBe("song");
  expect(madeNoun("video")).toBe("video");
  expect(madeNoun("upscale", "image")).toBe("picture");
  expect(madeNoun("constructor", undefined, "other")).toBe("creation");
});
