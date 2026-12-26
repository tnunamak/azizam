import { expect, test } from "vitest";
import { ApiError } from "@/lib/api";
import { UNKNOWN_REASON } from "@/lib/failure-words";
import { isNetworkFailure } from "@/lib/network-error";
import { JobFailedError, noAnswerYet, runFailure } from "./run-failure";

const refused = (status: number, message: string, layer?: string) =>
  Object.assign(new ApiError("public_request_failed", message, status), {
    payload: { error: { message, details: layer ? { layer } : undefined } },
  });

test("the gateway's sentence is shown, and the same request is offered again only when it can work", () => {
  expect(runFailure("workflow", refused(400, "The photo is too small."))).toEqual({
    heading: "We couldn’t make this", message: "The photo is too small.", again: false,
  });
  expect(runFailure("image", refused(503, "Pictures are off right now."))).toEqual({
    heading: "We couldn’t make this", message: "Pictures are off right now.", again: true,
  });
  expect(runFailure("chat", refused(503, "Chat is off right now."))).toMatchObject({ heading: undefined, again: true });
});

test("without a sentence for people it says that nobody knows, and offers the same request", () => {
  for (const error of [refused(500, "sampler_node failed"), refused(400, "bad input_reference"), new JobFailedError(null, false), "text"])
    expect(runFailure("image", error)).toMatchObject({ message: UNKNOWN_REASON, again: true });
});

test("a job's own reason is shown", () => {
  expect(runFailure("image", new JobFailedError("The picture is not allowed here.", false)))
    .toMatchObject({ message: "The picture is not allowed here.", again: false });
});

test("a sentence of this page is shown as it is", () => {
  expect(runFailure("workflow", new Error("Add the missing picture first.")))
    .toMatchObject({ message: "Add the missing picture first.", again: false });
  expect(runFailure("chat", new Error("The gateway sent a reply we could not read. Try again."))).toMatchObject({ again: true });
});

test("a gateway that is away for a moment gave no answer; a refusal is one", () => {
  const passed = (error: unknown) => {
    try { return noAnswerYet(error); } catch (thrown) { return thrown; }
  };
  for (const status of [502, 503, 504]) expect(isNetworkFailure(passed(refused(status, "Away.")))).toBe(true);
  const gone = refused(404, "Gone.");
  expect(passed(gone)).toBe(gone);
});

test("an oversized picture is a parameter refusal, not a retryable engine failure", () => {
  const message = "This model makes pictures up to 2048 x 2048. Ask for a smaller size.";
  expect(runFailure("image", refused(400, message))).toMatchObject({ message, again: false });
});
