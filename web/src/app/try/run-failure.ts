import { ApiError } from "@/lib/api";
import { NetworkUnavailableError } from "@/lib/network-error";
import {
  COULD_NOT_MAKE,
  refusalSentence,
  sameRequestCanWork,
  sentenceForPeople,
  UNKNOWN_REASON,
} from "@/lib/failure-words";

/** The tabs that make something a person keeps. The other tabs answer. */
const MAKES = new Set(["image", "speech", "workflow"]);

/** A picture's job ended without a picture. `reason` is the gateway's sentence, when it gave one. */
export class JobFailedError extends Error {
  constructor(
    public reason: string | null,
    public sameCanWork: boolean,
    public jobId?: string,
  ) {
    super(reason ?? UNKNOWN_REASON);
  }
}

/** The job runs longer than Try keeps asking. Nothing was lost: it is still being made. */
export class StillMakingError extends Error {}

/**
 * For a question about work that was accepted: a gateway that is away for a moment, such as during a restart, gave no
 * answer. The work is not over, so the caller asks again as after a dropped connection.
 */
export function noAnswerYet(error: unknown): never {
  if (error instanceof ApiError && [502, 503, 504].includes(error.status)) throw new NetworkUnavailableError({ cause: error });
  throw error;
}

export type RunFailure = {
  /** Absent when the tab has its own heading for it. */
  heading?: string;
  message: string;
  /** Sending the same request again can work. */
  again: boolean;
};

/** What a person is told when a run failed: the gateway's own sentence when there is one, else that nobody knows. */
export function runFailure(tab: string, error: unknown): RunFailure {
  const heading = MAKES.has(tab) ? COULD_NOT_MAKE : undefined;
  const told = (reason: string | null, canWork: boolean): RunFailure =>
    reason ? { heading, message: reason, again: canWork } : { heading, message: UNKNOWN_REASON, again: true };
  if (error instanceof JobFailedError) return told(error.reason, error.sameCanWork);
  if (error instanceof ApiError) {
    if (tab === "decide" && error.status === 404) return { message: "This isn’t set up here.", again: false };
    return told(
      refusalSentence(error.status, (error as { payload?: unknown }).payload),
      sameRequestCanWork(error.status),
    );
  }
  // Thrown by this page: its sentence says itself whether to try again.
  const reason = error instanceof Error ? sentenceForPeople(error.message) : null;
  return told(reason, /\btry again\b/i.test(reason ?? ""));
}
