import { expect, test } from "vitest";
import type { LongJob } from "./job-notices";
import { jobView, madeNoun, soFarWords, tileWords, usualWords, waitingWords } from "./job-view";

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

test("a bar needs a real reading: not a step the gateway counts, and not while it waits", () => {
  expect(jobView(job({ phase: "making", progress: 40 })).progress).toBe(40);
  expect(jobView(job({ progress: 40 })).progress).toBeNull();
  expect(jobView(job({ phase: "waiting", progress: 5 })).progress).toBeNull();
  expect(jobView(job({ phase: "making", progress: 0 })).progress).toBeNull();
  expect(jobView(job({ phase: "making" })).progress).toBeNull();
});

test("a tile counts down only from the real start", () => {
  const tile = (over: Partial<LongJob>, now: number) => tileWords(jobView(job(over)), "video", now);
  const making = { phase: "making", making_started_at: 100, typical_seconds: 120 };
  expect(tile({ phase: "waiting", queue_position: 2, typical_seconds: 120 }, 900))
    .toEqual({ title: "Your video", line: "Waiting its turn. 2 ahead of you." });
  expect(tile(making, 140)).toEqual({ title: "Making your video", line: "About 1 min left" });
  // A gateway clock ahead of this one never adds time.
  expect(tile(making, 90).line).toBe("About 2 min left");
  expect(tile(making, 230).line).toBe("Taking longer than usual");
  expect(tile({ phase: "making", making_started_at: 100 }, 140).line).toBe("40 s so far");
  expect(tile({ phase: "making", typical_seconds: 120 }, 900).line).toBe("Usually about 2 min");
  expect(tile({ phase: "making", making_started_at: 100, cancel_requested: true }, 140))
    .toEqual({ title: "Your video", line: "Stopping" });
  expect(tileWords(null, "song", 900)).toEqual({ title: "Making your song", line: "Not finished yet" });
});

test("the gateway's own sentence is the reason, and its word that a retry cannot help is believed", () => {
  const failed = { status: "failed", error: "engine_error", error_details: { layer: "gateway", ui_message: "This job cannot be made again." }, error_category: "capacity" };
  expect(jobView(job({ ...failed, retryable: false }))).toMatchObject({ reason: "This job cannot be made again.", sameCanWork: false });
  expect(jobView(job(failed)).sameCanWork).toBe(true); // a failure from before says nothing about it
});
