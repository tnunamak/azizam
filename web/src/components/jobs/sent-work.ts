/**
 * What a person sent to be made, by job: the gateway's job does not hold the words or the photo. It lets a person open
 * work in progress and read what they asked for, and try it again when it did not finish.
 * The tab that sent it knows the words and the photo: the words stay in sessionStorage, as Home's do, and leave with the
 * tab; files are held in memory only. Everywhere else the words come from the person's request history, while it is
 * kept (`sentFromHistory`). See docs/design/JOB_TRUTH.md.
 */
import { storeHomeHandoff } from "@/app/_home/handoff";
import { sentFields } from "@/lib/request-content";
import { routeWords, withoutRemovedParts, type RequestHistoryRecord } from "@/lib/request-history";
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
  /** From the request history: the request as it was sent, instead of a form's fields. */
  request?: Record<string, unknown>;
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

const PICTURE_ROUTE = /\/(image-generations|images\/generations)$/;

/** What the person's request history says was sent for a job, or null when it kept no body. */
export function sentFromHistory(jobId: string, record: RequestHistoryRecord): SentWork | null {
  const sent = sentFields(record);
  if (!sent) return null;
  const { fields, files } = sent;
  const words = [fields.prompt, fields.lyrics, fields.input].find((text) => typeof text === "string" && text.trim());
  return {
    jobId,
    tab: PICTURE_ROUTE.test(routeWords(record.summary.route)) ? "image" : "workflow",
    model: (typeof fields.model === "string" && fields.model) || record.summary.run?.workflow || "",
    prompt: typeof words === "string" ? withoutRemovedParts(words).trim() : "",
    request: fields,
    ...(files.length ? { fileInputs: files.map((file) => file.field), pictures: files.every((file) => file.picture) } : {}),
  };
}

/** The word for what a job makes. The tab that sent it knows it best, so the card, the notice and the tiles agree. */
export const workNoun = (personId: string | null | undefined, job: { job_id: string; intent: string; capability?: string | null }) =>
  madeNoun(readSent(personId, job.job_id)?.kind, job.capability, intentKind(job.intent));

/** Files this request had that are gone, since a reload drops them. */
export const filesAreGone = (sent: SentWork) => Boolean(sent.fileInputs?.length) && !filesOf.has(sent.jobId);

/** The kind of work Try opens. A request that names no workflow opens the workflows of what its job makes. */
const tryKind = (sent: SentWork | null, intent: string) =>
  sent && (sent.model || sent.tab === "image") ? sent.tab : intentKind(intent);

/** The page that makes it again. A job whose words nobody kept opens the same kind of work, empty. */
export function againLink(sent: SentWork | null, intent: string): string {
  const named = sent?.model ? { [sent.tab === "workflow" ? "workflow" : "model"]: sent.model } : {};
  return `/try/?${new URLSearchParams({ capability: tryKind(sent, intent), ...named })}`;
}

/**
 * Hands the same words and files to Try, which sends them. `edit` only fills the form in, for a request that cannot
 * work as it was. Words from the request history only fill it in too: a photo or a link may be missing, and the person
 * looks at it before it is sent. Try puts the failure away once the gateway has accepted the new request.
 */
export function handOver(sent: SentWork | null, intent: string, edit: boolean): void {
  if (!sent || sent.forgotten) return;
  const hold = edit || Boolean(sent.request) || filesAreGone(sent);
  const files = filesOf.get(sent.jobId);
  storeHomeHandoff({
    capability: tryKind(sent, intent),
    model: sent.tab === "workflow" ? null : sent.model || null,
    prompt: sent.prompt,
    ...(sent.values ? { values: sent.values } : {}),
    ...(sent.request ? { request: sent.request } : {}),
    ...(files ? { files, file_inputs: sent.fileInputs } : {}),
    ...(hold ? { hold: true } : {}),
    failedJob: sent.jobId,
  });
}
