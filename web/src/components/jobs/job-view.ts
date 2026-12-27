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
  /** How far the making is, 1 to 100, only from a real reading. */
  progress: number | null;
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
/** Failures of what was asked, or of who asked (`ERROR_CATEGORIES` in gateway/media_jobs.py): the same request fails again. */
const NOT_AS_IT_WAS = ["invalid_input", "authorization", "safety"];

/** A run that was handed over but has reported nothing yet has this progress. The video route calls it queued too. */
const HANDED_OVER_PROGRESS = 5;

export function stateOf(job: LongJob): JobState {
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
  // Without `phase`, the number is a step the gateway counts itself, such as 5 for handed over: no reading.
  const reading = state === "making" && job.phase === "making" ? job.progress : null;
  return {
    state,
    ahead: state === "waiting" && typeof job.queue_position === "number" && job.queue_position >= 0
      ? job.queue_position
      : null,
    makingSince: state === "making" && isPositiveSeconds(job.making_started_at) ? job.making_started_at : null,
    typicalSeconds: isPositiveSeconds(typical) ? typical : null,
    progress: typeof reading === "number" && reading >= 1 && reading <= 100 ? reading : null,
    reason: job.error_details?.layer === "unknown" ? null : sentenceForPeople(job.error_details?.ui_message) ?? sentenceForPeople(job.error),
    sameCanWork: job.retryable !== false && !NOT_AS_IT_WAS.includes(job.error_category ?? ""),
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

/** Its place in the queue: "You are next", "2 ahead of you", or null when it is not known. */
export function placeWords(ahead: number | null): string | null {
  if (ahead === null) return null;
  return ahead === 0 ? "You are next" : `${ahead} ahead of you`;
}

export function waitingWords(ahead: number | null): string {
  const place = placeWords(ahead);
  return place ? `Waiting its turn. ${place}.` : "Waiting its turn.";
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

/**
 * What a small tile says: what it is, and one line on how it is doing. The time left counts from when the making
 * began. When nobody knows that, the line gives the usual time and never a countdown.
 */
export function tileWords(view: JobView | null, noun: string, now: number): { title: string; line: string } {
  if (view?.stopping) return { title: `Your ${noun}`, line: "Stopping" };
  if (view?.state === "waiting") return { title: `Your ${noun}`, line: waitingWords(view.ahead) };
  return { title: `Making your ${noun}`, line: makingLine(view, now) };
}

function makingLine(view: JobView | null, now: number): string {
  if (!view) return "Not finished yet";
  const { makingSince, typicalSeconds } = view;
  if (makingSince === null) return usualWords(typicalSeconds) ?? "Not finished yet";
  if (typicalSeconds === null) return soFarWords(makingSince, now) ?? "Not finished yet";
  const left = formatWait(typicalSeconds - Math.max(0, now - makingSince));
  return left ? `${left.charAt(0).toUpperCase()}${left.slice(1)} left` : "Taking longer than usual";
}
