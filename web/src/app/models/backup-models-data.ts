import { ApiError, type ConnectionStatus } from "@/lib/api";
import type { CatalogRow } from "@/lib/product-api";

export const section = "model_aliases";
export const prefix = "/admin/api/config";
export const sectionPath = `${prefix}/sections/${section}`;
const commonEfforts = ["low", "medium", "high", "xhigh"];
export const plansPath = "/admin/api/subscriptions";
export type Plans = { subscriptions: Pick<ConnectionStatus, "model_details">[] };
/** The efforts to offer for a model: a local model's own levels where it lists them. "max" is refused by most models, so
 * of the others only one whose subscription lists it gets it. */
export function effortsFor(model: string, plans: Plans | null, row?: CatalogRow): string[] {
  if (row?.locality === "local" && row.reasoning_efforts?.length) return row.reasoning_efforts;
  const listed = plans?.subscriptions.some((plan) =>
    plan.model_details?.some(({ slug, efforts }) => slug === model && efforts.includes("max")));
  return listed ? [...commonEfforts, "max"] : commonEfforts;
}
type ModelValue = string | { model: string; reasoning_effort?: string; max_plan_use_percent?: number; move_on_after_seconds?: number; [field: string]: unknown };
/** What a list answers: chat, or quick decisions (yes or no, one of these, how much). */
export type Kind = "chat" | "decisions";
export const kinds: Kind[] = ["chat", "decisions"];
/** A model names its own efforts, so a saved word the page does not offer is kept. */
export type Step = {
  model: string; effort: string; percent: string;
  /** Seconds without the start of an answer after which the next model is asked. */
  wait: string;
  /** Saved fields this page has no control for. They are written back as they were. */
  kept?: Record<string, unknown>;
};
export type BackupList = { kind: Kind; name: string; steps: Step[]; removable: boolean };
export type BackupUse = { names: { name: string; answers: number; steps: { model: string; answers: number }[] }[] };
export const usePath = "/admin/api/activity/backup-models";
export type Section = { revision: string; effective: unknown; entries?: unknown };

function object(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

export const newStep = (model: string): Step => ({ model, effort: "", percent: "", wait: "" });

function parseStep(value: unknown): Step | null {
  if (typeof value === "string") return newStep(value);
  const item = object(value);
  const { model, reasoning_effort, max_plan_use_percent, move_on_after_seconds, ...kept } = item;
  if (typeof model !== "string") return null;
  return {
    model,
    effort: typeof reasoning_effort === "string" ? reasoning_effort : "",
    percent: typeof max_plan_use_percent === "number" ? String(max_plan_use_percent) : "",
    wait: typeof move_on_after_seconds === "number" ? String(move_on_after_seconds) : "",
    ...(Object.keys(kept).length ? { kept } : {}),
  };
}

export function pointer(name: string, kind: Kind = "chat"): string {
  return `/${kind}/stable/` + name.replace(/~/g, "~0").replace(/\//g, "~1");
}

export function listsFrom(snapshot: Section): BackupList[] {
  const entries = Array.isArray(snapshot.entries) ? snapshot.entries.map(object) : [];
  return kinds.flatMap((kind) => Object.entries(object(object(object(snapshot.effective)[kind]).stable)).flatMap(([name, value]) => {
    if (!Array.isArray(value)) return [];
    const steps = value.map(parseStep);
    const entry = entries.find((row) => row.pointer === pointer(name, kind));
    // DELETE resets the override. It does not hide a name shipped with the app.
    const removable = object(entry?.override).op === "set" && !("release_value" in (entry ?? {}));
    return steps.every((step): step is Step => step !== null)
      ? [{ kind, name, steps, removable }]
      : [];
  }));
}

export function nameIssue(name: string, rows: CatalogRow[], lists: BackupList[], editing: boolean): string | undefined {
  if (!/^[a-z0-9._-]{1,64}$/.test(name)) {
    return "Use 1 to 64 lower-case letters, digits, dots, dashes or underscores.";
  }
  if (!editing && (rows.some((row) => row.id === name) || lists.some((list) => list.name === name))) {
    return "That name is already in use.";
  }
}

export function validPercent(percent: string): boolean {
  return !percent || (Number(percent) >= 1 && Number(percent) <= 100);
}

export function validWait(wait: string): boolean {
  return !wait || (Number(wait) >= 0.1 && Number(wait) <= 600);
}

export type DecisionModel = { id: string; label: string; row?: CatalogRow };
/** The models a decision list can name: the engines in this section, then the decision models of providers. */
export function decisionModels(snapshot: Section, rows: CatalogRow[]): DecisionModel[] {
  const engines = object(object(object(snapshot.effective).decisions).engines);
  const own = Object.entries(engines).map(([id, spec]) => {
    const { display_name } = object(spec);
    return { id, label: typeof display_name === "string" ? display_name : "" };
  });
  const seen = new Set(own.map(({ id }) => id));
  const provided = rows.filter((row) => row.locality === "remote" && row.id.includes("/") && row.operations.includes("decisions")
    && !seen.has(row.id) && !!seen.add(row.id));
  return [...own, ...provided.map((row) => ({ id: row.id, label: row.display_name, row }))];
}

export function choices(rows: CatalogRow[], lists: BackupList[], steps: Step[], search: string): CatalogRow[] {
  const excluded = new Set([...lists.map((list) => list.name), ...steps.map((step) => step.model)]);
  const seen = new Set<string>();
  const needle = search.trim().toLowerCase();
  return rows.filter((row) => {
    if ((row.capability ?? row.capabilities[0]?.capability) !== "chat" || excluded.has(row.id) || seen.has(row.id)) {
      return false;
    }
    seen.add(row.id);
    return [row.id, row.display_name, row.engine_label, row.provider, row.cost.plan_label].some(
      (name) => name?.toLowerCase().includes(needle),
    );
  });
}

export function saveBody(revision: string, name: string, steps: Step[], kind: Kind = "chat") {
  const value: ModelValue[] = steps.map(({ model, effort: reasoning_effort, percent, wait, kept }) => (
    reasoning_effort || percent || wait || kept
      ? { ...kept, model, ...(reasoning_effort ? { reasoning_effort } : {}), ...(percent ? { max_plan_use_percent: Number(percent) } : {}), ...(wait ? { move_on_after_seconds: Number(wait) } : {}) }
      : model
  ));
  return { if_match: { [section]: revision }, items: [{ section, pointer: pointer(name, kind), op: "set", value }] };
}

export function isConflict(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 412 || error.status === 409);
}

export function errorCopy(error: unknown, otherwise: string): string {
  if (error instanceof ApiError && error.code === "config_invalid") {
    const { problems } = object(error.payload);
    const first = object(Array.isArray(problems) ? problems[0] : undefined).message;
    if (typeof first === "string" && first) return first;
  }
  return error instanceof Error && error.message ? error.message : otherwise;
}
