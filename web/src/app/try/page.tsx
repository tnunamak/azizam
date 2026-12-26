"use client";

import {
  useContext,
  useEffect,
  useLayoutEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { useSearchParams } from "next/navigation";
import { QueryClientContext } from "@tanstack/react-query";
import {
  AudioLines,
  MessageSquare,
  Copy,
  EyeOff,
  Ghost,
  GitBranch,
  Image as ImageIcon,
  Loader2,
  Mic,
  Pause,
  Play,
  Layers,
  Box,
  Blocks,
} from "lucide-react";
import {
  WorkflowInputs,
  fileFieldOf,
  fillFromRequest,
  isFileInput,
  parseWorkflowInputs,
  workflowDefaults,
  workflowInputProblems,
  type WorkflowInput,
  type WorkflowInputMapping,
} from "./workflow-inputs";
import {
  mediaFrom,
  workflowJob,
  type WorkflowMedia,
  type WorkflowJob,
} from "./workflow-media";
import { outputKindOf } from "./workflow-input-meta";
import { MESH_FILE_SLOTS, makesAModelFromAPicture, meshModeState, photoTo3dOrder } from "./mesh-mode";
import { meshFormSpec } from "./mesh-fields";
import { MeshMode } from "./mesh-panel";
import { assignHandoffFiles, hasRequiredHandoffFiles, type PanelFiles } from "./handoff-files";
import { TRANSCRIBE_FILE_SLOTS } from "./transcribe-mode";
import { costFrom, localityLabel } from "./result-cost";
import { chatDefaultChoice } from "./chat-default";
import { isKnownWord, requestedKind, wordTab, type RequestedKind } from "./requested-kind";
import { runImageJob } from "./image-job";
import { EmbeddingResultPanel } from "@/app/try/embedding-result-panel";
import { summarizeEmbedding } from "@/app/try/embedding-result";
import { isNetworkFailure, networkFetch } from "@/lib/network-error";
import { sessionIsClosed } from "@/lib/session-end";
import { ReceiptLink } from "./receipt-link";
import { ResultMedia } from "./result-media";
import { JobsMode } from "./jobs-panel";
import type { JobOffer } from "@/lib/file-jobs";
import { VoicePicker, selectedVoice, type SpeechVoices } from "./voice-picker";
import { ServiceNotice, serviceUnavailable } from "@/components/product/service-notice";
import { accountApi } from "@/lib/account-api";
import { ApiError } from "@/lib/api";
import {
  workflowAvailabilityView,
  type WorkflowAvailability,
} from "@/lib/workflow-availability";
import { useViewer } from "@/components/shell/session";
import Link from "next/link";
import { Switch } from "@/components/ui/switch";
import { cn } from "@/lib/cn";
import {
  FORGET_EXTENSION,
  tryKeepState,
  withForget,
  type MemberPromptMemory,
  type TryKeepState,
} from "@/lib/prompt-memory";
import { periodWords, type RequestHistoryChoice } from "@/lib/request-history";
import { taskNames } from "@/lib/terms";
import { capabilityTryHelp, capabilityUiPresentation } from "@/lib/capability-words";
import { modelDisplayName } from "@/lib/model-name";
import { useKeptWork, useUnsavedWork, type UnsavedKind } from "@/lib/unsaved-work";
import { JobCard } from "@/components/jobs/job-card";
import { intentKind, jobView, madeNoun } from "@/components/jobs/job-view";
import { jobRequest, type LongJob } from "@/components/jobs/job-notices";
import { MUCH_LONGER, sentenceForPeople } from "@/lib/failure-words";
import { JobFailedError, acceptedJobAnswer, runFailure, StillMakingError } from "./run-failure";
import { putRetriedAway } from "@/components/jobs/dismissed-failures";
import { rememberSent } from "@/components/jobs/sent-work";
import { personJobId } from "@/components/jobs/use-watched-job";
import { acceptedJob } from "./accepted-job";
import { keptRequest, sendKept } from "./kept-request";
import { Button } from "@/components/ui/button";
import { useCopied } from "@/components/ui/copy-button";
import { MediaInput } from "@/components/media-input/media-input";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { takeHomeHandoff, type HomeHandoff } from "@/app/_home/handoff";
import { Skeleton } from "@/components/ui/skeleton";
import { PageHeader, EmptyState, ErrorState } from "@/components/product";
import { TechnicalDetails } from "@/components/product/technical-details";

type TryTab =
  | "chat"
  | "image"
  | "speech"
  | "transcribe"
  | "decide"
  | "embed"
  | "workflow"
  | "mesh"
  | "jobs";
type TryKey = { id: string; secret: string; appName: string };
type TryError = {
  message: string;
  /** Replaces "<tab> request failed" when the request did not fail. */
  heading?: string;
  /** The connection dropped; the gateway may still have finished. */
  lost?: boolean;
  /** Offer the Library, where a finished creation appears. */
  library?: boolean;
  /** The same request can work the next time: offer to send it again. */
  again?: boolean;
  /** The person's own job that failed, so that its failure goes when they send it again. */
  jobId?: string;
  /** Where the request stopped, when the gateway said (P3). */
  layer?: string;
  receiptId?: string | null;
  /** HTTP status, time and the raw answer, for Technical details. */
  technical?: string;
};
type RequestInfo = {
  path: string;
  body: unknown;
  multipart?: boolean;
  form?: Record<string, unknown>;
  files?: WorkflowExampleFile[];
};
type WorkflowExampleFile = {
  inputName: string;
  field: string;
  /** A made-up local path for the code examples only; never helper text. */
  examplePath: string;
  type?: string;
  required?: boolean;
  selected?: boolean;
};
type CatalogOption = {
  id: string;
  label: string;
  recommended?: boolean;
  capability: TryTab;
  price: string;
  locality: string;
  provider?: string;
  workflow?: WorkflowOption;
  speechVoices?: SpeechVoices;
  unavailableMessage?: string;
  /** Other ids that name the same model (an alias and its target). */
  alsoKnownAs?: string[];
  /** Where the catalog lists it (aliases first). The chat default follows this order. */
  order: number;
  /** Takes pictures as input, so it is a vision model rather than an ordinary chat model. */
  pictures: boolean;
  /** This option is the embedding capability. A row that also chats keeps its chat option, which is not embedding. */
  embedding: boolean;
};
type WorkflowOption = {
  id: string;
  short_id?: string;
  title: string;
  description?: string;
  /** The catalog's declared capability: "video", "music", "sfx", ... */
  capability?: string;
  /** Other names the gateway accepts for this workflow. */
  aliases?: string[];
  availability?: WorkflowAvailability;
  inputs: WorkflowInput[];
  inputMapping?: WorkflowInputMapping;
  jobRoutes?: { poll?: { path?: string }; content?: { path?: string } };
  outputs?: Array<{ kind?: string; type?: string; media_type?: string }>;
  /** How long it usually takes, as its description says. */
  typicalSeconds?: number;
  engine_binding?: string;
  /** The data's place among rival workflows for one route (lower is first); absent when unranked. */
  selectionRank?: number;
  native_route?: string | null;
  example_request?: {
    method?: string;
    path?: string;
    content_type?: string;
    body?: Record<string, unknown>;
    form?: Record<string, unknown>;
    curl?: string;
    python?: string;
    javascript?: string;
  };
};
/** A workflow's inputs as the person left them: its JSON, its attached files, and the words it last ran with. */
type WorkflowDraft = {
  json: string;
  files: Record<string, File | null>;
  base: string | undefined;
};
type CatalogState = "idle" | "loading" | "ready" | "empty" | "error";
type CatalogSection = "models" | "workflows";

type CatalogGroups = Partial<Record<TryTab, CatalogOption[]>>;
type Result = {
  title: string;
  body: string;
  answerNote?: string;
  copyAnswer?: boolean;
  runId?: number;
  elapsedMs: number;
  cost?: string;
  receiptId: string | null;
  /** The receipt could not be checked; this is what to check again. */
  receiptLookup?: ReceiptLookup;
  checkingReceipt?: boolean;
  /** What the gateway did not return ("reply", "picture"), when it was missing. */
  missing?: string;
  request: RequestInfo;
  imageUrl?: string;
  imageModel?: string;
  audioUrl?: string;
  downloadUrl?: string;
  downloadName?: string;
  /** An embeddings answer the result panel can summarize. */
  embedding?: unknown;
  media?: WorkflowMedia[];
  job?: WorkflowJob;
  /** What the workflow behind `job` makes and how long that usually takes. */
  making?: { workflowId?: string; noun: string; kind: string; typicalSeconds?: number };
  /** The finished job's files were asked for; without any media, it returned none. */
  jobLoaded?: boolean;
  /** The finished work could not be loaded into the page. It is made, and in the Library. */
  jobNotLoaded?: boolean;
  technical?: string;
  probabilities?: Array<{ option: string; probability: number | null }>;
  /** The run asked the gateway not to keep its words, or memory was off. */
  promptNotSaved?: boolean;
  /** The run was sent with keep request history off: nothing about it was kept. */
  historyOff?: boolean;
};

/** Tabs whose words the gateway can keep with what they make. */
const MEMORY_TABS = new Set<TryTab>(["image", "speech", "workflow"]);
/** Keep request history switched off, remembered for the browser session. */
const FORGET_SESSION_KEY = "azizam.try.forget";
/** Remove secrets persisted by older versions; new keys stay in page memory. */
const TRY_KEY_STORAGE_KEY = "azizam.try.key";

function forgetStoredTryKey() {
  try {
    localStorage.removeItem(TRY_KEY_STORAGE_KEY);
  } catch {
    // Storage may be blocked; never fall back to persisting a secret.
  }
}

// Prompt boxes start empty, with a placeholder. A workflow starts from its own example inputs.
const DEFAULTS: Record<TryTab, { model: string; prompt: string }> = {
  chat: { model: "", prompt: "" },
  image: { model: "", prompt: "" },
  speech: { model: "", prompt: "" },
  transcribe: { model: "", prompt: "" },
  decide: { model: "", prompt: "" },
  embed: { model: "", prompt: "" },
  workflow: { model: "", prompt: "{}" },
  mesh: { model: "", prompt: "" },
  jobs: { model: "", prompt: "" },
};
const TRY_TABS = Object.keys(DEFAULTS) as TryTab[];
/**
 * "Try an example" fills a tab with sample words for its mode. A member reads
 * these, so they carry no gateway test words.
 */
const EXAMPLES: Partial<Record<TryTab, string>> = {
  chat: "Reply with one short sentence.",
  image: "A calm teal fish mark on a white card.",
  speech: "The gateway is ready.",
  decide: "What should I do?",
  embed: "Pancakes need flour, eggs and milk.",
};
/** The decide tab's other two boxes, filled by its example. */
const DECIDE_STATE_EXAMPLE = "It is raining and the bus is 20 minutes late.";
const DECIDE_OPTIONS_EXAMPLE = "Take a taxi\nWait for the bus";
const DECIDE_STATE_PLACEHOLDER = "Describe what is happening";
const DECIDE_OPTIONS_PLACEHOLDER = "One option per line";
/** What an empty prompt box says it is for. */
const PLACEHOLDERS: Partial<Record<TryTab, string>> = {
  chat: "Ask a question or give a task",
  image: "Describe the picture you want",
  speech: "Type the words to hear spoken",
  decide: "What do you need to decide?",
  embed: "Type the text to turn into numbers",
};
/** Run says so when a tab's prompt is empty, instead of sending it. */
const EMPTY_PROMPT_MESSAGE: Partial<Record<TryTab, string>> = {
  chat: "Enter a prompt before running chat.",
  image: "Describe the picture before running it.",
  speech: "Type the words to speak before running it.",
  decide: "Enter a question before running it.",
  embed: "Enter some text before running it.",
};

/** The words a tab starts with. Words that differ from these, or from what the tab last ran with, are unsent. */
function startWords(tab: TryTab): string {
  return tab === "decide" ? JSON.stringify(["", "", ""]) : DEFAULTS[tab].prompt;
}

/** A picture's identity for the unsent check. The same picture chosen again is not a change. */
function fileIdentity(file: File | null | undefined) {
  return file ? JSON.stringify([file.name, file.size, file.lastModified]) : "";
}

/** Whether any of a workflow's inputs holds a different picture from the one it last ran with. */
function filesDiffer(files: Record<string, File | null>, base: Record<string, File | null>) {
  return Object.keys({ ...files, ...base }).some(
    (name) => fileIdentity(files[name]) !== fileIdentity(base[name]),
  );
}

/** A workflow left behind is unsent when its words differ from what it last ran with, or a picture differs from its last run. */
function draftIsUnsent(draft: WorkflowDraft, lastRun: Record<string, File | null>) {
  return draft.json !== (draft.base ?? startWords("workflow")) || filesDiffer(draft.files, lastRun);
}

/** The kind of work a running request makes: a picture, audio or video, or else the answer it waits for. */
function madeKind(tab: TryTab | null, capability: string | undefined): Exclude<UnsavedKind, "form"> {
  // A workflow makes what its catalog capability says; the other tabs make what their names say.
  const made = tab === "workflow" ? capability : tab;
  if (made === "image") return "try-picture";
  if (made === "speech" || made === "music" || made === "sfx") return "try-audio";
  if (made === "video") return "try-video";
  return "try-waiting";
}

const TAB_ITEMS: Array<{
  value: TryTab;
  label: string;
  icon: typeof MessageSquare;
  help: string;
}> = [
  {
    value: "chat",
    label: taskNames.chat,
    icon: MessageSquare,
    help: capabilityTryHelp.chat,
  },
  {
    value: "image",
    label: taskNames.image,
    icon: ImageIcon,
    help: capabilityTryHelp.image,
  },
  {
    value: "speech",
    label: taskNames.speech,
    icon: AudioLines,
    help: capabilityTryHelp.speech,
  },
  {
    value: "transcribe",
    label: taskNames.transcribe,
    icon: Mic,
    help: capabilityTryHelp.transcribe,
  },
  {
    value: "decide",
    label: taskNames.decisions,
    icon: GitBranch,
    help: capabilityTryHelp.decide,
  },
  {
    value: "embed",
    label: taskNames.embeddings,
    icon: Layers,
    help: capabilityTryHelp.embed,
  },
  {
    value: "workflow",
    label: "Videos and more",
    icon: GitBranch,
    help: "Make a video, a song or something else.",
  },
  {
    value: "mesh",
    label: "Photo to 3D",
    icon: Box,
    help: capabilityTryHelp.mesh,
  },
  {
    // Work an engine added. One job names the tab itself (its label is in the catalog); several share this name.
    value: "jobs",
    label: "More tools",
    icon: Blocks,
    help: "",
  },
];

/**
 * The panels that take files on a form of their own, each with the file slots it declares. A file Home sends goes
 * through assignHandoffFiles to the slots of the tab it opened on; the workflow form's slots are its inputs'.
 */
const PANEL_FILES: Partial<Record<TryTab, PanelFiles>> = {
  mesh: { slots: MESH_FILE_SLOTS, startsItself: true },
  transcribe: { slots: TRANSCRIBE_FILE_SLOTS },
};

/** Whether a link's name is this workflow: its id, its short id or an alias. */
function isNamed(workflow: WorkflowOption, name: string) {
  return workflow.id === name || workflow.short_id === name || Boolean(workflow.aliases?.includes(name));
}

function workflowMakes(option: CatalogOption, kind: RequestedKind) {
  const capability = option.workflow?.capability;
  return Boolean(capability && kind.capabilities.includes(capability));
}

/** The kind of work a link's word asks for, given the workflows a catalog lists. */
function kindIn(key: string | undefined, workflows: CatalogOption[] | undefined): RequestedKind | null {
  if (!key) return null;
  return requestedKind(key, new Set((workflows ?? []).flatMap((option) => option.workflow?.capability ?? [])));
}

/** What the model picker is called in the "none available" line. */
const EMPTY_NOUN: Record<TryTab, string> = {
  chat: "chat models",
  image: "picture models",
  speech: "voice models",
  transcribe: "transcription models",
  decide: "decision models",
  embed: "embedding models",
  workflow: "workflows",
  mesh: "3D models",
  jobs: "tools",
};

function baseUrl() {
  if (typeof window === "undefined") return "";
  return `${window.location.origin}/openai/v1`;
}

function publicPath(path: string) {
  if (path.startsWith("/gateway/")) return path;
  return path.startsWith("/v1/") ? path : `/openai/v1${path}`;
}

class PublicRequestError extends ApiError {
  constructor(
    message: string,
    public response: Response,
    public payload: unknown,
    public elapsedMs: number,
  ) {
    super("public_request_failed", message, response.status);
  }

  /** The layer the gateway named in the error's details, if any. */
  get layer() {
    const layer = (
      this.payload as { error?: { details?: { layer?: unknown } } } | null
    )?.error?.details?.layer;
    return typeof layer === "string" && layer in LAYER_HEADINGS
      ? layer
      : undefined;
  }
}

/**
 * A failure's heading names the layer that stopped it (P3). The layers are
 * the gateway's public failure vocabulary; "unknown" has no heading of its
 * own, so the card keeps "<task> request failed".
 */
const LAYER_HEADINGS: Record<string, string> = Object.fromEntries([
  ["request", "The request wasn’t accepted"],
  ["account", "Your account stopped this request"],
  ["library", "A Library item isn’t available"],
  ["gateway", "The gateway stopped this request"],
  ["engine", "The engine stopped this request"],
  // Pairs, not an object literal: the model/voice guard reads `model: "…"`
  // as a hard-coded model id.
  ["model", "The model stopped this request"],
  ["workflow", "The workflow stopped this request"],
]);

/** Said when nothing shows where a request stopped. */
const UNKNOWN_FAILURE = "We couldn’t tell where this request stopped.";

/** The connection dropped and the gateway may still have finished the work. */
class LostRequestError extends Error {
  constructor(
    public tab: TryTab,
    public jobId?: string,
  ) {
    super("The connection dropped before the answer came back.");
  }
}

const IMAGE_JOB_PATH = "/gateway/v1/media/jobs/image-generations";

function lostCopy(
  tab: TryTab,
): Pick<TryError, "heading" | "message" | "library"> {
  if (tab === "image" || tab === "speech" || tab === "workflow")
    return {
      heading: "The connection dropped",
      message: "Look in your Library in a minute. If it isn’t there, try again.",
      library: true,
    };
  return {
    heading: "The connection dropped",
    message:
      "The answer did not come back. Edit and run again when you are back online.",
  };
}

function newIdempotencyKey() {
  const random =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `try-${random}`;
}

function createdAtSeconds(value: unknown) {
  if (typeof value === "number") return value > 1e12 ? value / 1000 : value;
  if (typeof value === "string") {
    const parsed = Date.parse(value);
    return Number.isNaN(parsed) ? null : parsed / 1000;
  }
  return null;
}

/**
 * After a lost connection, the picture may already be in the Library. Look
 * for the newest picture from this job, or made for this prompt, since the
 * run began. A prompt that was not kept has no prompt to match, so the job
 * is the better key.
 */
async function recentCreation(
  prompt: unknown,
  startedAtMs: number,
  jobId?: string,
) {
  if ((typeof prompt !== "string" || !prompt) && !jobId) return null;
  try {
    const response = await networkFetch("/me/api/media?kind=image&limit=5", {
      credentials: "same-origin",
    });
    if (!response.ok) return null;
    const payload = (await response.json()) as {
      assets?: Array<{
        asset_id?: string;
        kind?: string;
        prompt?: string | null;
        job_id?: string | null;
        created_at?: unknown;
        available?: boolean;
      }>;
    };
    const found = (payload.assets ?? []).find((asset) => {
      const created = createdAtSeconds(asset.created_at);
      return (
        asset.asset_id &&
        asset.available !== false &&
        (asset.kind ?? "image") === "image" &&
        ((jobId && asset.job_id === jobId) ||
          (typeof prompt === "string" && prompt && asset.prompt === prompt)) &&
        created !== null &&
        created >= startedAtMs / 1000 - 5
      );
    });
    return found?.asset_id ?? null;
  } catch {
    return null;
  }
}

/** Why a picture's job failed. The person's own list of jobs has the sentence for people; the job may hold other text. */
async function pictureFailure(jobId: string, message: string | undefined) {
  const own = await jobRequest<{ job: LongJob }>(`/me/api/jobs/${encodeURIComponent(jobId)}`).catch(() => null);
  const view = own?.job ? jobView(own.job) : null;
  return new JobFailedError(view ? view.reason : sentenceForPeople(message), view?.sameCanWork ?? true, personJobId(jobId));
}

/**
 * The address a recovered picture loads from. The download route answers with
 * JSON; its `download_url` is the picture, so an image must not load the route
 * itself. Null when the answer does not name one.
 */
async function pictureDownloadUrl(assetId: string): Promise<string | null> {
  try {
    const response = await networkFetch(
      `/me/api/media/${encodeURIComponent(assetId)}/download`,
      { credentials: "same-origin" },
    );
    if (!response.ok) return null;
    const payload = (await response.json()) as { download_url?: unknown };
    return typeof payload.download_url === "string" && payload.download_url
      ? payload.download_url
      : null;
  } catch {
    return null;
  }
}

async function publicRequest(path: string, key: string, init: RequestInit) {
  const started = performance.now();
  const response = await networkFetch(publicPath(path), {
    ...init,
    headers: { authorization: `Bearer ${key}`, ...(init.headers ?? {}) },
  });
  const contentType = response.headers.get("content-type") ?? "";
  const payload = contentType.includes("application/json")
    ? await response.json().catch((error: unknown) => {
        if (isNetworkFailure(error)) throw error;
        if (!response.ok) return null;
        throw new Error("The gateway sent a reply we could not read. Try again.");
      })
    : await response.blob();
  const elapsedMs = Math.round(performance.now() - started);
  if (!response.ok) {
    const message =
      typeof payload === "object" &&
      payload !== null &&
      "error" in payload &&
      typeof (payload as { error?: { message?: unknown } }).error?.message ===
        "string"
        ? (payload as { error: { message: string } }).error.message
        : UNKNOWN_FAILURE;
    throw new PublicRequestError(message, response, payload, elapsedMs);
  }
  return { response, payload, elapsedMs };
}

function receiptFrom(response: Response, payload: unknown) {
  const header =
    response.headers.get("x-azizam-receipt-id") ??
    response.headers.get("x-azizam-request-id") ??
    response.headers.get("x-azizam-request-id") ??
    response.headers.get("x-request-id");
  if (header) return header;
  if (typeof payload === "object" && payload !== null) {
    const requestId = (payload as Record<string, unknown>).request_id;
    if (typeof requestId === "string") return requestId;
  }
  return null;
}

/** Where a run's receipt can be found: its request id, or its creations. */
type ReceiptLookup = { requestId: string | null; assetIds: string[] };
/** What a receipt check found; receiptLookup is set when the check itself failed. */
type ReceiptCheck = { receiptId: string | null; receiptLookup?: ReceiptLookup };

function receiptLookup(
  response: Response,
  payload: unknown,
  hint?: string | null,
): ReceiptLookup {
  // Media routes can return asset handles without a request-id header. The
  // account-scoped asset record carries the exact generation's provenance.
  const record = payload as {
    data?: Array<{ asset_id?: unknown }>;
    assets?: Array<{ asset_id?: unknown }>;
  } | null;
  const items = [
    ...(Array.isArray(record?.data) ? record.data : []),
    ...(Array.isArray(record?.assets) ? record.assets : []),
  ];
  return {
    requestId: receiptFrom(response, payload) ?? hint ?? null,
    assetIds: [
      ...new Set(
        items
          .map((item) => item?.asset_id)
          .filter((id): id is string => typeof id === "string" && id.length > 0),
      ),
    ].slice(0, 10),
  };
}

/**
 * Finds the run's receipt. "No receipt" and "could not check" are different
 * answers (PF-008): a missing receipt is a fact, a failed check is retried.
 */
async function checkReceipt(
  lookup: ReceiptLookup,
  signal?: AbortSignal,
): Promise<ReceiptCheck> {
  let failed = false;
  /** The id when its receipt exists; null when it does not. Throws on failure. */
  async function verify(requestId: string | null) {
    if (!requestId) return null;
    const receipt = await networkFetch(
      `/me/api/receipts/${encodeURIComponent(requestId)}`,
      { credentials: "same-origin", signal },
    );
    if (receipt.ok) return requestId;
    if (receipt.status === 404) return null;
    throw new Error(`Receipt check returned HTTP ${receipt.status}`);
  }
  try {
    const direct = await verify(lookup.requestId);
    if (direct) return { receiptId: direct };
  } catch {
    failed = true;
  }
  for (const id of lookup.assetIds) {
    try {
      const detail = await networkFetch(`/me/api/media/${encodeURIComponent(id)}`, {
        credentials: "same-origin",
        signal,
      });
      if (!detail.ok) {
        if (detail.status !== 404) failed = true;
        continue;
      }
      const value = (await detail.json()) as {
        asset?: { request_id?: unknown };
      };
      const requestId =
        typeof value.asset?.request_id === "string"
          ? value.asset.request_id
          : null;
      const verified = await verify(requestId);
      if (verified) return { receiptId: verified };
    } catch {
      failed = true;
    }
  }
  return failed ? { receiptId: null, receiptLookup: lookup } : { receiptId: null };
}

/** How long a receipt check may take before the answer says it could not be checked. */
const RECEIPT_CHECK_MS = 10_000;

/**
 * Checks a receipt for at most RECEIPT_CHECK_MS. The check's fetches are
 * aborted at the deadline; the wait also ends there, so a fetch that ignores
 * the abort cannot hold the answer's receipt line open. A check that did not
 * finish reads as "could not be checked", which offers Check again. The
 * caller's controller can also abort the check before then.
 */
async function timedReceipt(
  lookup: ReceiptLookup,
  controller = new AbortController(),
): Promise<ReceiptCheck> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<ReceiptCheck>((resolve) => {
    timer = setTimeout(() => {
      controller.abort();
      resolve({ receiptId: null, receiptLookup: lookup });
    }, RECEIPT_CHECK_MS);
  });
  try {
    return await Promise.race([checkReceipt(lookup, controller.signal), deadline]);
  } finally {
    clearTimeout(timer);
  }
}

