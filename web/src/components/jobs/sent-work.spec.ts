import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { takeHomeHandoff } from "@/app/_home/handoff";
import { againLink, filesAreGone, handOver, readSent, rememberSent, type SentWork } from "./sent-work";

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
  expect(handOver(sent, false)).toBe(true);
  const handed = takeHomeHandoff("workflow");
  expect(handed).toMatchObject({ values: video.values, file_inputs: ["image"] });
  expect(handed?.files?.[0]).toBe(photo);
  expect(handed?.hold).toBeUndefined();
});

test("a request that cannot work as it was only fills the form in", () => {
  rememberSent("alice", { jobId: "mj_2", tab: "image", model: "picture-fast", prompt: "a red fox" });
  const sent = readSent("alice", "mj_2");
  expect(againLink(sent, "image.generate")).toBe("/try/?capability=image&model=picture-fast");
  expect(handOver(sent, true)).toBe(false);
  expect(takeHomeHandoff("image")).toMatchObject({ prompt: "a red fox", hold: true });
});

test("after a reload the photo is gone: the words are filled in and nothing is sent", async () => {
  rememberSent("alice", { ...video, jobId: "mj_3" }, { image: photo });
  vi.resetModules();
  const reloaded = await import("./sent-work");
  const { takeHomeHandoff: take } = await import("@/app/_home/handoff");
  const sent = reloaded.readSent("alice", "mj_3");
  expect(reloaded.filesAreGone(sent!)).toBe(true);
  expect(reloaded.handOver(sent, false)).toBe(false);
  expect(take("workflow")).toMatchObject({ values: video.values, hold: true });
});

test("words a person chose not to keep are not stored, and neither is the photo", () => {
  rememberSent("alice", { ...video, jobId: "mj_4", forgotten: true }, { image: photo });
  expect(JSON.stringify({ ...sessionStorage })).not.toContain("fox");
  const sent = readSent("alice", "mj_4");
  expect(sent).toEqual({ jobId: "mj_4", tab: "workflow", model: "wf-video", prompt: "", forgotten: true });
  expect(filesAreGone(sent!)).toBe(false);
  expect(handOver(sent, false)).toBe(false);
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
  expect(handOver(null, false)).toBe(false);
});

test("a browser that refuses storage loses the words and nothing else", () => {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("refused"); });
  expect(() => rememberSent("alice", video)).not.toThrow();
  expect(readSent("alice", "mj_1")).toBeNull();
});
