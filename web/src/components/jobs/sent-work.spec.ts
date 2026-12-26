import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { takeHomeHandoff } from "@/app/_home/handoff";
import type { RequestHistoryRecord } from "@/lib/request-history";
import { againLink, filesAreGone, handOver, readSent, rememberSent, sentFromHistory, workNoun, type SentWork } from "./sent-work";

const photo = new File(["p"], "fox.png", { type: "image/png" });
const video: SentWork = {
  jobId: "mj_1", tab: "workflow", model: "wf-video", prompt: "a red fox",
  values: { prompt: "a red fox", negative: "rain", seconds: 5 },
};

beforeEach(() => sessionStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  takeHomeHandoff(null);
});

test("the same words, settings and photo go back to Try, which sends them", () => {
  rememberSent("alice", video, { image: photo, last_frame: null });
  const sent = readSent("alice", "mj_1");
  expect(sent).toMatchObject({ prompt: "a red fox", fileInputs: ["image"], pictures: true });
  expect(againLink(sent, "video.generate")).toBe("/try/?capability=workflow&workflow=wf-video");
  handOver(sent, "video.generate", false);
  const handed = takeHomeHandoff("workflow");
  expect(handed).toMatchObject({ values: video.values, file_inputs: ["image"] });
  expect(handed?.files?.[0]).toBe(photo);
  expect(handed?.hold).toBeUndefined();
  expect(handed?.failedJob).toBe("mj_1");
});

test("a request that cannot work as it was only fills the form in", () => {
  rememberSent("alice", { jobId: "mj_2", tab: "image", model: "picture-fast", prompt: "a red fox" });
  const sent = readSent("alice", "mj_2");
  expect(againLink(sent, "image.generate")).toBe("/try/?capability=image&model=picture-fast");
  handOver(sent, "image.generate", true);
  expect(takeHomeHandoff("image")).toMatchObject({ prompt: "a red fox", hold: true });
});

test("after a reload the photo is gone: the words are filled in and nothing is sent", async () => {
  rememberSent("alice", { ...video, jobId: "mj_3" }, { image: photo });
  vi.resetModules();
  const reloaded = await import("./sent-work");
  const { takeHomeHandoff: take } = await import("@/app/_home/handoff");
  const sent = reloaded.readSent("alice", "mj_3");
  expect(reloaded.filesAreGone(sent!)).toBe(true);
  reloaded.handOver(sent, "video.generate", false);
  expect(take("workflow")).toMatchObject({ values: video.values, hold: true });
});

test("words a person chose not to keep are not stored, and neither is the photo", () => {
  rememberSent("alice", { ...video, jobId: "mj_4", forgotten: true }, { image: photo });
  expect(JSON.stringify({ ...sessionStorage })).not.toContain("fox");
  const sent = readSent("alice", "mj_4");
  expect(sent).toEqual({ jobId: "mj_4", tab: "workflow", model: "wf-video", prompt: "", forgotten: true });
  expect(filesAreGone(sent!)).toBe(false);
  handOver(sent, "video.generate", false);
  expect(takeHomeHandoff("workflow")).toBeNull();
});

test("one person's work is not another's, and only the newest is kept", () => {
  for (let index = 0; index < 25; index += 1) rememberSent("alice", { ...video, jobId: `mj_${index}` });
  expect(readSent("bob", "mj_24")).toBeNull();
  expect(readSent(null, "mj_24")).toBeNull();
  expect(readSent("alice", "mj_24")).not.toBeNull();
  expect(readSent("alice", "mj_4")).toBeNull();
});

test("work this tab did not send opens the same kind of work, empty", () => {
  expect(againLink(null, "video.generate")).toBe("/try/?capability=video");
  handOver(null, "video.generate", false);
  expect(takeHomeHandoff("video")).toBeNull();
});

test("a browser that refuses storage loses the words and nothing else", () => {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("refused"); });
  expect(() => rememberSent("alice", video)).not.toThrow();
  expect(readSent("alice", "mj_1")).toBeNull();
});

const kept = (body: unknown, summary: Partial<RequestHistoryRecord["summary"]> = {}): RequestHistoryRecord => ({
  record_id: "kr_1", kind: "request_history", created_at: 1, kept_until: null, origin_kind: null, request_id: null,
  parts: { accepted: { headers: {}, body } }, omissions: [], summary: { route: "/gateway/v1/media/jobs", ...summary },
});

test("on another device the words come from the history, fill the form in and are not sent by themselves", () => {
  const request = { model: "a-song", prompt: "about the sea", lyrics: "waves" };
  const sent = sentFromHistory("mj_1", kept({ intent: "audio.generate", request }));
  expect(sent).toEqual({ jobId: "mj_1", tab: "workflow", model: "a-song", prompt: "about the sea", request });
  expect(againLink(sent, "audio.generate")).toBe("/try/?capability=workflow&workflow=a-song");
  handOver(sent, "audio.generate", false);
  expect(takeHomeHandoff("workflow")).toMatchObject({ request, hold: true });
});

test("a kept picture request opens the picture form, and a form's photo is said to be missing", () => {
  const picture = sentFromHistory("mj_1", kept({ model: "p", prompt: "a fox" }, { route: "/gateway/v1/media/jobs/image-generations" }));
  expect(picture).toMatchObject({ tab: "image", model: "p", prompt: "a fox" });
  const video = sentFromHistory("mj_2", kept({
    fields: { model: "v", prompt: "it runs" }, files: [{ field: "input_reference", media_type: "image/png", bytes: 9 }],
  }, { route: "/v1/videos" }));
  expect(video).toMatchObject({ tab: "workflow", model: "v", prompt: "it runs", fileInputs: ["input_reference"], pictures: true });
  expect(filesAreGone(video!)).toBe(true);
});

test("a workflow with a route of its own is named by the record; a body that was not kept gives nothing", () => {
  expect(sentFromHistory("mj_1", kept({ prompt: "x" }, { run: { workflow: "wf-own" } }))?.model).toBe("wf-own");
  expect(sentFromHistory("mj_1", kept({ omitted: "record_size", bytes: 9 }))).toBeNull();
  const nameless = sentFromHistory("mj_1", kept({ prompt: "keep [removed] me" }));
  expect(nameless?.prompt).toBe("keep me");
  expect(againLink(nameless, "video.generate")).toBe("/try/?capability=video");
  handOver(nameless, "video.generate", false);
  expect(takeHomeHandoff("video")).toMatchObject({ model: null, prompt: "keep me", request: { prompt: "keep [removed] me" }, hold: true });
});

test("a kept picture request without a model fills the picture form in", () => {
  const picture = sentFromHistory("mj_1", kept({ prompt: "a fox" }, { route: "/v1/images/generations" }));
  expect(againLink(picture, "image.generate")).toBe("/try/?capability=image");
  handOver(picture, "image.generate", false);
  expect(takeHomeHandoff("image")).toMatchObject({ model: null, prompt: "a fox", hold: true });
});

test("a song that another device or app asked for is called a song", () => {
  const job = { job_id: "mj_far", intent: "audio.generate" };
  expect(workNoun("alice", { ...job, capability: "music" })).toBe("song");
  expect(workNoun("alice", job)).toBe("audio");
});
