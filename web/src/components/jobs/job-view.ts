/**
 * What a job answer means to the person who started it. Every place that shows work in progress (the card in Try, the
 * notice, Home, the Library) reads a job through here, so they use the same words and never disagree.
 */
import { formatWait, isPositiveSeconds } from "@/lib/format";
import { sentenceForPeople } from "@/lib/failure-words";
import type { LongJob } from "./job-notices";

export type JobState = "waiting" | "making" | "done" | "failed" | "canceled";

export interface JobView {
  state: JobState;
  /** Jobs ahead of this one; null when it is not known or the job no longer waits. */
  ahead: number | null;
  /** When the making itself began, in epoch seconds; null when no answer says. */
  makingSince: number | null;
  typicalSeconds: number | null;
  /** Why it stopped, as the gateway tells the person; null when it does not say. */
  reason: string | null;
  /** The same request can work the next time. A request refused for what it asks, or for who asks, cannot. */
  sameCanWork: boolean;
  /** Cancel was asked for and it has not ended yet. */
  stopping: boolean;
}

const WAITING = ["queued", "pending", "waiting", "submitted"];
const DONE = ["succeeded", "completed"];
const FAILED = ["failed", "error", "expired"];
const CANCELED = ["canceled", "cancelled"];

/** A run that was handed over but has reported nothing yet has this progress. The video route calls it queued too. */
const HANDED_OVER_PROGRESS = 5;

function stateOf(job: LongJob): JobState {
  const status = job.status.toLowerCase();
  if (DONE.includes(status)) return "done";
  if (FAILED.includes(status)) return "failed";
  if (CANCELED.includes(status)) return "canceled";
  if (job.phase === "waiting" || job.phase === "making") return job.phase;
  if (WAITING.includes(status)) return "waiting";
  const handedOver = typeof job.progress === "number" && job.progress <= HANDED_OVER_PROGRESS;
  return handedOver && job.intent.startsWith("video.") ? "waiting" : "making";
}

export function jobView(job: LongJob, typicalSeconds?: number | null): JobView {
  const state = stateOf(job);
  const typical = job.typical_seconds ?? typicalSeconds;
  return {
    state,
    ahead: state === "waiting" && typeof job.queue_position === "number" && job.queue_position >= 0
      ? job.queue_position
      : null,
    makingSince: state === "making" && isPositiveSeconds(job.making_started_at) ? job.making_started_at : null,
    typicalSeconds: isPositiveSeconds(typical) ? typical : null,
    reason: job.error_details?.layer === "unknown" ? null : sentenceForPeople(job.error),
    sameCanWork: job.error_category !== "client" && job.error_category !== "policy",
    stopping: !hasEnded(state) && (job.cancel_requested === true || job.status === "cancel_requested"),
  };
}

export const hasEnded = (state: JobState) => state === "done" || state === "failed" || state === "canceled";

/** What a kind of work makes, in one word: the catalog's capability, a job's intent, or the kind of its output. */
const NOUNS: Readonly<Record<string, string>> = {
  image: "picture",
  video: "video",
  music: "song",
  sfx: "sound",
  speech: "audio",
  audio: "audio",
  mesh: "3D model",
};

/** The word for the first kind that has one, so a caller passes the most exact kind first. */
export function madeNoun(...kinds: Array<string | null | undefined>): string {
  for (const kind of kinds) {
    if (kind && Object.prototype.hasOwnProperty.call(NOUNS, kind)) return NOUNS[kind];
  }
  return "creation";
}

/** The page that shows one job. */
export const openJobHref = (jobId: string) => `/library/?job=${encodeURIComponent(jobId)}`;

export const intentKind = (intent: string) => intent.split(".")[0];

export const KEEPS_GOING = "You can close this. The result will be in your Library.";

export function waitingWords(ahead: number | null): string {
  if (ahead === null) return "Waiting its turn.";
  return ahead === 0 ? "Waiting its turn. You are next." : `Waiting its turn. ${ahead} ahead of you.`;
}

/** "Usually about 2 min", or null when nobody knows. */
export function usualWords(typicalSeconds: number | null): string | null {
  const wait = formatWait(typicalSeconds);
  return wait && `Usually ${wait}`;
}

/** "40 s so far", "3 min so far". */
export function soFarWords(makingSince: number | null, now: number): string | null {
  if (makingSince === null) return null;
  const seconds = Math.max(0, Math.floor(now - makingSince));
  if (seconds < 60) return `${seconds} s so far`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min so far`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min so far`;
}
