/**
 * What this browser tab sent to be made, by job: the gateway's job does not hold the words or the photo. It lets a
 * person open work in progress and read what they asked for, and try it again when it did not finish.
 * The words stay in sessionStorage, as Home's do, and leave with the tab. Files are held in memory only.
 */
import { storeHomeHandoff } from "@/app/_home/handoff";
import { intentKind, madeNoun } from "./job-view";

const KEPT = 20;
const storageKey = (personId: string) => `azizam:sent-work:v1:${personId}`;

export interface SentWork {
  jobId: string;
  /** The Try tab that sent it. */
  tab: "image" | "workflow";
  model: string;
  /** What it makes, in the catalog's word ("music"). A job may only say "audio". */
  kind?: string;
  prompt: string;
  /** Every field of a workflow's form, for a request that has more than one box of words. */
  values?: Record<string, unknown>;
  /** The names of the inputs that took a file, and whether every file was a picture. */
  fileInputs?: string[];
  pictures?: boolean;
  /** The person chose not to keep the words, so nothing of them is stored here either. */
  forgotten?: true;
}

const filesOf = new Map<string, File[]>();

export function rememberSent(personId: string, sent: SentWork, files: Record<string, File | null | undefined> = {}): void {
  const { jobId, tab, model, kind } = sent;
  const chosen = sent.forgotten ? [] : Object.entries(files).filter((entry): entry is [string, File] => Boolean(entry[1]));
  const row: SentWork = sent.forgotten
    ? { jobId, tab, model, ...(kind ? { kind } : {}), prompt: "", forgotten: true }
    : {
        ...sent,
        ...(chosen.length
          ? { fileInputs: chosen.map(([name]) => name), pictures: chosen.every(([, file]) => file.type.startsWith("image/")) }
          : {}),
      };
  if (chosen.length) filesOf.set(jobId, chosen.map(([, file]) => file));
  const rows = [row, ...readAll(personId).filter((item) => item.jobId !== jobId)].slice(0, KEPT);
  for (const id of filesOf.keys()) if (!rows.some((item) => item.jobId === id)) filesOf.delete(id);
  try {
    sessionStorage.setItem(storageKey(personId), JSON.stringify(rows));
  } catch {
    // Storage can be refused. The job then opens without its words.
  }
}

function readAll(personId: string): SentWork[] {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(storageKey(personId)) ?? "[]");
    return Array.isArray(value)
      ? value.filter((item): item is SentWork => typeof item?.jobId === "string" && typeof item?.prompt === "string")
      : [];
  } catch {
    return [];
  }
}

export function readSent(personId: string | null | undefined, jobId: string): SentWork | null {
  return personId ? (readAll(personId).find((item) => item.jobId === jobId) ?? null) : null;
}

/** The word for what a job makes. The tab that sent it knows it best, so the card, the notice and the tiles agree. */
export const workNoun = (personId: string | null | undefined, job: { job_id: string; intent: string }) =>
  madeNoun(readSent(personId, job.job_id)?.kind, intentKind(job.intent));

/** Files this request had that are gone, since a reload drops them. */
export const filesAreGone = (sent: SentWork) => Boolean(sent.fileInputs?.length) && !filesOf.has(sent.jobId);

/** The page that makes it again. A job this tab did not send opens the same kind of work, empty. */
export function againLink(sent: SentWork | null, intent: string): string {
  if (!sent) return `/try/?${new URLSearchParams({ capability: intentKind(intent) })}`;
  return `/try/?${new URLSearchParams({ capability: sent.tab, [sent.tab === "workflow" ? "workflow" : "model"]: sent.model })}`;
}

/**
 * Hands the same words and files to Try, which sends them. `edit` only fills the form in, for a request that cannot
 * work as it was. Returns whether Try sends it by itself.
 */
export function handOver(sent: SentWork | null, edit: boolean): boolean {
  if (!sent || sent.forgotten) return false;
  const hold = edit || filesAreGone(sent);
  const files = filesOf.get(sent.jobId);
  storeHomeHandoff({
    capability: sent.tab,
    model: sent.tab === "workflow" ? null : sent.model,
    prompt: sent.prompt,
    ...(sent.values ? { values: sent.values } : {}),
    ...(files ? { files, file_inputs: sent.fileInputs } : {}),
    ...(hold ? { hold: true } : {}),
  });
  return !hold;
}
