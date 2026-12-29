/**
 * One mapping from a workflow's catalog availability to what a person sees:
 * whether it runs, the word a picker shows, why it does not run, and (for the
 * owner only) where to fix it. The Workflows page and Try both read it, so
 * they cannot word the same state two ways.
 */
import { ADD_ENGINE, availabilityReason, NEEDS_ENGINE } from "@/lib/status-copy";

export interface WorkflowAvailability {
  status?: string;
  reason_code?: string;
  available?: boolean;
  /**
   * Plain-language reason the gateway gives for a workflow it composes from
   * engines, naming the engine it waits on ("ComfyUI is down.").
   */
  reason?: string;
  /**
   * What the engine lacks. The gateway sends kind "custom_node" for an add-on
   * node and "model" for a model file; "node" is the older spelling of an
   * add-on node. Any other kind is named without calling it a file.
   */
  missing?: { kind: string; name: string }[];
  /** The engine that limits a composed workflow; used for the owner's link. */
  engine?: string;
  /** The owner's own sentence, for everyone, while a mode keeps its engine out of use. */
  message?: string;
  evidence?: { kind?: string; source?: string };
}

/**
 * - ready: runs now.
 * - ready_to_start: runs; an on-demand engine starts on the request.
 * - wait: starting, busy or degraded; it fixes itself.
 * - held: the owner keeps an engine it needs out of use for now.
 * - down: an engine it needs is down or unchecked, and the gateway names it.
 * - setup: the owner has to set something up.
 */
export type WorkflowReadiness =
  | "ready"
  | "ready_to_start"
  | "wait"
  | "held"
  | "down"
  | "setup";

export interface WorkflowFix {
  href: string;
  action: string;
}

export interface WorkflowAvailabilityView {
  readiness: WorkflowReadiness;
  runnable: boolean;
  /** Short note a picker shows after the title; null when ready. */
  pickerNote: string | null;
  /** Why, in plain language; null when there is nothing to explain. */
  text: string | null;
  /** Where the owner fixes it. Members never get one. */
  fix: WorkflowFix | null;
}

export const READY_TO_START = "Ready to start";

const OWNER_SETUP_NOTE = "Unavailable. Check its setup.";

export const MEMBER_SETUP_NOTE =
  "Not available right now. The person who manages Azizam can set it up.";

/** Plain help for a missing file when nothing names the file or the engine. */
export const FILE_MISSING_NOTE = "A file it needs is missing on its engine. Install it in Engines.";

const WAIT_NOTE: Record<string, string> = {
  starting: "Try again in a moment.",
  busy: "Busy with other requests. Try again soon.",
  degraded: "Requests may fail.",
};

const WAIT_WORD: Record<string, string> = {
  starting: "Starting",
  busy: "Busy",
  degraded: "Degraded",
};

function enginesHref(engine: string | null | undefined) {
  const id = engine?.trim();
  // "gateway" is the gateway itself, not an engine the Engines page lists.
  return id && id !== "gateway" && !id.includes(",")
    ? `/engines?service=${encodeURIComponent(id)}`
    : "/engines";
}

/** What is missing and where the owner fixes it, from the catalog's codes. */
function ownerSetupHelp(
  availability: WorkflowAvailability,
  engineBinding: string | null | undefined,
): { text: string; fix: WorkflowFix } {
  const { status, reason_code: code } = availability;
  const engines = { href: enginesHref(engineBinding), action: "Open Engines" };
  const statusPage = { href: "/status", action: "Open Status" };
  if (code === "required_file_missing")
    return {
      text: availability.reason?.trim() || FILE_MISSING_NOTE,
      fix: engines,
    };
  if (code === "unavailable_disabled")
    return { text: "Turned off. Turn it on in Engines.", fix: engines };
  if (code === "unavailable_unconfigured" || status === "not_configured")
    return { text: "Setup is not finished. Finish it in Engines.", fix: engines };
  if (code === "not_available" || status === "not_available")
    return {
      text: "No engine is set up for it. Add one in Engines.",
      fix: engines,
    };
  if (code === "policy_denied")
    return {
      text: "An access plan blocks it. Check its setup in Engines.",
      fix: engines,
    };
  if (status === "unknown" || code === "unknown")
    return {
      text: "No health check has reported on it yet. See Status.",
      fix: statusPage,
    };
  return { text: "Its engine is not answering. See Status.", fix: statusPage };
}

export function workflowAvailabilityView(
  availability: WorkflowAvailability | null | undefined,
  {
    owner,
    engineBinding,
  }: { owner: boolean; engineBinding?: string | null },
): WorkflowAvailabilityView {
  const view = baseAvailabilityView(availability, owner, engineBinding);
  if (!owner || availability?.available !== false) return view;

  const missingText = missingSentence(availability.missing);
  if (!missingText) return view;
  return {
    ...view,
    text: availability.reason_code === "required_file_missing" || !view.text
      ? missingText
      : `${view.text} ${missingText}`,
    fix: { href: enginesHref(availability.engine ?? engineBinding), action: "Open Engines" },
  };
}

interface MissingGroup {
  one: string;
  many: string;
  names: string[];
}

/**
 * Names what is missing by what the owner has to do: an add-on node is
 * installed as a node, a model file goes in a models folder. Null when no
 * item has a name.
 */
