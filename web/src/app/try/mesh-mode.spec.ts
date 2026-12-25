import { describe, expect, test } from "vitest";
import {
  meshDownloadName,
  meshFailureMessage,
  meshElapsed,
  meshJobFrom,
  meshPollDelayMs,
  MESH_JOB_STORAGE_KEY,
  MESH_WAIT_MESSAGE,
  readStoredMeshJob,
  writeStoredMeshJob,
} from "./mesh-mode";

describe("meshDownloadName", () => {
  test("names the file with a sortable UTC timestamp and no colons", () => {
    expect(meshDownloadName(new Date("2026-10-30T15:04:05.678Z"))).toBe(
      "azizam-3d-2026-10-30T15-04-05.glb",
    );
  });
});

describe("meshFailureMessage", () => {
  test("shows the server's own message", () => {
    expect(
      meshFailureMessage({
        error: {
          message: "The GPU is busy. Try again shortly.",
          code: "resource_unavailable",
        },
      }),
    ).toBe("The GPU is busy. Try again shortly.");
  });

  test.each([null, "<html>", { error: {} }, { error: { message: "  " } }])(
    "falls back when the reply has no message (%j)",
    (payload) => {
      expect(meshFailureMessage(payload)).toBe(
        "The 3D model could not be made. Try again.",
      );
    },
  );
});

describe("the async job helpers", () => {
  test("the poll delay starts at 2 s and backs off to 5 s", () => {
    expect([0, 1, 2, 5, 6, 50].map(meshPollDelayMs)).toEqual([2000, 2500, 3000, 4500, 5000, 5000]);
    expect(meshPollDelayMs(-3)).toBe(2000);
  });

  test("elapsed time reads as m:ss", () => {
    expect(meshElapsed(0)).toBe("0:00");
    expect(meshElapsed(9_999)).toBe("0:09");
    expect(meshElapsed(125_000)).toBe("2:05");
    expect(meshElapsed(-5)).toBe("0:00");
  });

  test("the wait copy is honest: several minutes, and the Library", () => {
    expect(MESH_WAIT_MESSAGE).toMatch(/several minutes/);
    expect(MESH_WAIT_MESSAGE).toMatch(/Library/);
    expect(MESH_WAIT_MESSAGE).not.toMatch(/about a minute/);
  });

  test("a job is read from the submit answer, or is null", () => {
    expect(meshJobFrom({ id: "mj_1", status: "running" })).toEqual({ id: "mj_1", status: "running" });
    expect(meshJobFrom({ job_id: "mj_2" })).toEqual({ id: "mj_2", status: "queued" });
    expect(meshJobFrom({ id: "" })).toBeNull();
    expect(meshJobFrom({ error: "x" })).toBeNull();
    expect(meshJobFrom(null)).toBeNull();
    expect(meshJobFrom("mj_1")).toBeNull();
  });

  test("a stored job round-trips, and a bad record reads as none", () => {
    window.sessionStorage.clear();
    expect(readStoredMeshJob(window.sessionStorage)).toBeNull();
    writeStoredMeshJob(window.sessionStorage, { id: "mj_1", startedAt: 5, picture: "a.png" });
    expect(readStoredMeshJob(window.sessionStorage)).toEqual({ id: "mj_1", startedAt: 5, picture: "a.png" });
    writeStoredMeshJob(window.sessionStorage, null);
    expect(window.sessionStorage.getItem(MESH_JOB_STORAGE_KEY)).toBeNull();
    window.sessionStorage.setItem(MESH_JOB_STORAGE_KEY, "{not json");
    expect(readStoredMeshJob(window.sessionStorage)).toBeNull();
    window.sessionStorage.setItem(MESH_JOB_STORAGE_KEY, JSON.stringify({ id: "mj_1" }));
    expect(readStoredMeshJob(window.sessionStorage)).toBeNull();
    window.sessionStorage.clear();
  });
});