function codeSnippets(request: RequestInfo) {
  const origin = typeof window === "undefined" ? "" : window.location.origin;
  const url =
    request.path.startsWith("/v1/") || request.path.startsWith("/gateway/")
      ? `${origin}${request.path}`
      : `${baseUrl()}${request.path}`;
  const model = (request.body as { model?: string }).model ?? "";
  const jsonBody = JSON.stringify(request.body, null, 2);
  if (request.multipart) {
    const form = request.form ?? { model };
    const files: WorkflowExampleFile[] = request.files?.filter(
      (file) => file.required !== false || file.selected,
    ) ?? [{ inputName: "file", field: "file", examplePath: "sample.wav" }];
    const fields = Object.entries(form)
      .filter(([, value]) => value !== undefined && value !== null)
      .map(([name, value]) => [
        name,
        typeof value === "object" ? JSON.stringify(value) : String(value),
      ]);
    const shellQuote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;
    const curlFields = fields.map(
      ([name, value]) => `  --form-string ${shellQuote(`${name}=${value}`)}`,
    );
    const curlFiles = files.map((file) => {
      const path = file.examplePath.replaceAll("\\", "\\\\").replaceAll('"', '\\"');
      return `  -F ${shellQuote(`${file.field}=@"${path}"${file.type ? `;type=${file.type}` : ""}`)}`;
    });
    const pythonFiles = files
      .map(
        (file) =>
          `    (${JSON.stringify(file.field)}, (${JSON.stringify(file.examplePath)}, stack.enter_context(open(${JSON.stringify(file.examplePath)}, "rb")), ${JSON.stringify(file.type ?? "application/octet-stream")})),`,
      )
      .join("\n");
    const jsFields = fields
      .map(
        ([name, value]) =>
          `form.set(${JSON.stringify(name)}, ${JSON.stringify(value)});`,
      )
      .join("\n");
    const jsFiles = files
      .map(
        (file) =>
          `form.append(${JSON.stringify(file.field)}, new Blob([await fs.readFile(${JSON.stringify(file.examplePath)})], {type: ${JSON.stringify(file.type ?? "application/octet-stream")}}), ${JSON.stringify(file.examplePath)});`,
      )
      .join("\n");
    return [
      {
        language: "curl",
        code: [
          `curl ${shellQuote(url)}`,
          '  -H "Authorization: Bearer $GATEWAY_API_KEY"',
          ...curlFields,
          ...curlFiles,
        ].join(" \\\n"),
      },
      {
        language: "Python",
        code: `import os\nimport json\nimport requests\nfrom contextlib import ExitStack\n\nwith ExitStack() as stack:\n    files = [\n${pythonFiles}\n    ]\n    data = json.loads(${JSON.stringify(JSON.stringify(Object.fromEntries(fields)))})\n    response = requests.post(${JSON.stringify(url)}, headers={"Authorization": f"Bearer {os.environ['GATEWAY_API_KEY']}"}, data=data, files=files)\n    print(response.status_code)\n    open("workflow-result", "wb").write(response.content)`,
      },
      {
        language: "JavaScript",
        code: `import fs from "node:fs/promises";\n\nconst form = new FormData();\n${jsFields}\n${jsFiles}\nconst response = await fetch(${JSON.stringify(url)}, {method: "POST", headers: {authorization: \`Bearer \${process.env.GATEWAY_API_KEY}\`}, body: form});\nconsole.log(response.status);\nawait fs.writeFile("workflow-result", Buffer.from(await response.arrayBuffer()));`,
      },
    ];
  }
  if (request.path === "/audio/speech") {
    return [
      {
        language: "curl",
        code: `curl '${url}' \\\n  -H "Authorization: Bearer $GATEWAY_API_KEY" \\\n  -H 'Content-Type: application/json' \\\n  -d '${jsonBody.replaceAll("'", "'\\''")}' \\\n  --output speech.mp3`,
      },
      {
        language: "Python",
        code: `import os\nimport json\nimport requests\n\npayload = json.loads(${JSON.stringify(jsonBody)})\nresponse = requests.post(\n    "${url}",\n    headers={"Authorization": f"Bearer {os.environ['GATEWAY_API_KEY']}"},\n    json=payload,\n)\nopen("speech.mp3", "wb").write(response.content)`,
      },
      {
        language: "JavaScript",
        code: `import fs from "node:fs/promises";\n\nconst response = await fetch("${url}", {\n  method: "POST",\n  headers: {\n    authorization: \`Bearer \${process.env.GATEWAY_API_KEY}\`,\n    "content-type": "application/json",\n  },\n  body: JSON.stringify(${jsonBody}),\n});\nawait fs.writeFile("speech.mp3", Buffer.from(await response.arrayBuffer()));`,
      },
    ];
  }
  return [
    {
      language: "curl",
      code: `curl '${url}' \\\n  -H "Authorization: Bearer $GATEWAY_API_KEY" \\\n  -H 'Content-Type: application/json' \\\n  -d '${jsonBody.replaceAll("'", "'\\''")}'`,
    },
    {
      language: "Python",
      code: `import os\nimport json\nimport requests\n\npayload = json.loads(${JSON.stringify(jsonBody)})\nresponse = requests.post(\n    "${url}",\n    headers={"Authorization": f"Bearer {os.environ['GATEWAY_API_KEY']}"},\n    json=payload,\n)\nprint(response.json())`,
    },
    {
      language: "JavaScript",
      code: `const response = await fetch("${url}", {\n  method: "POST",\n  headers: {\n    authorization: \`Bearer \${process.env.GATEWAY_API_KEY}\`,\n    "content-type": "application/json",\n  },\n  body: JSON.stringify(${jsonBody}),\n});\nconsole.log(await response.json());`,
    },
  ];
}

function textFromChat(payload: unknown) {
  const choice = (
    payload as { choices?: Array<{ message?: { content?: string } }> }
  )?.choices?.[0];
  const content = choice?.message?.content;
  return typeof content === "string" && content.trim() ? content : null;
}

function imageFrom(payload: unknown) {
  const item = (
    payload as { data?: Array<{ url?: string; b64_json?: string }> }
  )?.data?.[0];
  if (item?.url) return item.url;
  if (item?.b64_json) return `data:image/png;base64,${item.b64_json}`;
  return undefined;
}

function decisionRows(payload: unknown, options: string[]) {
  const record = payload as Record<string, unknown>;
  const answer =
    (record.answers as { route?: Record<string, unknown> } | undefined)
      ?.route ?? (record.answer as Record<string, unknown> | undefined);
  const probabilities =
    answer?.probabilities ??
    record.probabilities ??
    record.probs ??
    (record.decision as { probabilities?: unknown } | undefined)?.probabilities;
  if (probabilities && typeof probabilities === "object") {
    return options.map((option) => {
      const value = (probabilities as Record<string, unknown>)[option];
      return { option, probability: typeof value === "number" ? value : null };
    });
  }
  return options.map((option) => ({ option, probability: null }));
}

function groupCatalog(payload: unknown) {
  if (
    !payload ||
    typeof payload !== "object" ||
    !Array.isArray((payload as { aliases?: unknown }).aliases) ||
    !Array.isArray((payload as { models?: unknown }).models)
  ) {
    throw new Error("Invalid model catalog: expected aliases and models arrays");
  }
  const records = [
    ...(payload as { aliases: unknown[] }).aliases,
    ...(payload as { models: unknown[] }).models,
  ];
  const grouped: Partial<Record<TryTab, CatalogOption[]>> = {};
  // A stable alias ("image") and the model it points at ("krea2-turbo") are
  // one choice, not two. The alias stays; the model's id still selects it.
  const aliasTargets: Partial<Record<TryTab, Map<string, CatalogOption>>> = {};
  for (const [order, value] of records.entries()) {
    if (typeof value !== "object" || value === null) continue;
    const record: Record<string, unknown> = { ...(value as Record<string, unknown>), capability_presentations: (payload as { capability_presentations?: unknown }).capability_presentations };
    const id =
      stringValue(record.id) ??
      stringValue((record.use as { model?: unknown } | undefined)?.model) ??
      stringValue(record.model) ??
      stringValue(record.name);
    if (!id) continue;
    // A model whose file is not on this machine cannot run, so it is no choice, and it must not make the name of an
    // installed one look like a duplicate.
    const availability = record.availability as { evidence?: { kind?: string }; reason_code?: string } | undefined;
    if (availability?.evidence?.kind === "missing_model_file" || availability?.reason_code === "required_file_missing") continue;
    const capabilities = capabilitiesFor(record);
    if (!capabilities.length) continue;
    for (const capability of capabilities) {
      const option: CatalogOption = {
        id,
        order,
        pictures: takesPictures(record),
        embedding: makesEmbeddingsAs(record, capability),
        label: modelDisplayName(id, {
          models: [
            {
              id,
              title: stringValue(record.title) ?? stringValue(record.name),
              display_name: stringValue(record.display_name),
            },
          ],
        }),
        recommended: record.recommended === true,
        capability,
        price: costLabel(record.cost),
        locality: localityLabel(record),
        provider: stringValue(record.provider) ?? undefined,
        speechVoices: record.speech_voices as SpeechVoices | undefined,
        unavailableMessage: (record.availability as { status?: string } | undefined)?.status === "unavailable"
          ? serviceUnavailable(stringValue(record.engine_label) ?? stringValue(record.title) ?? "This model")
          : undefined,
      };
      const targets = (aliasTargets[capability] ??= new Map());
      const sameChoice = targets.get(id);
      if (sameChoice) {
        sameChoice.alsoKnownAs = [...(sameChoice.alsoKnownAs ?? []), id];
        continue;
      }
      if (!(grouped[capability] ?? []).some((existing) => existing.id === id)) {
        grouped[capability] = [...(grouped[capability] ?? []), option];
        if (record.alias === true && Array.isArray(record.use_names)) {
          for (const name of record.use_names) {
            if (typeof name === "string" && name !== id) {
              targets.set(name, option);
            }
          }
        }
      }
    }
  }
  for (const capability of Object.keys(grouped) as TryTab[]) {
    const labelCounts = new Map<string, number>();
    for (const option of grouped[capability] ?? []) {
      const label = option.label.trim().toLocaleLowerCase();
      labelCounts.set(label, (labelCounts.get(label) ?? 0) + 1);
    }
    grouped[capability] = [...(grouped[capability] ?? [])]
      .sort((a, b) => {
        const rank = (option: CatalogOption) =>
          option.recommended
            ? 0
            : option.locality === "Local"
              ? 1
              : option.price.startsWith("Paid")
                ? 2
                : 3;
        return rank(a) - rank(b);
      })
      .map((option) => {
        const label = option.label.trim().toLocaleLowerCase();
        return (labelCounts.get(label) ?? 0) > 1
          ? {
              ...option,
              label: [option.label, option.provider, modelDisplayName(option.id)]
                .filter(Boolean)
                .join(" · "),
            }
          : option;
      });
  }
  return grouped;
}