function missingSentence(missing: WorkflowAvailability["missing"]): string | null {
  const nodes: MissingGroup = { one: "add-on node", many: "add-on nodes", names: [] };
  const models: MissingGroup = { one: "model file", many: "model files", names: [] };
  const other: MissingGroup = { one: "item", many: "items", names: [] };
  for (const { kind, name } of missing ?? []) {
    const named = typeof name === "string" ? name.trim() : "";
    if (!named) continue;
    const spelled = typeof kind === "string" ? kind.trim().toLowerCase() : "";
    const group = spelled === "custom_node" || spelled === "node" ? nodes : spelled === "model" ? models : other;
    group.names.push(named);
  }
  const groups = [nodes, models, other].filter(({ names }) => names.length);
  if (!groups.length) return null;
  const noun = (group: MissingGroup) => {
    const word = group.names.length === 1 ? group.one : group.many;
    // Beside the kinds named above, an unfamiliar kind is another item, never a file.
    return group === other && groups.length > 1 ? `other ${word}` : word;
  };
  const counts = groups.map((group) => `${group.names.length} ${noun(group)}`);
  const listed = counts.length > 1
    ? `${counts.slice(0, -1).join(", ")} and ${counts[counts.length - 1]}`
    : counts[0];
  if (groups.length === 1)
    return `${listed} ${groups[0].names.length === 1 ? "is" : "are"} missing: ${groups[0].names.join(", ")}.`;
  const byKind = groups.map((group) => {
    const label = noun(group);
    return `${label[0].toUpperCase()}${label.slice(1)}: ${group.names.join(", ")}.`;
  });
  return `${listed} are missing. ${byKind.join(" ")}`;
}

function baseAvailabilityView(
  availability: WorkflowAvailability | null | undefined,
  owner: boolean,
  engineBinding: string | null | undefined,
): WorkflowAvailabilityView {
  const status = String(availability?.status ?? "").toLowerCase();
  const reason = availability?.reason?.trim() || null;
  if (status === "idle" && availability?.available !== false)
    return {
      readiness: "ready_to_start",
      runnable: true,
      pickerNote: READY_TO_START,
      text: (owner ? reason : null) ?? availabilityReason("idle") ?? null,
      fix: null,
    };
  if (availability?.available !== false)
    return {
      readiness: "ready",
      runnable: true,
      pickerNote: null,
      text: null,
      fix: null,
    };
  const code = availability.reason_code;
  if (code === "unavailable_held")
    return {
      readiness: "held",
      runnable: false,
      pickerNote: "Off for now",
      text: availability.message?.trim() || reason || "Out of use for now.",
      fix: owner ? { href: "/engines", action: "Open Engines" } : null,
    };
  if (code === "engine_not_connected")
    return {
      readiness: "setup",
      runnable: false,
      pickerNote: NEEDS_ENGINE,
      text: owner ? `${NEEDS_ENGINE}. Add one in Engines.` : availabilityReason(code) ?? null,
      fix: owner ? { href: ADD_ENGINE.href, action: ADD_ENGINE.label } : null,
    };
  if (code === "engine_transitioning")
    return {
      readiness: "wait",
      runnable: false,
      pickerNote: "Starting",
      text: "Try again shortly.",
      fix: null,
    };
  if (
    Object.hasOwn(WAIT_NOTE, status) && code !== "required_file_missing" &&
    code !== "policy_denied" && code !== "backend_unavailable"
  )
    return {
      readiness: "wait",
      runnable: false,
      pickerNote: WAIT_WORD[status],
      text: (owner ? reason : null) ?? WAIT_NOTE[status],
      fix: null,
    };
  // A setup code decides the state; the gateway's prose only explains it.
  const needsSetup =
    code === "required_file_missing" ||
    code === "policy_denied" ||
    code === "unavailable_disabled" ||
    code === "unavailable_unconfigured" ||
    code === "not_available" ||
    status === "not_configured" ||
    status === "not_available";
  if (code === "backend_unavailable" || (reason && !needsSetup))
    return {
      readiness: "down",
      runnable: false,
      pickerNote: owner && reason ? reason : "Unavailable",
      text: owner
        ? reason ?? "Unavailable. Check its engine."
        : "Unavailable. Ask the owner to check this capability.",
      fix: owner
        ? {
            href: enginesHref(availability?.engine ?? engineBinding),
            action: "Open Engines",
          }
        : null,
    };
  if (!owner)
    return {
      readiness: "setup",
      runnable: false,
      pickerNote: "Unavailable",
      text: MEMBER_SETUP_NOTE,
      fix: null,
    };
  const namedFile = code === "required_file_missing" && availability.missing?.some(({ name }) => name);
  // Without prose or named files, no code, a plan refusal or a missing file has no page we can honestly point to.
  const unguessable = !code || code === "required_file_missing" || code === "policy_denied";
  if (!reason && !namedFile && unguessable)
    return {
      readiness: "setup",
      runnable: false,
      pickerNote: "Unavailable",
      text: OWNER_SETUP_NOTE,
      fix: null,
    };
  const help = ownerSetupHelp(availability, availability.engine ?? engineBinding);
  return {
    readiness: "setup",
    runnable: false,
    pickerNote: "Unavailable",
    text: code === "required_file_missing" || code === "policy_denied" ? help.text : reason ?? help.text,
    fix: help.fix,
  };
}
