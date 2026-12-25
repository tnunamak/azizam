import { expect, test, vi } from "vitest";
import { keptRequest, sendKept } from "./kept-request";

test("a song or a sound starts a kept job with the same body, and nothing else changes its route", () => {
  const body = { model: "tune", prompt: "Gentle piano", duration: 30, extensions: { a: 1 } };
  for (const path of ["/v1/audio/generate", "/openai/v1/audio/generate"])
    expect(keptRequest(path, body)).toEqual({
      path: "/gateway/v1/media/jobs", body: { intent: "audio.generate", request: body },
    });
  for (const path of ["/v1/videos", "/v1/audio/speech", "/gateway/v1/media/jobs", "constructor"])
    expect(keptRequest(path, body)).toBeNull();
});

test("an answer that never came is asked for once more, and a refusal is not", async () => {
  const dropped = new TypeError("Failed to fetch");
  const isNetworkFailure = (error: unknown) => error === dropped;
  const second = vi.fn().mockRejectedValueOnce(dropped).mockResolvedValueOnce("job");
  await expect(sendKept(second, isNetworkFailure)).resolves.toBe("job");
  const never = vi.fn().mockRejectedValue(dropped);
  await expect(sendKept(never, isNetworkFailure)).rejects.toBe(dropped);
  expect(never).toHaveBeenCalledTimes(2);
  const refused = vi.fn().mockRejectedValue(new Error("no"));
  await expect(sendKept(refused, isNetworkFailure)).rejects.toThrow("no");
  expect(refused).toHaveBeenCalledTimes(1);
});