function groupWorkflows(payload: unknown): CatalogOption[] {
  if (
    !payload ||
    typeof payload !== "object" ||
    !Array.isArray((payload as { workflows?: unknown }).workflows)
  ) {
    throw new Error("Invalid workflow catalog: expected a workflows array");
  }
  const options: CatalogOption[] = [];
  for (const value of (payload as { workflows: unknown[] }).workflows) {
    if (typeof value !== "object" || value === null) continue;
    const record = value as Record<string, unknown>;
    const workflow: WorkflowOption = {
      id: String(record.id ?? ""),
      short_id: stringValue(record.short_id) ?? undefined,
      title:
        stringValue(record.title) ??
        stringValue(record.display_name) ??
        String(record.id ?? ""),
      description: stringValue(record.description) ?? undefined,
      capability: stringValue(record.capability) ?? undefined,
      aliases: Array.isArray(record.aliases)
        ? record.aliases.filter((name): name is string => typeof name === "string")
        : undefined,
      availability: record.availability as WorkflowOption["availability"],
      outputs: Array.isArray(record.outputs)
        ? (record.outputs as WorkflowOption["outputs"])
        : [],
      inputs: Array.isArray(record.inputs)
        ? (record.inputs as WorkflowInput[])
        : [],
      typicalSeconds: typeof record.typical_seconds === "number" ? record.typical_seconds : undefined,
      engine_binding: stringValue(record.engine_binding) ?? undefined,
      selectionRank: typeof record.selection_rank === "number" ? record.selection_rank : undefined,
      native_route:
        record.native_route === null
          ? null
          : (stringValue(record.native_route) ?? undefined),
      example_request: workflowExampleRequest(record.example_request),
      ...workflowExecution(record),
    };
    if (!workflow.id) continue;
    options.push({
      id: workflow.id,
      label: workflowPickerLabel(workflow),
      capability: "workflow" as const,
      price: "",
      locality: "Workflow manifest",
      order: options.length,
      pictures: false,
      embedding: false,
      workflow,
    });
  }
  return options;
}

/** The picker names the state with the same words as the Workflows page. */
function workflowPickerLabel(workflow: WorkflowOption) {
  const title = workflow.title || workflow.id;
  const note = workflowAvailabilityView(workflow.availability, {
    owner: false,
  }).pickerNote;
  return note ? `${title} · ${note}` : title;
}

function workflowExecution(record: Record<string, unknown>) {
  const openapi = record.openapi as
    | { execution?: Record<string, unknown> }
    | undefined;
  const execution = openapi?.execution;
  if (!execution) return {};
  const example = record.example_request as { path?: string } | undefined;
  const routes = [execution.sync, execution.async] as Array<
    | {
        path?: string;
        submit?: { path?: string };
        fields?: WorkflowInputMapping;
        poll?: { path?: string };
        content?: { path?: string };
      }
    | undefined
  >;
  const route = routes.find(
    (route) => route && (route.path ?? route.submit?.path) === example?.path,
  );
  return {
    inputMapping: route?.fields,
    jobRoutes: route ? { poll: route.poll, content: route.content } : undefined,
  };
}

function workflowExampleRequest(
  value: unknown,
): WorkflowOption["example_request"] {
  if (typeof value !== "object" || value === null) return undefined;
  const record = value as Record<string, unknown>;
  return {
    method: stringValue(record.method) ?? undefined,
    path: stringValue(record.path) ?? undefined,
    content_type: stringValue(record.content_type) ?? undefined,
    body:
      typeof record.body === "object" && record.body !== null
        ? (record.body as Record<string, unknown>)
        : undefined,
    form:
      typeof record.form === "object" && record.form !== null
        ? (record.form as Record<string, unknown>)
        : undefined,
    curl: stringValue(record.curl) ?? undefined,
    python: stringValue(record.python) ?? undefined,
    javascript: stringValue(record.javascript) ?? undefined,
  };
}

const EXAMPLE_SUFFIX: Record<string, string> = {
  image: "png",
  video: "mp4",
  audio: "wav",
};

/**
 * The multipart file parts a workflow's request carries: one per file input,
 * by the same rule the form uses to give that input its picker, so each
 * picture has exactly one control.
 */
function missingMediaCopy(input: WorkflowInput | undefined): string {
  const family = input?.media_type?.split("/")[0];
  if (family === "image") return "Add the missing picture first.";
  if (family === "video") return "Add the missing video first.";
  if (family === "audio") return "Add the missing audio first.";
  return "Add the missing file first.";
}

function workflowFileSpecs(workflow: WorkflowOption): WorkflowExampleFile[] {
  if (!requestIsMultipart(workflow)) return [];
  const specs: WorkflowExampleFile[] = [];
  for (const input of workflow.inputs) {
    if (input.ignored || input.accepted === false) continue;
    if (!isFileInput(input, workflow.inputMapping)) continue;
    const field = fileFieldOf(input, workflow.inputMapping);
    const family = input.media_type?.split("/")[0] ?? "";
    specs.push({
      inputName: input.name,
      field,
      examplePath: `./${input.name.replace(/_/g, "-")}.${EXAMPLE_SUFFIX[family] ?? "bin"}`,
      required: input.required === true,
    });
  }
  return specs;
}

/** The files Home sent, set on a workflow's file inputs (see assignHandoffFiles). */
function filesForWorkflow(workflow: WorkflowOption, files: File[], fileInputs?: string[]): Record<string, File | null> {
  return assignHandoffFiles(
    files,
    workflowFileSpecs(workflow).map((spec) => ({
      inputName: spec.inputName,
      required: spec.required === true,
      family: workflow.inputs.find((input) => input.name === spec.inputName)?.media_type?.split("/")[0] ?? "",
    })),
    fileInputs,
  );
}

/** Files a hand-off could not bind stay out of the request, with their names visible. */
function droppedHandoffNotice(files: File[], chosen: Record<string, File | null>): string | null {
  const assigned = new Set(Object.values(chosen));
  const dropped = files.filter((file) => !assigned.has(file));
  return dropped.length
    ? `Could not attach ${dropped.map((file) => file.name).join(", ")}. Choose a matching file.`
    : null;
}

function stringValue(value: unknown) {
  return typeof value === "string" && value.trim() ? value : null;
}

function presentationFor(record: Record<string, unknown>) {
  return (record.capability_presentations ?? capabilityUiPresentation) as typeof capabilityUiPresentation;
}
function presentationTabs(record: Record<string, unknown>): Record<string, TryTab> {
  return presentationFor(record).tabs as Record<string, TryTab>;
}
function capabilitiesFor(record: Record<string, unknown>): TryTab[] {
  const capabilityIntents = Array.isArray(record.capabilities)
    ? record.capabilities
        .map((capability) =>
          typeof capability === "object" && capability !== null
            ? (capability as { intent?: unknown }).intent
            : capability,
        )
        .filter(Boolean)
    : [];
  const intents = [
    record.capability,
    record.kind,
    record.intent,
    ...capabilityIntents,
  ]
    .map((value) => String(value).toLowerCase().trim())
    .filter(Boolean);
  const tabs = new Set<TryTab>();
  for (const intent of intents) {
    const tab = presentationTabs(record)[intent];
    // Model rows lack the runnable descriptor required by Workflow. Only the
    // separately discovered workflow catalog can populate that picker.
    if (tab && tab !== "workflow") tabs.add(tab);
  }
  if (tabs.has("image") && !makesPicturesFromText(record)) tabs.delete("image");
  return [...tabs];
}

/**
 * "Make a picture" sends a prompt and nothing else, so it lists only models
 * that make a picture from a prompt. The catalog says what each model does:
 * its capability intents ("image.generate" makes; "image.edit" and
 * "image.analyze" start from a picture), its input modalities, and an
 * optional `task` for models that make a different kind of picture (texture
 * tiles). Rows without that detail keep the old behaviour.
 */
function makesPicturesFromText(record: Record<string, unknown>) {
  const task = stringValue(record.task);
  if (task && task !== presentationFor(record).text_image_task) return false;
  const summaries = Array.isArray(record.capabilities)
    ? (record.capabilities as unknown[]).filter(
        (item): item is Record<string, unknown> =>
          typeof item === "object" && item !== null,
      )
    : [];
  const imageIntents = summaries.filter(
    (item) => (presentationFor(record).text_image_intents as readonly string[]).some(
      (intent) => intent.split(".")[0] === String(item.intent ?? "").split(".")[0],
    ),
  );
  if (!imageIntents.length) return true;
  return imageIntents.some((item) => {
    if (!(presentationFor(record).text_image_intents as readonly string[]).includes(String(item.intent))) return false;
    const input = Array.isArray(item.input_modalities)
      ? item.input_modalities
      : [];
    return !input.includes("image");
  });
}

/** The capability summaries a catalog row lists, each with its intent and modalities. */
function capabilitySummaries(record: Record<string, unknown>): Array<Record<string, unknown>> {
  return Array.isArray(record.capabilities)
    ? record.capabilities.filter(
        (item): item is Record<string, unknown> => typeof item === "object" && item !== null,
      )
    : [];
}

function capabilityTab(intent: unknown, record: Record<string, unknown>): TryTab | undefined {
  if (typeof intent !== "string") return undefined;
  const key = intent.toLowerCase().trim();
  return presentationTabs(record)[key];
}

/**
 * A chat model that takes a picture as input is a vision model, and the chat
 * default is never one. The catalog's input modalities say which.
 */
function takesPictures(record: Record<string, unknown>) {
  return capabilitySummaries(record).some((item) => {
    const input = Array.isArray(item.input_modalities) ? item.input_modalities : [];
    return capabilityTab(item.intent, record) === "chat" && input.includes("image");
  });
}

/**
 * Whether one catalog option of a row is an embedding model: its capability is embedding, or a capability
 * of the same kind lists an embedding output. A row that also chats keeps its chat option, which is not.
 */
function makesEmbeddingsAs(record: Record<string, unknown>, capability: TryTab) {
  return capability === "embed" || capabilitySummaries(record).some((item) => {
    const output = Array.isArray(item.output_modalities) ? item.output_modalities : [];
    return capabilityTab(item.intent, record) === capability && output.includes("embedding");
  });
}

function costLabel(value: unknown) {
  if (typeof value !== "object" || value === null) return "";
  const cost = value as { kind?: unknown; price?: unknown };
  if (cost.kind === "free") return "";
  if (cost.kind === "paid") {
    return cost.price == null ? "Paid" : `Paid · ${String(cost.price)}`;
  }
  return "";
}

function workflowExampleBody(workflow: WorkflowOption) {
  return requestIsMultipart(workflow)
    ? (workflow.example_request?.form ?? {})
    : (workflow.example_request?.body ?? {});
}

function requestIsMultipart(workflow: WorkflowOption) {
  return workflow.example_request?.content_type?.includes(
    "multipart/form-data",
  );
}

function selectedOrDefaultModel(
  current: string,
  options: CatalogOption[],
  explicit: boolean,
  defaultChoice: (options: CatalogOption[]) => CatalogOption | undefined,
) {
  if (!options.length) return explicit ? current : "";
  // A model that an alias stands for is selected through the alias.
  const standIn = options.find((option) =>
    option.alsoKnownAs?.includes(current),
  );
  if (standIn) return standIn.id;
  if (explicit) return current;
  if (options.some((option) => option.id === current)) return current;
  // A default that finds nothing leaves the choice empty for the person to make.
  return defaultChoice(options)?.id ?? "";
}

/** Most tabs start on the catalog's recommendation, else the first option. */
function recommendedChoice(options: CatalogOption[]) {
  return options.find((option) => option.recommended) ?? options[0];
}

