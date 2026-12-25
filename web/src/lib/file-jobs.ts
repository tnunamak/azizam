/**
 * Jobs an engine declares: files in, a choice of model, named files out. The gateway lists the ones this person may
 * run, with their words, in Try's catalog; this file sends one and reads it. Nothing here knows what a job does.
 */
import { accountApi } from "@/lib/account-api";
import { fileFitsTypes } from "@/lib/media-pick";
import { prettifyModelId } from "@/lib/model-name";
import { networkFetch } from "@/lib/network-error";
import type { CatalogJob } from "@/lib/product-api-types";

export type JobOffer = CatalogJob;

const JOBS_PATH = "/gateway/v1/media/jobs";
/** What the gateway sends to an engine for one job (max_upload_bytes in gateway/engine_protocol/budgets.py). */
export const MAX_JOB_FILE_BYTES = 64 * 1024 * 1024;

/** A refusal in the gateway's own words. */
export class JobRefusal extends Error {
  constructor(
    message: string,
    readonly code: string,
  ) {
    super(message);
  }
}

export const jobAction = (offer: JobOffer) => offer.words.action ?? "Run";
export const jobRunning = (offer: JobOffer) => `${offer.words.running ?? "Working on it"}…`;
export const jobChoice = (offer: JobOffer) => offer.words.choice ?? "Model name";
export const jobModelName = (model: JobOffer["models"][number]) => model.name ?? prettifyModelId(model.id);
/** "style_guide" -> "Style guide": a name an engine gave a file, as words. */
export function fileWords(name: string): string {
  const words = name.split(/[-_\s]+/).filter(Boolean).join(" ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The jobs one existing file is enough for: a single required input that takes the file's type. */
export function offersForFile(offers: readonly JobOffer[] | undefined, mediaType: string): JobOffer[] {
  return (offers ?? []).filter((offer) => {
    const required = offer.files.filter((file) => file.required);
    return required.length === 1 && offer.models.length > 0 && fileFitsTypes({ type: mediaType }, required[0].accepts);
  });
}

async function answerOf(response: Response): Promise<Record<string, unknown>> {
  const payload = (await response.json().catch(() => null)) as Record<string, unknown> | null;
  if (response.ok && payload) return payload;
  const error = payload?.error as { message?: unknown; code?: unknown } | undefined;
  throw new JobRefusal(
    typeof error?.message === "string" && error.message ? error.message : "Couldn’t start this. Try again.",
    typeof error?.code === "string" ? error.code : "",
  );
}

const bearer = (secret: string) => ({ authorization: `Bearer ${secret}` });

async function upload(secret: string, file: File, signal?: AbortSignal): Promise<string> {
  const body = new FormData();
  body.set("file", file);
  const answer = await answerOf(await networkFetch("/v1/assets", { method: "POST", headers: bearer(secret), body, signal }));
  return String(answer.id);
}

async function submit(
  secret: string,
  offer: JobOffer,
  model: string,
  assets: Record<string, string>,
  signal?: AbortSignal,
): Promise<string> {
  const files = Object.fromEntries(Object.entries(assets).map(([name, id]) => [name, { asset_id: id }]));
  const response = await networkFetch(JOBS_PATH, {
    method: "POST",
    headers: { ...bearer(secret), "content-type": "application/json" },
    body: JSON.stringify({ intent: offer.id, model, input: {}, files }),
    signal,
  });
  const answer = await answerOf(response);
  if (typeof answer.id !== "string" || !answer.id) throw new JobRefusal("Couldn’t start this. Try again.", "");
  return answer.id;
}

/** A chosen file, and the Library item it is when it came from there. */
export type JobFile = { file: File; assetId?: string };

/** Run a job on chosen files: each is uploaded, except a Library item, which is used as it is. Returns the job's id. */
export async function runOnFiles(
  secret: string,
  offer: JobOffer,
  model: string,
  files: Record<string, JobFile>,
  signal?: AbortSignal,
): Promise<string> {
  const assets: Record<string, string> = {};
  for (const [name, { file, assetId }] of Object.entries(files)) {
    if (assetId) await accountApi.useInTry(assetId);
    assets[name] = assetId ?? (await upload(secret, file, signal));
  }
  return submit(secret, offer, model, assets, signal);
}

/**
 * Run a job on one Library item. The key belongs to Try and reads only what Try made, so the person gives Try this
 * item first; the item itself is used, not a copy of it.
 */
export async function runOnLibraryItem(secret: string, offer: JobOffer, model: string, assetId: string): Promise<string> {
  await accountApi.useInTry(assetId);
  return submit(secret, offer, model, { [offer.files.find((file) => file.required)!.name]: assetId });
}

export async function cancelJob(secret: string, jobId: string): Promise<void> {
  const response = await networkFetch(`${JOBS_PATH}/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
    headers: bearer(secret),
  });
  if (response.status === 404)
    throw new JobRefusal("This was started in another app, so you can only cancel it there.", "not_found");
  // 409: it has already ended, and the next read says how.
  if (!response.ok && response.status !== 409) throw new JobRefusal("Couldn’t cancel this. Try again.", "");
}

// The Library's Try key, in this page's memory only: the gateway ends it with the sign-in.
let held: { personId: string; id: string; secret: string } | null = null;

/** A key to run with outside the Try page, reused while this page lives. */
export async function runKey(personId: string): Promise<string> {
  const mine = held?.personId === personId ? held : null;
  const credential = await accountApi.tryKey(mine?.id ?? null);
  if (credential.reused && mine?.id === credential.id) return mine.secret;
  if (credential.reused || !credential.api_key) throw new JobRefusal("Couldn’t start this. Try again.", "");
  held = { personId, id: credential.id, secret: credential.api_key };
  return held.secret;
}

/** Which job a screen last started, so leaving the page and coming back finds it. Ids only, for this browser tab. */
export type StartedJob = { jobId: string; offerId: string; startedAt: number };
const storageKey = (personId: string, slot: string) => `azizam:file-job:v1:${personId}:${slot}`;

export function readStartedJob(personId: string, slot: string): StartedJob | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(storageKey(personId, slot)) ?? "null") as StartedJob | null;
    return value && typeof value.jobId === "string" && typeof value.startedAt === "number" ? value : null;
  } catch {
    return null;
  }
}

export function writeStartedJob(personId: string, slot: string, job: StartedJob | null): void {
  try {
    if (job) sessionStorage.setItem(storageKey(personId, slot), JSON.stringify(job));
    else sessionStorage.removeItem(storageKey(personId, slot));
  } catch {
    // Without storage the job still runs and its results still reach the Library.
  }
}