export default function TryPage() {
  // Prefix for element ids, so two Try pages on one document never share one.
  const idBase = useId();
  const searchParams = useSearchParams();
  const requestedWorkflow = searchParams.get("workflow");
  const requestedCapability = searchParams.get("capability");
  const requestedModel = searchParams.get("model") ?? searchParams.get("alias");
  const requestedCapabilityKey = requestedCapability?.toLowerCase().trim();
  const [catalog, setCatalog] = useState<CatalogGroups>({});
  const linkedKind = useMemo(
    () => kindIn(requestedCapabilityKey, catalog.workflow),
    [requestedCapabilityKey, catalog.workflow],
  );
  const requestedTab: TryTab | null = requestedCapabilityKey
    ? ((wordTab(requestedCapabilityKey) as TryTab | undefined) ??
      (linkedKind && !linkedKind.untryable ? "workflow" : null))
    : null;
  // A word Try does not know can be a kind that a listed workflow makes, so what it opens waits for that list once.
  const [workflowsAsked, setWorkflowsAsked] = useState(false);
  const wordPending = Boolean(requestedCapabilityKey) && !workflowsAsked && !isKnownWord(requestedCapabilityKey ?? "");
  // A model in the link is a deliberate choice for this task, even when the
  // catalog does not list it. A kind of work names workflows, not models.
  const linkedModelTab: TryTab | null =
    requestedModel && !linkedKind && !wordPending ? (requestedTab ?? "chat") : null;
  // "Show all workflows" (or another task, for a kind Try cannot run)
  // clears what the link asked for; a new link asks again.
  const [kindCleared, setKindCleared] = useState(false);
  const [kindKey, setKindKey] = useState(requestedCapabilityKey);
  if (kindKey !== requestedCapabilityKey) {
    setKindKey(requestedCapabilityKey);
    setKindCleared(false);
  }
  const filterFor = (kind: RequestedKind | null) =>
    kind && !kind.untryable && !kindCleared && !requestedWorkflow ? kind : null;
  const kindFilter = filterFor(linkedKind);
  const [key, setKey] = useState<TryKey | null>(null);
  const keyGeneration = useRef(0);
  const [keyBusy, setKeyBusy] = useState(false);
  const [keyError, setKeyError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<TryTab>("chat");
  const viewer = useViewer();
  const queryClient = useContext(QueryClientContext);
  const personViewer = viewer.authenticated && !viewer.serviceAdmin;
  // Whether this person's requests are kept in History; the keep-history switch's note says what would be.
  // Undefined while loading, null when it cannot be read.
  const [historyChoice, setHistoryChoice] = useState<
    RequestHistoryChoice | null | undefined
  >(undefined);
  // Prompt memory: whether this person's runs keep their words. Read once;
  // the switch below starts from it and is remembered for the session.
  const [promptMemory, setPromptMemory] = useState<
    MemberPromptMemory | null | undefined
  >(undefined);
  const [forget, setForgetState] = useState(false);
  const [model, setModel] = useState(
    () =>
      Object.fromEntries(
        Object.entries(DEFAULTS).map(([tab, value]) => [tab, value.model]),
      ) as Record<TryTab, string>,
  );
  const [prompt, setPrompt] = useState(
    () =>
      Object.fromEntries(
        Object.entries(DEFAULTS).map(([tab, value]) => [tab, value.prompt]),
      ) as Record<TryTab, string>,
  );
  const [voicesByModel, setVoicesByModel] = useState<Record<string, string>>({});
  const [decisionState, setDecisionState] = useState("");
  const [options, setOptions] = useState("");
  // The words each tab last ran with, or a workflow's loaded example. Only tabs whose words differ are unsent.
  const [baseWords, setBaseWords] = useState<Partial<Record<TryTab, string>>>({});
  const wordsNow = (tab: TryTab) =>
    tab === "decide" ? JSON.stringify([prompt.decide, decisionState, options]) : prompt[tab];
  // The files on the forms of the panels that declare file slots, by the input each slot names.
  const [panelFiles, setPanelFiles] = useState<Record<string, File | null>>({});
  const file = panelFiles[TRANSCRIBE_FILE_SLOTS[0].inputName] ?? null;
  const setFile = (next: File | null) =>
    setPanelFiles((current) => ({ ...current, [TRANSCRIBE_FILE_SLOTS[0].inputName]: next }));
  const [workflowFiles, setWorkflowFiles] = useState<
    Record<string, File | null>
  >({});
  // The pictures each workflow's last run sent, by workflow. A picture that differs from its last run is unsent.
  const [lastRunFiles, setLastRunFiles] = useState<Record<string, Record<string, File | null>>>({});
  // What a person typed or attached for each workflow, kept while Try shows another one.
  const [workflowDrafts, setWorkflowDrafts] = useState<Record<string, WorkflowDraft>>({});
  // Run was pressed with something missing: show each field's message.
  const [workflowChecked, setWorkflowChecked] = useState(false);
  const formRefs = useRef<Partial<Record<TryTab, HTMLFormElement | null>>>({});
  // The gateway took the picture on: it goes on being made without this page.
  const [pictureAccepted, setPictureAccepted] = useState(false);
  const [recordingError, setRecordingError] = useState<string | null>(null);
  const [recording, setRecording] = useState(false);
  const recorder = useRef<MediaRecorder | null>(null);
  const stream = useRef<MediaStream | null>(null);
  const objectUrls = useRef<string[]>([]);
  const mounted = useRef(true);
  const acquiringMicrophone = useRef(false);
  const activeTabRef = useRef<TryTab>("chat");
  const explicitModelTabs = useRef<Set<TryTab>>(new Set());
  const initializedWorkflowId = useRef<string | null>(null);
  const chunks = useRef<Blob[]>([]);
  const runIds = useRef<Partial<Record<TryTab, number>>>({});
  // The receipt lookup in flight for each tab. A newer lookup for the tab cancels it.
  const receiptChecks = useRef<Partial<Record<TryTab, AbortController>>>({});
  const [jobOffers, setJobOffers] = useState<JobOffer[]>([]);
  const [running, setRunning] = useState<TryTab | null>(null);
  const [results, setResults] = useState<Partial<Record<TryTab, Result>>>({});
  // The run whose workflow result is on screen. Pressing Run does not change it; a new result does.
  // A layout effect: the card of a job that has already ended reports it in its first effect.
  const shownWorkflowRun = useRef<number | undefined>(undefined);
  useLayoutEffect(() => {
    shownWorkflowRun.current = results.workflow?.runId;
  }, [results.workflow?.runId]);
  const [errors, setErrors] = useState<Partial<Record<TryTab, TryError>>>({});
  const catalogRef = useRef<CatalogGroups>({});
  const catalogRequests = useRef<
    Partial<Record<CatalogSection, AbortController>>
  >({});
  const [catalogState, setCatalogState] = useState<
    Record<CatalogSection, CatalogState>
  >({ models: "idle", workflows: "idle" });
  const [unknownModelCount, setUnknownModelCount] = useState(0);
  const speechChoices = catalog.speech?.find((option) => option.id === model.speech)?.speechVoices;
  const voice = selectedVoice(speechChoices, voicesByModel[model.speech]);
  const parsedOptions = useMemo(
    () =>
      options
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    [options],
  );
  const workflowChoices = useMemo(
    () =>
      (catalog.workflow ?? []).filter(
        (option) => !kindFilter || workflowMakes(option, kindFilter),
      ),
    [catalog.workflow, kindFilter],
  );
  const selectedWorkflow = useMemo(
    () =>
      workflowChoices.find((option) => option.id === model.workflow)?.workflow,
    [workflowChoices, model.workflow],
  );
  // A link that names a 3D workflow opens the Photo to 3D tab: those workflows are listed under mesh, not Workflow.
  const requestedMeshWorkflow = Boolean(requestedWorkflow) &&
    (catalog.mesh ?? []).some(({ workflow }) => workflow && isNamed(workflow, requestedWorkflow ?? ""));
  const shownLastRun = selectedWorkflow ? (lastRunFiles[selectedWorkflow.id] ?? {}) : {};
  // The workflow tab is unsent while the workflow on screen has changed words or a picture since its last run, and also
  // while a workflow left behind has either: those drafts are shown again only when that workflow is opened.
  const workflowUnsent =
    wordsNow("workflow") !== (baseWords.workflow ?? startWords("workflow")) ||
    filesDiffer(workflowFiles, shownLastRun) ||
    Object.entries(workflowDrafts).some(
      ([id, draft]) => id !== selectedWorkflow?.id && draftIsUnsent(draft, lastRunFiles[id] ?? {}),
    );
  const unsentTabs = TRY_TABS.filter((tab) =>
    tab === "workflow"
      ? workflowUnsent
      : wordsNow(tab) !== (baseWords[tab] ?? startWords(tab)),
  );
  useUnsavedWork({ kind: "try-draft", count: unsentTabs.length, active: unsentTabs.length > 0 });
  useUnsavedWork({
    kind: madeKind(running, selectedWorkflow?.capability),
    active: running !== null && !pictureAccepted,
  });
  useKeptWork(pictureAccepted ? "picture" : null);
  const owner = viewer.admin;
  // The Photo to 3D tab exists only while the catalog lists its workflow as runnable for this viewer. It runs the data's
  // first choice, or the workflow a link names when that one can run.
  const meshStateOf = (workflow: WorkflowOption | undefined) =>
    workflow ? meshModeState(workflow.availability, { owner, engineBinding: workflow.engine_binding }) : "hidden";
  const firstMesh = catalog.mesh?.[0]?.workflow;
  const meshName = requestedWorkflow ?? (requestedTab === "mesh" ? requestedModel : null);
  const namedMesh = meshName
    ? catalog.mesh?.find(({ workflow }) => workflow && isNamed(workflow, meshName))?.workflow
    : undefined;
  const meshWorkflow = meshStateOf(namedMesh) === "hidden" ? firstMesh : namedMesh;
  const meshState = meshStateOf(meshWorkflow);
  const meshShown = meshState !== "hidden";
  // The jobs engines declare. The tab exists only while this person may run one.
  const shownTabs = TAB_ITEMS.filter(
    (tab) => (tab.value !== "mesh" || meshShown) && (tab.value !== "jobs" || jobOffers.length > 0),
  ).map((tab) => (tab.value === "jobs" && jobOffers.length === 1 ? { ...tab, label: jobOffers[0].label } : tab));
  // A tab that disappears while open falls back to Chat.
  const displayedTab: TryTab = shownTabs.some((tab) => tab.value === activeTab) ? activeTab : "chat";
  const workflowAvailability = selectedWorkflow
    ? workflowAvailabilityView(selectedWorkflow.availability, {
        owner,
        engineBinding: selectedWorkflow.engine_binding,
      })
    : null;
  const workflowOutputKind = outputKindOf(selectedWorkflow?.outputs);
  const workflowProblems = useMemo(
    () =>
      workflowChecked && selectedWorkflow
        ? workflowInputProblems(
            prompt.workflow,
            selectedWorkflow.inputs,
            selectedWorkflow.inputMapping,
            workflowOutputKind,
            workflowFiles,
          )
        : {},
    [
      workflowChecked,
      selectedWorkflow,
      prompt.workflow,
      workflowOutputKind,
      workflowFiles,
    ],
  );
  useEffect(() => {
    mounted.current = true;
    const urls = objectUrls.current;
    const checks = receiptChecks.current;
    return () => {
      mounted.current = false;
      keyGeneration.current += 1;
      if (recorder.current?.state === "recording") recorder.current.stop();
      stream.current?.getTracks().forEach((track) => track.stop());
      urls.forEach((url) => URL.revokeObjectURL(url));
      for (const check of Object.values(checks)) check?.abort();
    };
  }, []);

  useEffect(() => {
    forgetStoredTryKey();
  }, []);

  useEffect(() => {
    keyGeneration.current += 1;
    if (!viewer.authenticated) {
      setKey(null);
      setKeyBusy(false);
      setKeyError(null);
    }
  }, [viewer.authenticated]);

  useEffect(() => {
    if (requestedTab) setActiveTab(requestedTab);
  }, [requestedTab]);

  // A prompt typed on Home arrives in sessionStorage, never in the URL. It is taken once and sent as
  // one run, on the tab this page opened, once that tab is showing and its list has loaded.
  const homeHandoff = useRef<HomeHandoff | null | undefined>(undefined);
  const [handoffPending, setHandoffPending] = useState(false);
  // The tab whose form came on the page last. A tab panel shows its form one step after the tab opens.
  const [openedForm, setOpenedForm] = useState<TryTab | null>(null);
  const [handoffNotice, setHandoffNotice] = useState<string | null>(null);
  const handoffWorkflowId = useRef<string | null>(null);
  // The failed job that the filled-in form sends again. Its failure stays until the gateway accepts the new request.
  const retried = useRef<{ jobId: string; tab: TryTab; workflowId?: string } | null>(null);
  // Files Home sent to a workflow: they take the workflow's file inputs once that workflow's form is set up.
  const handoffFiles = useRef<File[]>([]);
  useEffect(() => {
    if (homeHandoff.current !== undefined || wordPending) return;
    const taken = takeHomeHandoff(requestedCapabilityKey ?? null);
    homeHandoff.current = taken;
    if (!taken || !requestedTab) {
      homeHandoff.current = null;
      return;
    }
    if (taken.failedJob) retried.current = { jobId: taken.failedJob, tab: requestedTab };
    const files = taken.files ?? [];
    if (taken.prompt && requestedTab !== "workflow") {
      const words = taken.prompt;
      setPrompt((current) => ({ ...current, [requestedTab]: words }));
    }
    const panel = PANEL_FILES[requestedTab];
    if (panel) {
      const chosen = assignHandoffFiles(files, panel.slots, taken.file_inputs);
      setPanelFiles((current) => ({ ...current, ...chosen }));
      setHandoffNotice(droppedHandoffNotice(files, chosen));
    }
    if (panel?.startsItself) {
      // The panel takes its files and starts itself.
      homeHandoff.current = null;
      return;
    }
    if (requestedTab === "workflow") handoffFiles.current = files;
    // Nothing to send (a hand-off to record in Try, say): the tab opens ready and the person presses Run.
    if (!taken.prompt && !files.length && !taken.request) {
      homeHandoff.current = null;
      return;
    }
    setHandoffPending(true);
  }, [requestedCapabilityKey, requestedTab, wordPending]);
  useEffect(() => {
    if (!handoffPending || !homeHandoff.current || !requestedTab || activeTab !== requestedTab) return;
    const section: CatalogSection = requestedTab === "workflow" ? "workflows" : "models";
    if (catalogState[section] !== "ready" && catalogState[section] !== "empty") return;
    // Wait for this workflow's form and every required file, even for a prompt-only hand-off.
    if (
      requestedTab === "workflow" &&
      (!selectedWorkflow ||
        handoffWorkflowId.current !== selectedWorkflow.id ||
        initializedWorkflowId.current !== selectedWorkflow.id ||
        !hasRequiredHandoffFiles(workflowFileSpecs(selectedWorkflow), workflowFiles))
    )
      return;
    const panel = PANEL_FILES[requestedTab];
    if (panel && !hasRequiredHandoffFiles(panel.slots, panelFiles)) return;
    const form = formRefs.current[requestedTab];
    if (!form) return;
    const { hold } = homeHandoff.current;
    homeHandoff.current = null;
    handoffWorkflowId.current = null;
    setHandoffPending(false);
    if (!hold) form.requestSubmit();
  }, [handoffPending, activeTab, requestedTab, openedForm, catalogState, prompt, selectedWorkflow, workflowFiles, panelFiles]);

  useEffect(() => {
    try {
      setForgetState(sessionStorage.getItem(FORGET_SESSION_KEY) === "1");
    } catch {
      // Storage can be blocked; the switch then starts off.
    }
  }, []);

  // "Try again" on an unreadable history setting asks both settings again.
  const [settingsRetries, setSettingsRetries] = useState(0);
  useEffect(() => {
    if (!personViewer) return;
    let live = true;
    const refresh = () => {
      void accountApi.promptMemory().then(
        (response) => live && setPromptMemory(response.prompt_memory),
        () => live && setPromptMemory(null),
      );
      void accountApi.requestHistory().then(
        (choice) => live && setHistoryChoice(choice),
        () => live && setHistoryChoice(null),
      );
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      live = false;
      window.removeEventListener("focus", refresh);
    };
  }, [personViewer, settingsRetries]);

  useEffect(() => {
    if (!requestedModel || !linkedModelTab) return;
    explicitModelTabs.current.add(linkedModelTab);
    setModel((current) => ({ ...current, [linkedModelTab]: requestedModel }));
  }, [linkedModelTab, requestedModel]);

  useEffect(() => {
    if (requestedTab === "mesh" || requestedMeshWorkflow) {
      setActiveTab("mesh");
    } else if (requestedWorkflow) {
      setActiveTab("workflow");
      setModel((current) => ({ ...current, workflow: requestedWorkflow }));
    }
  }, [requestedWorkflow, requestedTab, requestedMeshWorkflow]);

  useEffect(() => {
    void loadCatalog();
    const requests = catalogRequests.current;
    return () => {
      for (const controller of Object.values(requests)) controller.abort();
    };
    // The catalog is safe to read without a public API key. Run refreshes it
    // after minting a key so fallback model-list gateways still work.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestedCapabilityKey, requestedWorkflow]);

  useEffect(() => {
    // The values read here are the ones shown when the workflow changed: the workflow being left.
    const previous = initializedWorkflowId.current;
    if (previous && previous !== selectedWorkflow?.id) {
      const draft: WorkflowDraft = {
        json: prompt.workflow,
        files: workflowFiles,
        base: baseWords.workflow,
      };
      setWorkflowDrafts((drafts) => ({ ...drafts, [previous]: draft }));
    }
    if (!selectedWorkflow) {
      initializedWorkflowId.current = null;
      return;
    }
    if (initializedWorkflowId.current === selectedWorkflow.id) return;
    initializedWorkflowId.current = selectedWorkflow.id;
    setWorkflowChecked(false);
    const draft = workflowDrafts[selectedWorkflow.id];
    if (draft) {
      setPrompt((current) => ({ ...current, workflow: draft.json }));
      setBaseWords((current) => ({ ...current, workflow: draft.base }));
      setWorkflowFiles(draft.files);
      return;
    }
    const handoff = homeHandoff.current;
    const target = handoff?.model ?? requestedWorkflow;
    const takesHandoff = requestedTab === "workflow" && Boolean(handoff) &&
      (!target || isNamed(selectedWorkflow, target));
    if (takesHandoff) {
      handoffWorkflowId.current = selectedWorkflow.id;
      if (retried.current) retried.current.workflowId = selectedWorkflow.id;
    }
    const body = workflowExampleBody(selectedWorkflow);
    const inputs = workflowDefaults(
      selectedWorkflow.inputs,
      body,
      selectedWorkflow.inputMapping,
    );
    const example = JSON.stringify(inputs, null, 2);
    // Keep the example's other fields, but never replace the person's prompt with its sample words.
    // `values` is the whole form as it was sent: an input the person had emptied stays empty.
    const filled = (takesHandoff && handoff?.values) || inputs;
    if (takesHandoff && handoff?.request)
      fillFromRequest(inputs, selectedWorkflow.inputs, handoff.request, selectedWorkflow.inputMapping);
    else if (takesHandoff && !handoff?.values && handoff?.prompt) inputs.prompt = handoff.prompt;
    setPrompt((current) => ({
      ...current,
      workflow: JSON.stringify(filled, null, 2),
    }));
    setBaseWords((current) => ({ ...current, workflow: example }));
    const files = takesHandoff ? handoffFiles.current : [];
    const chosen = filesForWorkflow(selectedWorkflow, files, takesHandoff ? handoff?.file_inputs : undefined);
    setWorkflowFiles(chosen);
    if (takesHandoff) {
      setHandoffNotice(droppedHandoffNotice(files, chosen));
      handoffFiles.current = [];
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedWorkflow]);

  useEffect(() => {
    activeTabRef.current = activeTab;
    if (activeTab !== "transcribe") stopRecording();
    // On a phone the strip scrolls; keep the chosen chip in view.
    document
      .querySelector<HTMLElement>(
        '[aria-label="Try capability"] [data-state="active"]',
      )
      ?.scrollIntoView?.({ inline: "nearest", block: "nearest" });
  }, [activeTab]);

  const keepState: TryKeepState | null = personViewer
    ? promptMemory === undefined
      ? null
      : tryKeepState(promptMemory)
    : null;

  function setForget(next: boolean) {
    setForgetState(next);
    try {
      if (next) sessionStorage.setItem(FORGET_SESSION_KEY, "1");
      else sessionStorage.removeItem(FORGET_SESSION_KEY);
    } catch {
      // A blocked store only means the choice lasts for this page.
    }
  }

  function chooseTab(tab: TryTab) {
    setActiveTab(tab);
    // A kind Try cannot run was a notice about the link; choosing a task
    // answers it.
    if (linkedKind?.untryable) setKindCleared(true);
  }

  /** "Try an example" fills a tab's boxes with sample words for its mode. */
  function fillExample(tab: TryTab) {
    if (tab === "decide") {
      setPrompt((current) => ({ ...current, decide: EXAMPLES.decide ?? "" }));
      setDecisionState(DECIDE_STATE_EXAMPLE);
      setOptions(DECIDE_OPTIONS_EXAMPLE);
      return;
    }
    const sample = EXAMPLES[tab];
    if (sample !== undefined) setPrompt((current) => ({ ...current, [tab]: sample }));
  }

  async function retryCatalog(section: CatalogSection) {
    const loaded = await loadCatalogSection(section, key?.secret);
    // Without a key only the account catalog can be read. Run is off until
    // a list loads, so preparing the key, as Run does, also tries the
    // gateway's own model list.
    if (!loaded && section === "models" && !key?.secret && mounted.current)
      await prepareKey();
  }

  async function prepareKey() {
    const generation = keyGeneration.current;
    const current = () => mounted.current && generation === keyGeneration.current;
    setKeyBusy(true);
    setKeyError(null);
    try {
      const account = await accountApi.session();
      if (!current()) return null;
      if (!account.authenticated) {
        setKey(null);
        throw new Error("Sign in to create a Try key.");
      }
      // Only reuse a key whose secret this page still holds. A reload or
      // another tab asks for a fresh key without touching other tabs' keys.
      const cached = key;
      const credential = await accountApi.tryKey(cached?.id ?? null);
      if (!current()) return null;
      const secret = credential.reused ? cached?.secret : credential.api_key;
      if (!secret || (credential.reused && cached?.id !== credential.id))
        throw new Error("Could not prepare a Try key. Try again.");
      const prepared = {
        id: credential.id,
        secret,
        appName: credential.app_name,
      };
      setKey(prepared);
      const preparedCatalog = await loadCatalog(secret);
      return current() ? { ...prepared, catalog: preparedCatalog } : null;
    } catch (error) {
      if (current()) setKeyError(
        error instanceof Error
          ? error.message
          : "Could not prepare a Try key. Try again.",
      );
      return null;
    } finally {
      if (current()) setKeyBusy(false);
    }
  }

  async function revokeTryKey() {
    if (!key) return;
    setKeyBusy(true);
    setKeyError(null);
    try {
      await accountApi.revokeKey(key.id);
      forgetStoredTryKey();
      setKey(null);
    } catch (error) {
      setKeyError(
        error instanceof Error
          ? error.message
          : "Could not revoke the Try key. Try again.",
      );
    } finally {
      setKeyBusy(false);
    }
  }

  async function startRecording() {
    // One permission request at a time: a second click while the prompt is
    // open would acquire a second stream and recorder.
    if (acquiringMicrophone.current) return;
    acquiringMicrophone.current = true;
    setRecordingError(null);
    let mediaStream: MediaStream | null = null;
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: true,
      });
      if (!mounted.current || activeTabRef.current !== "transcribe") {
        mediaStream.getTracks().forEach((track) => track.stop());
        return;
      }
      stream.current = mediaStream;
      const acquiredStream = mediaStream;
      const mimeType = ["audio/webm", "audio/mp4", "audio/ogg"].find(
        (type) => MediaRecorder.isTypeSupported?.(type),
      );
      const mediaRecorder = new MediaRecorder(
        mediaStream,
        mimeType ? { mimeType } : undefined,
      );
      chunks.current = [];
      mediaRecorder.ondataavailable = (event) => {
        if (event.data.size) chunks.current.push(event.data);
      };
      mediaRecorder.onstop = () => {
        acquiredStream.getTracks().forEach((track) => track.stop());
        stream.current = null;
        const type = mediaRecorder.mimeType || chunks.current[0]?.type || mimeType || "";
        const extension = type.split(";")[0] === "audio/mp4"
          ? "m4a"
          : type.split(";")[0] === "audio/ogg" ? "ogg"
          : type.split(";")[0] === "audio/webm" ? "webm" : "bin";
        const blob = new Blob(chunks.current, { type });
        setFile(new File([blob], `recording.${extension}`, { type }));
        setRecording(false);
      };
      recorder.current = mediaRecorder;
      mediaRecorder.start();
      setRecording(true);
    } catch {
      mediaStream?.getTracks().forEach((track) => track.stop());
      stream.current = null;
      if (mounted.current && activeTabRef.current === "transcribe")
        setRecordingError(
          "Recording is not available in this browser. Check microphone access and try again.",
        );
    } finally {
      acquiringMicrophone.current = false;
    }
  }

  function stopRecording() {
    if (recorder.current?.state === "recording") recorder.current.stop();
  }

  function nextModelForCatalog(
    grouped: CatalogGroups,
    sourceModel: Record<TryTab, string> = model,
  ) {
    const next = { ...sourceModel };
    // The list decides whether the link's word is a kind, so it is read from this list and not from the one on screen.
    const filter = filterFor(kindIn(requestedCapabilityKey, grouped.workflow));
    const workflows = (grouped.workflow ?? []).filter((option) => !filter || workflowMakes(option, filter));
    // A link that names a kind of work and a model picks that workflow
    // when it is one of them; any other name is not a workflow.
    const linkedWorkflow =
      filter && requestedModel
        ? workflows.find(
            (option) => option.workflow && isNamed(option.workflow, requestedModel),
          )
        : undefined;
    if (linkedWorkflow && !workflows.some((option) => option.id === next.workflow))
      next.workflow = linkedWorkflow.id;
    for (const tab of TAB_ITEMS) {
      const options =
        tab.value === "workflow" ? workflows : (grouped[tab.value] ?? []);
      next[tab.value] = selectedOrDefaultModel(
        next[tab.value],
        options,
        explicitModelTabs.current.has(tab.value),
        tab.value === "chat" ? chatDefaultChoice : recommendedChoice,
      );
    }
    // A request that is sent again names its workflow as an app may: by its short id or an alias.
    const named = requestedWorkflow
      ? grouped.workflow?.find(({ workflow }) => workflow && isNamed(workflow, requestedWorkflow))
      : undefined;
    if (named) {
      next.workflow = named.id;
    } else if (
      requestedWorkflow &&
      (sourceModel.workflow === "" || sourceModel.workflow === requestedWorkflow)
    ) {
      // The link names a workflow this list lacks: the select is left empty for the person to choose.
      next.workflow = "";
    }
    return next;
  }

  async function loadCatalog(secret?: string): Promise<CatalogGroups | null> {
    await Promise.all([
      loadCatalogSection("models", secret),
      loadCatalogSection("workflows"),
    ]);
    return mounted.current ? catalogRef.current : null;
  }

  /** True when this section's list loaded (even empty). */
  async function loadCatalogSection(
    section: CatalogSection,
    secret?: string,
  ): Promise<boolean> {
    catalogRequests.current[section]?.abort();
    const controller = new AbortController();
    catalogRequests.current[section] = controller;
    const current = () =>
      mounted.current &&
      !controller.signal.aborted &&
      catalogRequests.current[section] === controller;
    setCatalogState((states) => ({ ...states, [section]: "loading" }));
    try {
      const read = () => networkFetch(
        section === "models" ? "/me/api/models/catalog?for=try" : "/me/api/workflows",
        {
          credentials: "same-origin",
          signal: controller.signal,
        },
      );
      // A dropped connection is asked for once more before the page says that it couldn’t load.
      const response = await read().catch((failure) => {
        if (controller.signal.aborted) throw failure;
        return read();
      });
      let grouped: CatalogGroups;
      let unknownCount = 0;
      if (section === "workflows") {
        if (!response.ok) throw new Error("Workflow catalog unavailable");
        const all = groupWorkflows(await response.json());
        grouped = {
          workflow: all.filter((option) => !makesAModelFromAPicture(option.workflow)),
          mesh: photoTo3dOrder(all.filter((option) => makesAModelFromAPicture(option.workflow))),
        };
      } else if (response.ok) {
        const payload = await response.json();
        grouped = groupCatalog(payload);
        if (current()) setJobOffers(Array.isArray(payload?.jobs) ? payload.jobs : []);
      } else if (secret) {
        const fallback = await networkFetch("/openai/v1/models", {
          headers: { authorization: `Bearer ${secret}` },
          signal: controller.signal,
        });
        if (!fallback.ok) throw new Error("Model catalog unavailable");
        const payload: unknown = await fallback.json();
        if (!payload || typeof payload !== "object" ||
            !Array.isArray((payload as { data?: unknown }).data))
          throw new Error("Invalid fallback model catalog: expected a data array");
        const rows = (payload as { data: unknown[] }).data;
        grouped = groupCatalog({ aliases: [], models: rows });
        unknownCount = rows.filter((row) => {
          if (!row || typeof row !== "object") return false;
          const record = row as Record<string, unknown>;
          return Boolean(stringValue(record.id) && !capabilitiesFor(record).length);
        }).length;
      } else {
        throw new Error("Model catalog unavailable");
      }
      if (!current()) return false;
      if (section === "workflows") setWorkflowsAsked(true);
      const merged =
        section === "workflows"
          ? { ...catalogRef.current, workflow: grouped.workflow, mesh: grouped.mesh }
          : { ...grouped, workflow: catalogRef.current.workflow, mesh: catalogRef.current.mesh };
      catalogRef.current = merged;
      setCatalog(merged);
      if (section === "models") setUnknownModelCount(unknownCount);
      setModel((selected) => nextModelForCatalog(merged, selected));
      const hasOptions = Object.values(grouped).some(
        (options) => options?.length,
      );
      setCatalogState((states) => ({
        ...states,
        [section]: hasOptions ? "ready" : "empty",
      }));
      return true;
    } catch {
      if (current()) {
        if (section === "workflows") setWorkflowsAsked(true);
        setCatalogState((states) => ({ ...states, [section]: "error" }));
      }
      return false;
    }
  }

  function buildRequest(
    tab: TryTab,
    selectedModel: Record<TryTab, string> = model,
    selectedCatalog: CatalogGroups = catalog,
    requestWorkflow: WorkflowOption | undefined = selectedWorkflow,
  ): RequestInfo {
    if (tab === "chat") {
      return {
        path: "/chat/completions",
        body: {
          model: selectedModel.chat,
          messages: [{ role: "user", content: prompt.chat }],
        },
      };
    }
    if (tab === "image") {
      return {
        path: "/images/generations",
        body: {
          model: selectedModel.image,
          prompt: prompt.image,
          size: "1024x1024",
        },
      };
    }
    if (tab === "speech") {
      const voice = selectedVoice(selectedCatalog.speech?.find((option) => option.id === selectedModel.speech)?.speechVoices, voicesByModel[selectedModel.speech]);
      return {
        path: "/audio/speech",
        body: { model: selectedModel.speech, ...(voice ? { voice } : {}), input: prompt.speech },
      };
    }
    if (tab === "transcribe") {
      return {
        path: "/audio/transcriptions",
        body: { model: selectedModel.transcribe },
        multipart: true,
      };
    }
    if (tab === "decide") {
      return {
        path: "/v1/systemone",
        body: {
          model: selectedModel.decide,
          state: decisionState,
          questions: {
            route: {
              type: "choice",
              instructions: prompt.decide,
              criteria: Object.fromEntries(
                parsedOptions.map((option) => [option, option]),
              ),
            },
          },
        },
      };
    }
    if (tab === "workflow") {
      const route = requestWorkflow?.example_request?.path;
      if (!route) {
        throw new Error(
          "This workflow does not include a runnable example request yet.",
        );
      }
      const multipart = requestIsMultipart(requestWorkflow);
      const values = parseWorkflowInputs(
        prompt.workflow || "{}",
        requestWorkflow.inputs,
        requestWorkflow.inputMapping,
      );
      const body = multipart ? {} : values;
      const formBody = multipart ? values : {};
      if (multipart) {
        for (const input of requestWorkflow.inputs) {
          const mapping = requestWorkflow.inputMapping?.[input.name];
          if (
            mapping?.in !== "file+extension" ||
            !mapping.field ||
            !workflowFiles[input.name]
          )
            continue;
          const wasString = typeof formBody.extensions === "string";
          const extensions = wasString
            ? JSON.parse(formBody.extensions as string)
            : { ...((formBody.extensions as Record<string, unknown>) ?? {}) };
          extensions["com.azizam.workflow"] = {
            ...extensions["com.azizam.workflow"],
            [mapping.field]: { multipart_field: mapping.field },
          };
          formBody.extensions = wasString
            ? JSON.stringify(extensions)
            : extensions;
        }
      }

      if (
        !multipart &&
        body.model === undefined &&
        body.request === undefined
      ) {
        body.model = requestWorkflow.short_id ?? requestWorkflow.id;
      }
      return {
        path: route,
        body,
        form: formBody,
        files: workflowFileSpecs(requestWorkflow).map((file) => ({
          ...file,
          examplePath: workflowFiles[file.inputName]?.name ?? file.examplePath,
          type: workflowFiles[file.inputName]?.type || file.type,
          selected: Boolean(workflowFiles[file.inputName]),
        })),
        multipart,
      };
    }
    return {
      path: "/embeddings",
      body: { model: selectedModel.embed, input: prompt.embed },
    };
  }

  /** What a tab needs written before Run sends anything, or null when it has it. */
  function missingWordsMessage(tab: TryTab): string | null {
    if (tab === "decide") {
      if (!prompt.decide.trim()) return EMPTY_PROMPT_MESSAGE.decide ?? null;
      return parsedOptions.length ? null : "Add at least one option before running it.";
    }
    const message = EMPTY_PROMPT_MESSAGE[tab];
    return message && !prompt[tab].trim() ? message : null;
  }

  async function run(tab: TryTab, event: FormEvent) {
    event.preventDefault();
    // Checked before a key is prepared, so an empty box never mints one.
    const missing = missingWordsMessage(tab);
    if (missing) {
      setErrors((current) => ({ ...current, [tab]: { message: missing } }));
      return;
    }
    // A sign-out or unmount (both advance keyGeneration) ends the identity
    // this run started under.
    const runGeneration = keyGeneration.current;
    const runId = (runIds.current[tab] ?? 0) + 1;
    runIds.current[tab] = runId;
    const superseded = () => !mounted.current ||
      runGeneration !== keyGeneration.current || runIds.current[tab] !== runId;
    if (tab === "workflow" && workflowAvailability?.runnable === false) return;
    if (tab === "workflow" && selectedWorkflow?.example_request?.path) {
      // Nothing doomed goes to the gateway: say what is missing, on the field.
      const problems = workflowInputProblems(
        prompt.workflow,
        selectedWorkflow.inputs,
        selectedWorkflow.inputMapping,
        workflowOutputKind,
        workflowFiles,
      );
      const first = selectedWorkflow.inputs.find(
        (input) => problems[input.name],
      );
      setWorkflowChecked(true);
      if (first) {
        setErrors((current) => ({
          ...current,
          workflow: isFileInput(first, selectedWorkflow.inputMapping)
            ? { message: missingMediaCopy(first) }
            : undefined,
        }));
        window.requestAnimationFrame(() =>
          document.getElementById(`workflow-input-${first.name}`)?.focus(),
        );
        return;
      }
    }
    let runKey = key;
    let preparedCatalog: CatalogGroups | null = null;
    if (!runKey?.secret) {
      const prepared = await prepareKey();
      runKey = prepared;
      preparedCatalog = prepared?.catalog ?? null;
      if (!runKey?.secret) return;
    }
    if (superseded()) return;
    const runCatalog = preparedCatalog ?? catalog;
    const runWorkflow = runCatalog.workflow?.find(
      (option) => option.id === model.workflow,
    )?.workflow;
    if (tab === "workflow" && (!runWorkflow ||
      !workflowAvailabilityView(runWorkflow.availability, {
        owner, engineBinding: runWorkflow.engine_binding,
      }).runnable || !runWorkflow.example_request?.path)) {
      setErrors((current) => ({
        ...current,
        workflow: { message: runWorkflow
          ? workflowAvailabilityView(runWorkflow.availability, {
              owner, engineBinding: runWorkflow.engine_binding,
            }).text || "This workflow does not include a runnable example request yet."
          : "This workflow is no longer available." },
      }));
      return;
    }
    const selectedModel = preparedCatalog
      ? nextModelForCatalog(preparedCatalog, model)
      : model;
    if (!selectedModel[tab]) {
      setErrors((current) => ({
        ...current,
        [tab]: { message: "Choose a model first." },
      }));
      return;
    }
    setRunning(tab);
    setBaseWords((current) => ({ ...current, [tab]: wordsNow(tab) }));
    if (tab === "workflow" && runWorkflow) {
      setLastRunFiles((current) => ({ ...current, [runWorkflow.id]: workflowFiles }));
    }
    setErrors((current) => ({ ...current, [tab]: undefined }));
    try {
      const built = buildRequest(tab, selectedModel, runCatalog, runWorkflow);
      // Preserve the promise shown when Run was pressed, even if a refresh
      // finds that another tab has since enabled memory.
      let refreshedState = keepState;
      if (personViewer && MEMORY_TABS.has(tab)) {
        try {
          const latest = await accountApi.promptMemory();
          setPromptMemory(latest.prompt_memory);
          refreshedState = tryKeepState(latest.prompt_memory);
        } catch {
          setPromptMemory(null);
          refreshedState = "unknown";
        }
        if (superseded()) return;
      }
      if (
        personViewer &&
        MEMORY_TABS.has(tab) &&
        (refreshedState === "unknown" ||
          ((keepState === "member-off" || keepState === "household-off") &&
            refreshedState === "choice"))
      ) {
        // Keep the current run's privacy promise visible after a refresh.
        setForget(true);
      }
      // A prompt the member or the household turned off still goes with forget on the tabs that keep prompts,
      // as before: the request text is what the prompt is, so History must not keep it either. The keep-history
      // switch is the same control on every tab.
      const promptsOff =
        MEMORY_TABS.has(tab) &&
        (keepState === "member-off" ||
          keepState === "household-off" ||
          refreshedState === "member-off" ||
          refreshedState === "household-off" ||
          (personViewer && refreshedState === "unknown"));
      // Prompt keeping off sends forget as well, so History keeps nothing of the typed request either. The names of
      // the two settings and of "forget" are to be reworked (REQUEST_RETENTION.md section 17, slice 5b1, open point 1).
      const forgetRun = forget || promptsOff;
      const request: RequestInfo = forgetRun
        ? built.multipart
          ? { ...built, form: withForget(built.form ?? {}) }
          : {
              ...built,
              body: withForget((built.body ?? {}) as Record<string, unknown>),
            }
        : built;
      const promptNotSaved = forgetRun;
      let result: Awaited<ReturnType<typeof publicRequest>> & {
        requestId?: string;
      };
      if (tab === "image") {
        const finished = await runImageAsJob(request, runKey.secret, (jobId) => {
          rememberRun(jobId, { tab, model: selectedModel.image, prompt: prompt.image, forgotten: forgetRun });
          retryAccepted(tab);
        });
        if (!finished) return;
        result = finished;
      } else if (request.multipart) {
        const form = new FormData();
        if (tab === "workflow") {
          for (const fileSpec of request.files ?? []) {
            const field = fileSpec.field;
            const selectedFile = workflowFiles[fileSpec.inputName];
            if (!selectedFile && fileSpec.required !== false) {
              throw new Error(missingMediaCopy(runWorkflow?.inputs.find((input) => input.name === fileSpec.inputName)));
            }
            if (selectedFile) {
              form.append(field, selectedFile);
            }
          }
          const fileFields = new Set(
            (request.files ?? []).map((file) => file.field),
          );
          for (const [name, value] of Object.entries(request.form ?? {})) {
            if (fileFields.has(name) || value === undefined || value === null)
              continue;
            if (typeof value === "object") {
              form.set(name, JSON.stringify(value));
            } else {
              form.set(name, String(value));
            }
          }
        } else {
          if (!file) {
            throw new Error("Choose an audio file or record one first.");
          }
          form.set("model", selectedModel.transcribe);
          form.set("file", file);
          if (forgetRun)
            form.set("extensions", JSON.stringify({ [FORGET_EXTENSION]: { mode: "forget" } }));
        }
        result = await publicRequest(request.path, runKey.secret, {
          method: "POST",
          body: form,
        });
      } else {
        const kept = tab === "workflow" ? keptRequest(request.path, request.body) : null;
        const init = {
          method: "POST",
          headers: { "content-type": "application/json", ...(kept ? { "idempotency-key": newIdempotencyKey() } : {}) },
          body: JSON.stringify(kept ? kept.body : request.body),
        };
        const send = () => publicRequest(kept?.path ?? request.path, runKey.secret, init);
        result = await (kept ? sendKept(send, isNetworkFailure) : send());
      }
      if (tab === "workflow") retryAccepted(tab, runWorkflow?.id);
      if (superseded()) return;
      const lookup = receiptLookup(result.response, result.payload, result.requestId);
      if (superseded()) return;
      const accepted = tab === "workflow" ? workflowJob(result.payload) : null;
      if (accepted)
        rememberRun(accepted.id, { tab: "workflow", model: selectedModel.workflow, kind: runWorkflow?.capability, prompt: prompt.workflow, forgotten: forgetRun });
      const oldUrls = [
        results[tab]?.audioUrl,
        ...(results[tab]?.media?.map((item) => item.url) ?? []),
      ].filter((url): url is string => Boolean(url?.startsWith("blob:")));
      oldUrls.forEach((url) => URL.revokeObjectURL(url));
      objectUrls.current = objectUrls.current.filter(
        (url) => !oldUrls.includes(url),
      );
      setResults((current) => ({
        ...current,
        [tab]: {
          ...formatResult(
            tab,
            result.payload,
            result.elapsedMs,
            costFrom(
              result.payload,
              result.response,
              preparedCatalog?.[tab]?.find(
                (option) => option.id === selectedModel[tab],
              )?.locality ??
                catalog[tab]?.find((option) => option.id === selectedModel[tab])
                  ?.locality,
            ),
            null,
            request,
          ),
          receiptLookup: lookup,
          imageModel: tab === "image"
            ? runCatalog.image?.find((option) => option.id === selectedModel.image)?.label ?? selectedModel.image
            : undefined,
          checkingReceipt: true,
          runId,
          promptNotSaved,
          historyOff: forget,
        },
      }));
      // The answer is on screen before its receipt is looked up; the lookup gives up after ten seconds.
      lookUpReceipt(tab, lookup, (checked) => {
        if (superseded()) return;
        setResults((current) => current[tab]?.runId === runId
          ? { ...current, [tab]: { ...current[tab]!, ...checked,
              receiptLookup: checked.receiptLookup, checkingReceipt: false } }
          : current);
      });
    } catch (error) {
      if (superseded()) return;
      const told =
        error instanceof StillMakingError
          ? { heading: "Your picture was accepted", message: error.reason ? `${error.reason} Look for the result in your Library.` : MUCH_LONGER, library: true, lost: true }
          : error instanceof LostRequestError || isNetworkFailure(error)
            ? { ...lostCopy(tab), lost: true }
            : { ...runFailure(tab, error), ...(error instanceof JobFailedError ? { jobId: error.jobId } : {}) };
      setErrors((current) => ({
        ...current,
        [tab]: {
          ...told,
          ...(error instanceof PublicRequestError
            ? {
                layer: error.layer,
                receiptId: receiptFrom(error.response, error.payload),
                technical: [
                  `HTTP ${error.status} · ${error.elapsedMs} ms`,
                  error.payload instanceof Blob
                    ? `${error.payload.type || "file"} · ${error.payload.size} bytes`
                    : JSON.stringify(error.payload, null, 2),
                ].join("\n"),
              }
            : {}),
        },
      }));
    } finally {
      setRunning(null);
    }
  }

  /**
   * A picture can outlast the page: the phone browser drops a long fetch when
   * the person switches apps. So it runs as a media job that is polled, and
   * polling resumes the moment the page is shown again. Returns null when
   * the page went away.
   */
  async function runImageAsJob(request: RequestInfo, secret: string, accepted: (jobId: string) => void) {
    const idempotencyKey = newIdempotencyKey();
    const startedAt = Date.now();
    const clock = performance.now();
    const wake: { fn: (() => void) | null } = { fn: null };
    const onShown = () => {
      if (document.visibilityState !== "hidden") wake.fn?.();
    };
    document.addEventListener("visibilitychange", onShown);
    window.addEventListener("online", onShown);
    window.addEventListener("pageshow", onShown);
    try {
      const outcome = await runImageJob({
        submit: async () => {
          const response = await publicRequest(IMAGE_JOB_PATH, secret, {
            method: "POST",
            headers: {
              "content-type": "application/json",
              "idempotency-key": idempotencyKey,
            },
            body: JSON.stringify(request.body),
          });
          const job = workflowJob(response.payload);
          if (!job) {
            throw new Error("The gateway did not start a picture job.");
          }
          setPictureAccepted(true);
          accepted(job.id);
          return { id: job.id, status: job.status, requestId: job.requestId };
        },
        poll: async (id) => {
          const response = await publicRequest(
            `/gateway/v1/media/jobs/${encodeURIComponent(id)}`,
            secret,
            { method: "GET" },
          );
          const job = workflowJob(response.payload);
          if (!job) throw new Error("The gateway did not return a job status.");
          return {
            status: job.status,
            error: job.error,
            requestId: job.requestId,
          };
        },
        content: (id) =>
          publicRequest(
            `/gateway/v1/media/jobs/${encodeURIComponent(id)}/content`,
            secret,
            { method: "GET" },
          ),
        wait: (ms) =>
          new Promise<void>((resolve) => {
            const finish = () => {
              window.clearTimeout(timer);
              wake.fn = null;
              resolve();
            };
            const timer = window.setTimeout(finish, ms);
            wake.fn = finish;
          }),
        isNetworkFailure,
        temporaryAnswer: acceptedJobAnswer,
        now: () => Date.now(),
        // A picture stops when the page unmounts or the session ends (the Try key ends with it).
        stopped: () => !mounted.current || sessionIsClosed(),
      });
      if (outcome.kind === "stopped") return null;
      if (outcome.kind === "failed") throw await pictureFailure(outcome.jobId, outcome.message);
      if (outcome.kind === "slow") throw new StillMakingError(outcome.reason);
      if (outcome.kind === "lost") {
        const assetId = await recentCreation(
          (request.body as { prompt?: unknown }).prompt,
          startedAt,
          outcome.jobId,
        );
        if (!assetId) throw new LostRequestError("image", outcome.jobId);
        const downloadUrl = await pictureDownloadUrl(assetId);
        if (!downloadUrl) throw new LostRequestError("image", outcome.jobId);
        return {
          response: new Response(null),
          payload: { data: [{ url: downloadUrl }] } as unknown,
          elapsedMs: Math.round(performance.now() - clock),
        };
      }
      return {
        ...outcome.content,
        elapsedMs: Math.round(performance.now() - clock),
        requestId: outcome.requestId,
      };
    } finally {
      setPictureAccepted(false);
      document.removeEventListener("visibilitychange", onShown);
      window.removeEventListener("online", onShown);
      window.removeEventListener("pageshow", onShown);
    }
  }

  /**
   * Looks up a tab's receipt in the background, then hands the answer to
   * `apply`. A newer lookup for the same tab cancels this one, and leaving
   * Try cancels it too, so a late answer never overwrites a newer one.
   */
  function lookUpReceipt(
    tab: TryTab,
    lookup: ReceiptLookup,
    apply: (checked: ReceiptCheck) => void,
  ) {
    receiptChecks.current[tab]?.abort();
    const controller = new AbortController();
    receiptChecks.current[tab] = controller;
    void timedReceipt(lookup, controller).then((checked) => {
      if (!mounted.current || receiptChecks.current[tab] !== controller) return;
      delete receiptChecks.current[tab];
      apply(checked);
    });
  }

  /** Checks a result's receipt again after the check itself failed. */
  function recheckReceipt(tab: TryTab) {
    const lookup = results[tab]?.receiptLookup;
    if (!lookup) return;
    const update = (patch: Partial<Result>) =>
      setResults((current) => {
        const result = current[tab];
        return result?.receiptLookup === lookup
          ? { ...current, [tab]: { ...result, ...patch } }
          : current;
      });
    update({ checkingReceipt: true });
    lookUpReceipt(tab, lookup, (receipt) =>
      update({
        checkingReceipt: false,
        receiptId: receipt.receiptId,
        ...(receipt.receiptLookup ? {} : { receiptLookup: undefined }),
      }),
    );
  }

  function editFailedRun(tab: TryTab) {
    const form = formRefs.current[tab];
    if (!form) return;
    form.scrollIntoView?.({ block: "start", behavior: "smooth" });
    const target =
      form.querySelector<HTMLElement>('[aria-invalid="true"]') ??
      form.querySelector<HTMLElement>(
        "textarea:not([disabled]), input:not([type=file]):not([type=hidden]):not([disabled])",
      ) ??
      form.querySelector<HTMLElement>('button[type="submit"]');
    target?.focus({ preventScroll: true });
  }

  /** The person sends a job that failed on this page once more, as "Try again" on Home does. */
  function sendsAgain(tab: TryTab, jobId: string | undefined, workflowId?: string) {
    if (jobId) retried.current = { jobId, tab, workflowId };
  }

  function sendsWorkflowAgain() {
    const { job, making } = results.workflow ?? {};
    sendsAgain("workflow", job && personJobId(job.id), making?.workflowId);
  }

  /** The gateway took the request on. If it sends a failed one again, that failure is dealt with, on every device. */
  function retryAccepted(tab: TryTab, workflowId?: string) {
    const again = retried.current;
    if (!viewer.id || again?.tab !== tab || again.workflowId !== workflowId) return;
    retried.current = null;
    void putRetriedAway(queryClient, viewer.id, again.jobId);
  }

  /** What was sent, so Home and the Library can show its words and send it again. */
  function rememberRun(jobId: string, run: { tab: "image" | "workflow"; model: string; kind?: string; prompt: string; forgotten: boolean }) {
    if (!viewer.id) return;
    const { tab, model: ran, forgotten } = run;
    const values = tab === "workflow" ? (JSON.parse(run.prompt) as Record<string, unknown>) : undefined;
    const words = values ? [values.prompt, values.lyrics].find((text) => typeof text === "string" && text.trim()) : run.prompt;
    rememberSent(
      viewer.id,
      {
        jobId: personJobId(jobId),
        tab,
        model: ran,
        ...(run.kind ? { kind: run.kind } : {}),
        prompt: typeof words === "string" ? words : "",
        ...(values ? { values } : {}),
        ...(forgotten ? { forgotten: true } : {}),
      },
      tab === "workflow" ? workflowFiles : {},
    );
  }

  /** The job behind the workflow result has ended: load what it made, and look its receipt up. */
  async function settleWorkflowJob(ended: LongJob, done: boolean) {
    const previous = results.workflow;
    if (!previous?.job) return;
    const stillShown = () => mounted.current && shownWorkflowRun.current === previous.runId;
    const update = (patch: Partial<Result>) =>
      setResults((current) => current.workflow?.runId === previous.runId
        ? { ...current, workflow: { ...current.workflow!, ...patch } }
        : current);
    if (done) {
      try {
        if (!key?.secret) throw new Error("There is no key to load it with.");
        const { payload } = await publicRequest(previous.job.contentPath, key.secret, { method: "GET" });
        if (!stillShown()) return;
        update({
          jobLoaded: true,
          media: workflowOutputMedia(payload),
          technical:
            payload instanceof Blob
              ? `${payload.type ? `${payload.type} · ` : ""}${payload.size} bytes`
              : JSON.stringify(payload, null, 2),
        });
      } catch {
        if (!stillShown()) return;
        update({ jobNotLoaded: true });
      }
    }
    const requestId = previous.receiptId ?? ended.request_id ?? previous.job.requestId;
    const lookup: ReceiptLookup = { requestId: requestId ?? null, assetIds: [] };
    // The output is on screen before its receipt is looked up, as for a run.
    update({ receiptLookup: lookup, checkingReceipt: true });
    lookUpReceipt("workflow", lookup, (checked) =>
      update({ ...checked, receiptLookup: checked.receiptLookup, checkingReceipt: false }));
  }

  /** The same words and pictures once more. They are still in the form of the workflow that ran. */
  function runWorkflowAgain() {
    sendsWorkflowAgain();
    const ran = results.workflow?.making?.workflowId;
    if (ran && ran !== selectedWorkflow?.id) {
      setModel((current) => ({ ...current, workflow: ran }));
      editFailedRun("workflow");
      return;
    }
    formRefs.current.workflow?.requestSubmit();
  }

  function workflowOutputMedia(payload: unknown): WorkflowMedia[] {
    if (payload instanceof Blob) {
      const url = URL.createObjectURL(payload);
      objectUrls.current.push(url);
      const kind = payload.type.startsWith("image/")
        ? "image"
        : payload.type.startsWith("audio/")
          ? "audio"
          : payload.type.startsWith("video/")
            ? "video"
            : "file";
      return [{ kind, url, label: "Workflow output", mediaType: payload.type }];
    }
    const kind =
      selectedWorkflow?.outputs?.[0]?.kind ??
      selectedWorkflow?.outputs?.[0]?.type;
    return mediaFrom(payload, kind);
  }

  function formatResult(
    tab: TryTab,
    payload: unknown,
    elapsedMs: number,
    cost: string | undefined,
    receiptId: string | null,
    request: RequestInfo,
  ): Result {
    const common = { elapsedMs, cost, receiptId, request };
    const raw =
      payload instanceof Blob
        ? `${payload.type ? `${payload.type} · ` : ""}${payload.size} bytes`
        : JSON.stringify(payload, null, 2);
    // A success with nothing in it says what is missing; the raw answer
    // stays under Technical details (PF-007).
    const nothing = (title: string, missing: string): Result => ({
      title,
      body: "",
      missing,
      technical: raw,
      ...common,
    });
    if (tab === "chat") {
      const text = textFromChat(payload);
      return text
        ? { title: "Chat result", body: text, copyAnswer: true,
            answerNote: (() => {
              const reason = (payload as { choices?: Array<{ finish_reason?: string }> })?.choices?.[0]?.finish_reason;
              return reason === "length"
                ? "This answer stopped early because it reached its length limit."
                : reason === "content_filter"
                  ? "This answer was cut short by a content filter." : undefined;
            })(), ...common }
        : nothing("Chat result", "reply");
    }
    if (tab === "image") {
      const imageUrl = imageFrom(payload);
      return imageUrl
        ? { title: "Image result", body: "Image generated.", imageUrl, ...common }
        : nothing("Image result", "picture");
    }
    if (tab === "speech") {
      if (!(payload instanceof Blob) || !payload.size)
        return nothing("Voice result", "audio");
      const audioUrl = URL.createObjectURL(payload);
      objectUrls.current.push(audioUrl);
      return { title: "Voice result", body: "Audio generated.", audioUrl, ...common };
    }
    if (tab === "transcribe") {
      const text = (payload as { text?: unknown } | null)?.text;
      return typeof text === "string" && text.trim()
        ? { title: "Transcription result", body: text, copyAnswer: true, ...common }
        : nothing("Transcription result", "transcript");
    }
    if (tab === "decide") {
      return {
        title: "Decision result",
        body: "",
        probabilities: decisionRows(payload, parsedOptions),
        technical: raw,
        ...common,
      };
    }
    if (tab === "workflow") {
      const media = workflowOutputMedia(payload);
      const job =
        workflowJob(payload, selectedWorkflow?.jobRoutes) ?? undefined;
      const kind = selectedWorkflow?.capability ?? "";
      const noun = madeNoun(kind, outputKindOf(selectedWorkflow?.outputs), media[0]?.kind);
      return {
        title: job || media.length ? `Your ${noun}` : "Workflow result",
        making: {
          workflowId: selectedWorkflow?.id, noun, kind, typicalSeconds: selectedWorkflow?.typicalSeconds,
        },
        body: media.length
            ? `${media.length} output${media.length === 1 ? "" : "s"} returned.`
            : job
              ? "Your request was accepted."
              : "Finished, but there is nothing to show.",
        media,
        job,
        technical: raw,
        ...common,
      };
    }
    return summarizeEmbedding(payload)
      ? { title: "Embedding", body: "", embedding: payload, ...common }
      : nothing("Embedding", "numbers");
  }

  return (
    <div className="space-y-8">
      <PageHeader title="Try" />

      <section className="text-muted-foreground text-sm">
        {keyError && (
          <div className="mb-3">
            <ErrorState
              message={keyError}
              onRetry={() => void (key ? revokeTryKey() : prepareKey())}
            />
          </div>
        )}
        {!key ? (
          <div className="flex flex-wrap items-center gap-3">
            {keyBusy && (
              <span
                aria-busy="true"
                role="status"
                className="inline-flex items-center gap-2"
              >
                <Loader2 aria-hidden="true" className="size-4 animate-spin" />
                Getting Try ready…
              </span>
            )}
          </div>
        ) : (
          // Try manages its key; how it works is a detail (PF-011). The
          // gateway ends the key with the sign-in session
          // (ensure_try_session_key), so "ends when you sign out" holds.
          <details>
            <summary className="inline-flex min-h-11 cursor-pointer items-center">
              Key details
            </summary>
            <p>
              Try runs with its own key, which ends when you sign out.{" "}
              <button
                type="button"
                className="text-foreground min-h-11 underline underline-offset-4 disabled:opacity-50"
                onClick={() => void revokeTryKey()}
                disabled={keyBusy}
              >
                Remove this key
              </button>
            </p>
          </details>
        )}
      </section>

      {linkedKind?.untryable && !kindCleared ? (
        <p role="status" className="text-muted-foreground text-sm">
          Try can’t run {linkedKind.noun}. Choose another task.
        </p>
      ) : null}
      {(requestedTab === "mesh" || requestedMeshWorkflow) && !meshShown &&
      (catalogState.workflows === "ready" || catalogState.workflows === "empty") ? (
        <p role="status" className="text-muted-foreground text-sm">
          {owner ? (
            <>
              Photo to 3D is not running right now.{" "}
              <Link prefetch={false} className="text-foreground underline underline-offset-4" href="/engines/">
                Check it in Engines
              </Link>
              .
            </>
          ) : (
            "No 3D models are available to you right now. Ask the owner about 3D models."
          )}
        </p>
      ) : null}

      {handoffNotice && displayedTab === requestedTab ? (
        <p role="status" className="text-muted-foreground text-sm">{handoffNotice}</p>
      ) : null}

      <Tabs value={displayedTab} onValueChange={(value) => chooseTab(value as TryTab)}>
        {/* A phone has no room for seven task names in a row, and a strip
            that scrolls hides the ones past the edge. A select lists them
            all (P4); wider screens keep the tabs. */}
        <label className="block space-y-2 sm:hidden">
          <span className="text-sm font-medium">Task</span>
          <select
            className="border-input bg-card rounded-control min-h-11 w-full border px-3 text-base"
            value={displayedTab}
            onChange={(event) => chooseTab(event.target.value as TryTab)}
          >
            {shownTabs.map((tab) => (
              <option key={tab.value} value={tab.value}>
                {tab.label}
              </option>
            ))}
          </select>
        </label>
        <div
          className="overflow-x-auto pb-1 max-sm:hidden"
          role="region"
          tabIndex={0}
          aria-label="Try capability tabs"
        >
          <TabsList aria-label="Try capability" className="min-w-max">
            {shownTabs.map((tab) => (
              <TabsTrigger
                key={tab.value}
                value={tab.value}
                // A chip keeps its full label; the strip scrolls instead of
                // squeezing chips into each other.
                className="flex-none shrink-0"
              >
                <tab.icon aria-hidden="true" />
                {tab.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </div>
        {shownTabs.map((tab) => {
          if (tab.value === "mesh") {
            if (!meshWorkflow || !firstMesh) return null;
            // Kept mounted while another tab is open, so a picture in flight is not cancelled by a tab switch.
            return (
              <TabsContent key="mesh" value="mesh" className="mt-4" forceMount>
                <MeshMode
                  busy={meshState === "busy"}
                  active={displayedTab === "mesh"}
                  spec={meshFormSpec(meshWorkflow, firstMesh)}
                  getSecret={async () => (key?.secret ?? (await prepareKey())?.secret ?? null)}
                  initialFile={panelFiles[MESH_FILE_SLOTS[0].inputName] ?? null}
                />
              </TabsContent>
            );
          }
          if (tab.value === "jobs") {
            // Kept mounted too: a chosen file and a finished result stay while another tab is open.
            return (
              <TabsContent key="jobs" value="jobs" className="mt-4" forceMount>
                <JobsMode
                  offers={jobOffers}
                  personId={viewer.id ?? ""}
                  getSecret={async () => (key?.secret ?? (await prepareKey())?.secret ?? null)}
                />
              </TabsContent>
            );
          }
          const currentResult = results[tab.value];
          const currentError = errors[tab.value];
          const section: CatalogSection =
            tab.value === "workflow" ? "workflows" : "models";
          const choices =
            tab.value === "workflow"
              ? workflowChoices
              : (catalog[tab.value] ?? []);
          const unavailableMessage = choices.find((option) => option.id === model[tab.value])?.unavailableMessage;
          const linked = linkedModelTab === tab.value && Boolean(model[tab.value]);
          const listed =
            catalogState[section] === "ready" ||
            catalogState[section] === "empty";
          // Run waits for the list, and needs something on it to run.
          const runBlocked = !listed || (!choices.length && !linked);
          return (
            <TabsContent key={tab.value} value={tab.value} className="mt-4">
              <div className="grid gap-5 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.1fr)]">
                <form
                  noValidate
                  ref={(node) => {
                    formRefs.current[tab.value] = node;
                  }}
                  onSubmit={(event) => void run(tab.value, event)}
                  className="bg-card min-w-0 space-y-4 rounded-xl border p-5"
                >
                  <FormOpened tab={tab.value} onOpened={setOpenedForm} />
                  {/* The selected tab is the heading; repeating it above the
                      form said the same word twice. */}
                  {tab.help && (
                    <p className="text-muted-foreground text-sm">{tab.help}</p>
                  )}
                  <label className="block space-y-2">
                    <span className="text-sm font-medium">
                      {tab.value === "workflow" ? "What to use" : "Model name"}
                    </span>
                    <ModelSelect
                      loading={["idle", "loading"].includes(catalogState[section])}
                      value={model[tab.value]}
                      options={choices}
                      onChange={(value) => {
                        if (tab.value === "workflow" && value !== model.workflow) {
                          homeHandoff.current = null;
                          handoffWorkflowId.current = null;
                          handoffFiles.current = [];
                          setHandoffPending(false);
                          setHandoffNotice(null);
                        }
                        setModel((current) => ({
                          ...current,
                          [tab.value]: value,
                        }));
                      }}
                    />
                  </label>
                  {unavailableMessage ? (
                    <ServiceNotice message={unavailableMessage} />
                  ) : null}
                  {tab.value === activeTab && (
                    <CatalogNotice
                      state={catalogState[section]}
                      unknownModelCount={unknownModelCount}
                      section={section}
                      empty={
                        listed &&
                        !choices.length &&
                        !linked &&
                        !(tab.value === "workflow" && kindFilter)
                          ? EMPTY_NOUN[tab.value]
                          : null
                      }
                      owner={owner}
                      onRetry={() => void retryCatalog(section)}
                    />
                  )}
                  {tab.value === "workflow" && listed && requestedWorkflow &&
                  !model.workflow && !choices.some(({ workflow }) => workflow && isNamed(workflow, requestedWorkflow)) ? (
                    <p role="status" className="text-muted-foreground text-sm">
                      That workflow is not available here.
                    </p>
                  ) : null}
                  {tab.value === "workflow" && kindFilter && listed ? (
                    <KindNotice
                      kind={kindFilter}
                      matches={workflowChoices.length}
                      others={(catalog.workflow?.length ?? 0) > workflowChoices.length}
                      owner={owner}
                      onShowAll={() => setKindCleared(true)}
                    />
                  ) : null}
                  {tab.value === "image" && (
                    <p className="text-muted-foreground text-xs">
                      Editing, upscaling and other tools that start from a
                      picture are under{" "}
                      <button
                        type="button"
                        className="text-foreground underline underline-offset-4"
                        onClick={() => setActiveTab("workflow")}
                      >
                        Videos and more
                      </button>
                      .
                    </p>
                  )}
                  {tab.value === "decide" && (
                    <label className="block space-y-2">
                      <span className="text-sm font-medium">
                        What is happening?
                      </span>
                      <Textarea
                        placeholder={DECIDE_STATE_PLACEHOLDER}
                        value={decisionState}
                        onChange={(event) =>
                          setDecisionState(event.target.value)
                        }
                      />
                    </label>
                  )}
                  {tab.value === "workflow" && selectedWorkflow && (
                    <WorkflowInputs
                      key={selectedWorkflow.id}
                      inputs={selectedWorkflow.inputs}
                      mapping={selectedWorkflow.inputMapping}
                      outputKind={workflowOutputKind}
                      problems={workflowProblems}
                      json={prompt.workflow}
                      onChange={(json) =>
                        setPrompt((current) => ({ ...current, workflow: json }))
                      }
                      files={workflowFiles}
                      onFileChange={(inputName, nextFile) =>
                        setWorkflowFiles((current) => ({
                          ...current,
                          [inputName]: nextFile,
                        }))
                      }
                      technical={owner}
                    />
                  )}
                  {/* The request body is a builder's tool: owners only, folded away. */}
                  {tab.value === "workflow" && owner && (
                    <details className="border-t pt-3">
                      <summary className="min-h-11 cursor-pointer text-sm font-medium">
                        Advanced JSON
                      </summary>
                      <label className="block space-y-2">
                        <span className="text-sm font-medium">Inputs JSON</span>
                        <Textarea
                          value={prompt.workflow}
                          onChange={(event) =>
                            setPrompt((current) => ({
                              ...current,
                              workflow: event.target.value,
                            }))
                          }
                          className="min-h-40 font-mono"
                        />
                        <span className="text-muted-foreground text-xs">
                          This is the native request body. Extra fields are
                          preserved. File inputs are attached separately.
                        </span>
                      </label>
                    </details>
                  )}
                  {tab.value !== "transcribe" && tab.value !== "workflow" && (
                    <div className="space-y-2">
                      <div className="flex min-h-8 items-center justify-between gap-3">
                        <label
                          htmlFor={`${idBase}-prompt-${tab.value}`}
                          className="text-sm font-medium"
                        >
                          {tab.value === "decide" ? "Question" : "Prompt"}
                        </label>
                        {EXAMPLES[tab.value] !== undefined && (
                          <button
                            type="button"
                            className="text-muted-foreground hover:text-foreground text-meta min-h-11 underline underline-offset-4"
                            onClick={() => fillExample(tab.value)}
                          >
                            Try an example
                          </button>
                        )}
                      </div>
                      <Textarea
                        id={`${idBase}-prompt-${tab.value}`}
                        placeholder={PLACEHOLDERS[tab.value]}
                        value={prompt[tab.value]}
                        onChange={(event) =>
                          setPrompt((current) => ({
                            ...current,
                            [tab.value]: event.target.value,
                          }))
                        }
                      />
                    </div>
                  )}
                  {tab.value === "speech" && (
                    <VoicePicker
                      choices={speechChoices}
                      value={voice}
                      loading={["idle", "loading"].includes(catalogState.models)}
                      onChange={(next) => setVoicesByModel((current) => ({ ...current, [model.speech]: next }))}
                    />
                  )}
                  {tab.value === "transcribe" && (
                    <div className="space-y-3">
                      {/* ErrorState retry buttons must not submit this form. */}
                      {recordingError && (
                        <div onClick={(event) => event.preventDefault()}>
                          <ErrorState
                            heading="Could not record audio"
                            message={recordingError}
                            onRetry={() => void startRecording()}
                          />
                        </div>
                      )}
                      <div role="group" aria-labelledby={`${idBase}-transcribe-file-label`} className="space-y-2">
                        <span id={`${idBase}-transcribe-file-label`} className="text-sm font-medium">
                          Audio file
                        </span>
                        <MediaInput
                          id={`${idBase}-transcribe-file`}
                          label="Audio file"
                          kind="audio"
                          file={file}
                          onFileChange={setFile}
                        />
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          type="button"
                          variant="outline"
                          onClick={() => void startRecording()}
                          disabled={recording}
                        >
                          <Mic aria-hidden="true" />
                          Record
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          onClick={stopRecording}
                          disabled={!recording}
                        >
                          <Pause aria-hidden="true" />
                          Stop
                        </Button>
                      </div>
                      {file && !recording && (
                        <p className="text-muted-foreground text-xs">
                          Recording replaces the audio file above.
                        </p>
                      )}
                    </div>
                  )}
                  {tab.value === "decide" && (
                    <label className="block space-y-2">
                      <span className="text-sm font-medium">Options</span>
                      <Textarea
                        placeholder={DECIDE_OPTIONS_PLACEHOLDER}
                        value={options}
                        onChange={(event) => setOptions(event.target.value)}
                        aria-describedby="options-help"
                      />
                      <span
                        id="options-help"
                        className="text-muted-foreground text-xs"
                      >
                        One option per line. All listed options are sent.
                      </span>
                    </label>
                  )}
                  {personViewer ? (
                    <KeepHistoryControl
                      id={`keep-history-${tab.value}`}
                      keepState={keepState}
                      history={historyChoice}
                      onRetry={() => setSettingsRetries((count) => count + 1)}
                      forget={forget}
                      onForget={setForget}
                      owner={owner}
                      memory={MEMORY_TABS.has(tab.value)}
                      made={
                        tab.value === "image"
                          ? "picture"
                          : tab.value === "speech"
                            ? "audio"
                            : workflowOutputKind === "image"
                              ? "picture"
                              : workflowOutputKind === "other"
                                ? "result"
                                : workflowOutputKind
                      }
                    />
                  ) : null}
                  {MEMORY_TABS.has(tab.value) &&
                  personViewer &&
                  tab.value !== "speech" ? (
                    <p className="text-muted-foreground text-meta">
                      If you choose not to keep your words, you’ll need to
                      start again if Azizam restarts.
                    </p>
                  ) : null}
                  {/* Run is the page's one primary action (D1.5b). */}
                  <Button
                    type="submit"
                    disabled={
                      running !== null ||
                      keyBusy ||
                      runBlocked ||
                      (tab.value === "workflow" &&
                        (!workflowAvailability ||
                          !workflowAvailability.runnable))
                    }
                  >
                    {running === tab.value ? (
                      <Loader2 aria-hidden="true" className="animate-spin" />
                    ) : (
                      <Play aria-hidden="true" />
                    )}
                    Run
                  </Button>
                  {tab.value === "workflow" && workflowAvailability?.text && (
                    <p
                      className="text-muted-foreground text-sm"
                      data-testid="workflow-availability-note"
                    >
                      {workflowAvailability.text}
                      {workflowAvailability.fix && (
                        <>
                          {" "}
                          <Link prefetch={false}
                            className="underline underline-offset-4"
                            href={workflowAvailability.fix.href}
                          >
                            {workflowAvailability.fix.action}
                          </Link>
                        </>
                      )}
                    </p>
                  )}
                </form>
                <section
                  className="bg-card min-w-0 rounded-xl border p-5"
                  aria-live="polite"
                >
                  {running === tab.value ? (
                    <div aria-busy="true" className="space-y-3">
                      {tab.value === "image" && (
                        <p
                          role="status"
                          className="text-muted-foreground text-sm"
                        >
                          Making your picture. You can switch apps; it keeps
                          going.
                        </p>
                      )}
                      <Skeleton className="h-6 w-40" />
                      <Skeleton className="h-28 w-full" />
                      <Skeleton className="h-20 w-full" />
                    </div>
                  ) : currentError ? (
                    <div className="space-y-5">
                      {/* A failed run says what failed (it was titled
                          "Couldn't load this"; D1.5b). It never repeats a
                          generation by itself: the person sends it again, or
                          goes back to the form when the same request cannot
                          work. A catalog that failed to load has its own
                          button above the form. */}
                      <ErrorState
                        heading={
                          currentError.heading ??
                          (currentError.layer
                            ? LAYER_HEADINGS[currentError.layer]
                            : `${tab.label} request failed`)
                        }
                        message={currentError.message}
                        severity={currentError.lost ? "attention" : "critical"}
                        action={
                          currentError.library
                            ? { label: "Open Library", href: "/library/" }
                            : currentError.again
                              ? {
                                  label: "Try again",
                                  onClick: () => {
                                    sendsAgain(tab.value, currentError.jobId);
                                    formRefs.current[tab.value]?.requestSubmit();
                                  },
                                }
                              : {
                                  label: "Edit and run again",
                                  onClick: () => {
                                    sendsAgain(tab.value, currentError.jobId);
                                    editFailedRun(tab.value);
                                  },
                                }
                        }
                      />
                      {currentError.receiptId && (
                        <ReceiptLink id={currentError.receiptId} />
                      )}
                      {currentError.technical && (
                        <TechnicalDetails text={currentError.technical} />
                      )}
                    </div>
                  ) : currentResult ? (
                    <ResultView
                      result={currentResult}
                      onCheckReceipt={() => void recheckReceipt(tab.value)}
                      readJob={async (job, signal) => {
                        const answer = await publicRequest(job.pollPath, key?.secret ?? "", { method: "GET", signal });
                        const next = workflowJob(answer.payload);
                        if (!next) throw new Error("The gateway did not return a job status.");
                        return next;
                      }}
                      onJobEnded={(job, done) => void settleWorkflowJob(job, done)}
                      onTryAgain={runWorkflowAgain}
                      onEdit={() => {
                        sendsWorkflowAgain();
                        editFailedRun("workflow");
                      }}
                      // The card is shown again, sees the end again and asks for the files again.
                      onLoadAgain={() => setResults((current) => current.workflow
                        ? { ...current, workflow: { ...current.workflow, jobNotLoaded: false } }
                        : current)}
                    />
                  ) : (
                    <EmptyState
                      icon={tab.icon}
                      title="Your result appears here"
                    />
                  )}
                </section>
              </div>
            </TabsContent>
          );
        })}
      </Tabs>
    </div>
  );
}

function ResultView({
  result,
  onCheckReceipt,
  readJob,
  onJobEnded,
  onTryAgain,
  onEdit,
  onLoadAgain,
}: {
  result: Result;
  onCheckReceipt: () => void;
  /** Asks how the job is with the Try key. */
  readJob: (job: WorkflowJob, signal?: AbortSignal) => Promise<WorkflowJob>;
  onJobEnded: (job: LongJob, done: boolean) => void;
  onTryAgain: () => void;
  onEdit: () => void;
  onLoadAgain: () => void;
}) {
  const { copied, failed, copy } = useCopied(JSON.stringify([result.runId, result.body]));
  const probabilityRows = result.probabilities?.filter(
    (row): row is { option: string; probability: number } =>
      row.probability !== null,
  );
  const job = result.job;
  const noun = result.making?.noun ?? "creation";
  const accepted = useMemo(() => job && acceptedJob(job, result.making?.kind ?? ""), [job, result.making?.kind]);
  return (
    <div className="min-w-0 space-y-5">
      <div className="space-y-2">
        <h2 className="font-semibold">{result.title}</h2>
        {result.historyOff ? (
          <p className="text-muted-foreground text-meta flex items-center gap-1.5">
            <Ghost aria-hidden="true" className="size-4 shrink-0" />
            Not saved in your History
          </p>
        ) : result.promptNotSaved ? (
          <p className="text-muted-foreground text-meta flex items-center gap-1.5">
            <EyeOff aria-hidden="true" className="size-4 shrink-0" />
            Words not kept
          </p>
        ) : null}
        {result.missing && (
          <p className="text-sm">
            The gateway returned no {result.missing}.
            {result.receiptId ? " Open the receipt for details." : ""}
          </p>
        )}
        {Boolean(result.media?.length) && (
          <p className="text-muted-foreground text-sm">
            {result.media?.length} output{result.media?.length === 1 ? "" : "s"}{" "}
            returned.
          </p>
        )}
        {result.imageUrl && (
          <div className="max-w-2xl space-y-2">
            <ResultMedia key={result.imageUrl} kind="image" url={result.imageUrl} />
            <Button asChild variant="outline">
              <a href={result.imageUrl} download="generated-picture" target="_blank" rel="noopener noreferrer">
                Download picture
              </a>
            </Button>
          </div>
        )}
        {result.audioUrl && (
          <ResultMedia kind="audio" url={result.audioUrl} label="Generated audio" />
        )}
        {result.downloadUrl && (
          <a
            href={result.downloadUrl}
            download={result.downloadName}
            className="inline-flex min-h-11 items-center underline underline-offset-4"
          >
            Download result
          </a>
        )}
        {result.embedding !== undefined && (
          <EmbeddingResultPanel payload={result.embedding} />
        )}
        {result.probabilities && !probabilityRows?.length ? (
          <p className="text-sm">No answer was returned.</p>
        ) : null}
        {probabilityRows?.length ? (
          <div className="overflow-x-auto rounded-lg border">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left">
                  <th className="p-3 font-medium">Option</th>
                  <th className="p-3 font-medium">Probability</th>
                </tr>
              </thead>
              <tbody>
                {probabilityRows.map((row) => (
                  <tr key={row.option} className="border-b last:border-0">
                    <td className="p-3">{row.option}</td>
                    <td className="p-3">
                      {`${Math.round(row.probability * 100)}%`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
        {result.media?.map((item, index) => (
          <div key={`${item.url}-${index}`} className="space-y-2">
            {item.kind !== "file" && (
              <ResultMedia kind={item.kind} url={item.url} label={item.label} />
            )}
            <a
              href={item.url}
              download
              className="inline-flex min-h-11 items-center text-sm underline underline-offset-4"
            >
              Download {item.kind === "file" ? "output" : item.kind}
              {(result.media?.length ?? 0) > 1 ? ` ${index + 1}` : ""}
            </a>
          </div>
        ))}
        {job && accepted && !result.media?.length ? (
          result.jobNotLoaded ? (
            <ErrorState
              heading={`Your ${noun} is ready`}
              message="It didn’t load here. You can also find it in your Library."
              severity="attention"
              action={{ label: "Load it again", onClick: onLoadAgain }}
            />
          ) : result.jobLoaded ? (
            <p className="text-sm">
              The workflow finished but returned no creation.
              {result.receiptId ? " Open its receipt." : ""}
            </p>
          ) : (
            <JobCard
              key={job.id}
              job={accepted}
              noun={noun}
              typicalSeconds={result.making?.typicalSeconds}
              readWithKey={async (signal) => acceptedJob(await readJob(job, signal), intentKind(accepted.intent))}
              onEnded={onJobEnded}
              onTryAgain={onTryAgain}
              onEdit={onEdit}
            />
          )
        ) : null}
        {!result.imageUrl &&
          !result.audioUrl &&
          !result.media?.length &&
          !job &&
          result.embedding === undefined &&
          !result.probabilities &&
          !result.missing && (
            <pre className="bg-muted overflow-x-auto rounded-lg p-3 font-mono text-sm whitespace-pre-wrap">
              {result.body}
            </pre>
          )}
      </div>
      {result.answerNote && <p className="text-muted-foreground text-sm">{result.answerNote}</p>}
      {result.copyAnswer && (
        <div>
          <Button type="button" variant="outline" onClick={() => void copy(result.body)}>
            {copied ? "Copied" : "Copy answer"}
          </Button>
          {failed && <p role="alert" className="text-destructive text-sm">{"Couldn't copy. Select the text and copy it yourself."}</p>}
        </div>
      )}
      <dl className="grid gap-3 text-sm sm:grid-cols-3">
        {result.imageModel && <Fact label="Model" value={result.imageModel} />}
        <Fact
          label={result.imageModel ? "Run time" : job ? "Request time" : "Time"}
          value={`${result.elapsedMs} ms`}
        />
        {result.cost && <Fact label="Cost" value={result.cost} />}
        <Fact
          label="Receipt"
          value={
            result.checkingReceipt ? (
              "Checking details..."
            ) : result.receiptId ? (
              <ReceiptLink id={result.receiptId} />
            ) : result.receiptLookup ? (
              // The check failed, which says nothing about the receipt.
              <span className="flex flex-wrap items-center gap-x-2">
                Receipt couldn’t be checked.
                <button
                  type="button"
                  className="min-h-11 underline underline-offset-4 disabled:opacity-50"
                  disabled={result.checkingReceipt}
                  onClick={onCheckReceipt}
                >
                  {result.checkingReceipt ? "Checking…" : "Check again"}
                </button>
              </span>
            ) : (
              "No receipt was returned."
            )
          }
        />
      </dl>
      {result.technical && <TechnicalDetails text={result.technical} />}
      <details className="space-y-2 border-t pt-3">
        <summary className="flex min-h-11 cursor-pointer items-center gap-2 text-sm font-medium">
          <Copy aria-hidden="true" className="size-4" />
          Copy request as
        </summary>
        <SnippetBlock snippets={codeSnippets(result.request)} />
      </details>
    </div>
  );
}

/**
 * Keep request history: one switch on every Try tab, set before Run. On, the
 * request is kept as the person's settings say. Off, it goes with forget, so
 * the gateway keeps nothing about it, and the choice lasts for this browser
 * tab only. The switch starts on, which is the default for a person who keeps
 * request history. Where the person's settings already decide (history or
 * prompt keeping off), the row says so and offers no switch.
 */
function KeepHistoryControl({
  id,
  forget,
  onForget,
  keepState,
  history,
  onRetry,
  owner,
  memory,
  made,
}: {
  id: string;
  /** Off: the request goes with forget. */
  forget: boolean;
  onForget: (next: boolean) => void;
  keepState: TryKeepState | null;
  /** Undefined while loading; null when the setting cannot be read. */
  history: RequestHistoryChoice | null | undefined;
  /** Ask for the person's settings again after they could not be read. */
  onRetry: () => void;
  owner: boolean;
  /** The tab keeps its words with what it makes (pictures, audio, workflow results). */
  memory: boolean;
  made: string;
}) {
  const promptsKept = keepState === "choice";
  if (memory && (keepState === "member-off" || keepState === "household-off")) {
    return (
      <div
        data-slot="prompt-keep"
        data-state="not-kept"
        className="rounded-control flex items-center gap-3 border bg-muted px-3 py-2.5"
      >
        <EyeOff aria-hidden="true" className="text-muted-foreground size-4 shrink-0" />
        <div className="min-w-0 flex-1">
          <p className="text-body font-medium">Words aren’t kept</p>
          <p id={`${id}-note`} className="text-muted-foreground text-meta">
            {keepState === "member-off" ? (
              <>
                You turned off saved words and chats.{" "}
                <Link prefetch={false}
                  href="/account"
                  className="text-foreground underline underline-offset-4"
                >
                  Change
                </Link>
              </>
            ) : owner ? (
              <>
                You turned off saved words and chats for everyone.{" "}
                <Link prefetch={false}
                  href="/settings#prompts"
                  className="text-foreground underline underline-offset-4"
                >
                  Settings
                </Link>
              </>
            ) : (
              "Turned off for everyone on this gateway."
            )}
          </p>
        </div>
      </div>
    );
  }
  // Nothing at all is kept for this request, so a switch would change nothing: say so instead.
  if (
    keepState === "household-off" ||
    (history != null && !history.keep && !(memory && promptsKept))
  ) {
    return (
      <div
        data-slot="keep-history"
        data-state="not-kept"
        className="rounded-control bg-muted flex items-center gap-3 border px-3 py-2.5"
      >
        <EyeOff aria-hidden="true" className="text-muted-foreground size-4 shrink-0" />
        <div className="min-w-0 flex-1">
          <p className="text-body font-medium">Nothing you send is kept</p>
          <p id={`${id}-note`} className="text-muted-foreground text-meta">
            {keepState === "household-off" ? (
              "Turned off for everyone on this gateway."
            ) : (
              <>
                Request history is off for you.{" "}
                <Link prefetch={false}
                  href="/account#history"
                  className="text-foreground underline underline-offset-4"
                >
                  Change
                </Link>
              </>
            )}
          </p>
        </div>
      </div>
    );
  }
  // The setting could not be read, so "on" would claim something unknown. The
  // switch waits (and stays off) until it can be read; a person who already
  // chose to forget keeps that choice.
  const unreadable = !forget && (keepState === "unknown" || history === null);
  let note: ReactNode;
  if (forget) {
    note = (
      <>
        <span className="block">Not saved in your History.</span>
        {memory ? (
          <span className="block">
            The words aren’t kept. The {made} still goes to Library.
          </span>
        ) : null}
      </>
    );
  } else if (unreadable) {
    note = (
      <>
        <span className="block">
          {memory
            ? "Couldn’t read your saved words and chats setting. Saved words are visible only to you."
            : "Couldn’t read your settings. Saved items are visible only to you."}
        </span>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="mt-2 max-sm:min-h-11"
          onClick={onRetry}
        >
          Try again
        </Button>
      </>
    );
  } else if (keepState === null || history === undefined || history === null) {
    note = "Checking what Azizam keeps…";
  } else {
    note = (
      <>
        {history.keep ? (
          <span className="block">
            Saved in your History for {periodWords(history.retention)}.
          </span>
        ) : null}
        {memory && promptsKept ? (
          <>
            <span className="block">
              Azizam tries to keep the words with the {made}.
            </span>
            <span className="block">Only you can see kept words.</span>
          </>
        ) : (
          <span className="block">Only you can see it.</span>
        )}
      </>
    );
  }
  // With request history off, this switch can only still decide the prompt kept with a picture.
  const label = history?.keep === false ? "Keep the words you used to make things" : "Keep request history";
  return (
    <div
      data-slot="keep-history"
      data-state={forget || unreadable ? "off" : "on"}
      className={cn(
        "rounded-control flex items-center gap-3 border px-3 py-2.5",
        (forget || unreadable) && "bg-muted",
      )}
    >
      <Ghost aria-hidden="true" className="text-muted-foreground size-4 shrink-0" />
      <div className="min-w-0 flex-1">
        <label htmlFor={id} className="text-body block font-medium">
          {label}
        </label>
        <p id={`${id}-note`} className="text-muted-foreground text-meta">
          {note}
        </p>
      </div>
      <Switch
        id={id}
        checked={!forget && !unreadable}
        disabled={unreadable}
        onCheckedChange={(next) => onForget(!next)}
        aria-describedby={`${id}-note`}
      />
    </div>
  );
}

function Fact({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="rounded-lg border p-3">
      <dt className="text-muted-foreground text-xs">{label}</dt>
      <dd className="mt-1 font-medium break-words">{value}</dd>
    </div>
  );
}

function SnippetBlock({
  snippets,
}: {
  snippets: Array<{ language: string; code: string }>;
}) {
  const firstLanguage = snippets[0]?.language ?? "";
  const [activeLanguage, setActiveLanguage] = useState(firstLanguage);
  const selectedLanguage = snippets.some((snippet) => snippet.language === activeLanguage)
    ? activeLanguage
    : firstLanguage;
  const { copied, failed, copy } = useCopied(JSON.stringify([selectedLanguage, snippets]));
  return (
    <Tabs
      value={selectedLanguage}
      onValueChange={(language) => {
        setActiveLanguage(language);
      }}
      className="bg-muted rounded-lg border"
    >
      <div className="flex flex-col gap-2 border-b p-2 sm:flex-row sm:items-center sm:justify-between">
        <TabsList aria-label="Snippet format" className="w-full sm:w-auto">
          {snippets.map((snippet) => (
            <TabsTrigger key={snippet.language} value={snippet.language}>
              {snippet.language}
            </TabsTrigger>
          ))}
        </TabsList>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="min-h-11 self-end sm:self-auto"
          onClick={() => {
            const snippet =
              snippets.find((item) => item.language === selectedLanguage) ??
              snippets[0];
            if (snippet) void copy(snippet.code);
          }}
        >
          {copied ? "Copied" : "Copy"}
        </Button>
      </div>
      {failed && <p role="alert" className="text-destructive p-3 text-sm">{"Couldn't copy. Select the text and copy it yourself."}</p>}
      {snippets.map((snippet) => (
        <TabsContent
          key={snippet.language}
          value={snippet.language}
          className="m-0"
        >
          <pre
            tabIndex={0}
            className="overflow-x-auto p-3 font-mono text-xs leading-relaxed"
          >
            <code>{snippet.code}</code>
          </pre>
        </TabsContent>
      ))}
    </Tabs>
  );
}

function ModelSelect({
  loading,
  value,
  options,
  onChange,
}: {
  loading: boolean;
  value: string;
  options: CatalogOption[];
  onChange: (value: string) => void;
}) {
  if (loading) return (
    <div role="status" aria-label="Loading models" aria-busy="true">
      <select aria-label="Model" disabled className="border-input bg-muted rounded-control min-h-11 w-full border px-3">
        <option>Loading models…</option>
      </select>
    </div>
  );
  const values = [
    ...(value && !options.some((option) => option.id === value)
      ? [
          {
            id: value,
            // Only a link puts a model here that the list does not have.
            label: `${modelDisplayName(value)} · from your link, not in your list`,
            price: "",
            locality: "Not in the catalog",
          },
        ]
      : []),
    ...options,
  ];
  return (
    <Select
      value={value}
      disabled={!values.length}
      onValueChange={(next) => {
        // Catalog updates can reset the Select's hidden form input. A model
        // must keep its selected identifier rather than accept that empty value.
        if (next) onChange(next);
      }}
    >
      <SelectTrigger
        aria-label="Model"
        className="w-full min-w-0 overflow-hidden [&_[data-slot=select-value]]:min-w-0"
      >
        <SelectValue placeholder={values.length ? "Choose a model" : "No options available"} />
      </SelectTrigger>
      <SelectContent>
        {values.map((option) => (
          <SelectItem key={option.id} value={option.id}>
            {[option.label, option.price.startsWith("Paid") ? option.price : ""]
              .filter(Boolean)
              .join(" · ")}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function CatalogNotice({
  state,
  section,
  empty,
  owner,
  unknownModelCount = 0,
  onRetry,
}: {
  state: CatalogState;
  section: CatalogSection;
  /** What the empty list holds ("chat models"), when this task has none. */
  empty: string | null;
  owner: boolean;
  unknownModelCount?: number;
  onRetry: () => void;
}) {
  const noun = section === "workflows" ? "workflow" : "model";
  const unsupported = unknownModelCount ? (
    <Badge variant="outline">
      {unknownModelCount} model{unknownModelCount === 1 ? " has" : "s have"} no
      supported Try capability and cannot be selected automatically.
    </Badge>
  ) : null;
  // ErrorState action buttons must not submit the surrounding Run form.
  if (state === "error")
    return (
      <div onClick={(event) => event.preventDefault()}>
        <ErrorState
          thing={noun === "model" ? "the models" : "the workflows"}
          onRetry={onRetry}
        />
        {unsupported}
      </div>
    );
  const none = empty ? (
    <p role="status" className="text-muted-foreground text-sm">
      No {empty} are available
      {owner ? (
        <>
          .{" "}
          <Link prefetch={false} className="text-foreground underline underline-offset-4" href="/engines/">
            Add one in Engines
          </Link>
          .
        </>
      ) : (
        ". Ask the owner."
      )}
    </p>
  ) : null;
  if (unsupported || none)
    return (
      <>
        {none}
        {unsupported}
      </>
    );
  return null;
}

/** Shows nothing; says when the form it stands in is on the page. */
function FormOpened({ tab, onOpened }: { tab: TryTab; onOpened: (tab: TryTab) => void }) {
  useEffect(() => onOpened(tab), [tab, onOpened]);
  return null;
}

/**
 * The link asked for a kind of work (video, music, sound effects) that Try
 * runs through workflows. Only workflows of that kind are offered, and the
 * line says so, with a way back to all of them.
 */
function KindNotice({
  kind,
  matches,
  others,
  owner,
  onShowAll,
}: {
  kind: RequestedKind;
  matches: number;
  /** Other workflows exist beyond this kind. */
  others: boolean;
  owner: boolean;
  onShowAll: () => void;
}) {
  const showAll = others ? (
    <button
      type="button"
      className="text-foreground min-h-11 underline underline-offset-4"
      onClick={onShowAll}
    >
      Show all workflows
    </button>
  ) : null;
  if (!matches)
    return (
      <div role="status" className="text-muted-foreground space-y-1 text-sm">
        <p>
          {owner ? (
            <>
              No {kind.noun} engine is set up.{" "}
              <Link prefetch={false} className="text-foreground underline underline-offset-4" href="/engines/">
                Add one in Engines
              </Link>
              .
            </>
          ) : (
            `No ${kind.noun} ${kind.noun.endsWith("s") ? "are" : "is"} available to you right now. Ask the owner about ${kind.noun}.`
          )}
        </p>
        {showAll}
      </div>
    );
  return (
    <p role="status" className="text-muted-foreground text-sm">
      {kind.showing} {showAll}
    </p>
  );
}
