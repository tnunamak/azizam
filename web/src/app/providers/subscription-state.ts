import type { ConnectionStatus, PlanModelChain, PlanTokenTotals, PlanUsageWindow, RouteChainStep } from "@/lib/api";
import { STATE_WORDS, type CapabilityStateKey, type StateTone } from "@/lib/capability-state";
import { formatNumber, formatRelativeTime } from "@/lib/format";

export type SubscriptionAction = "connect" | "reconnect" | "open" | "check";

export interface SubscriptionRowState {
  state: CapabilityStateKey;
  word: string;
  tone: StateTone;
  detail: string;
  action: SubscriptionAction;
}

/** The owner's noun for one kind, from the kind's own name. */
export function subscriptionLabel(sub: Pick<ConnectionStatus, "kind" | "display_name">): string {
  return `${sub.display_name || sub.kind} subscription`;
}

/**
 * The models a subscription offers, as both the row and its opened detail count them: the advertised list plus pinned
 * names, unique and sorted. Undefined while the gateway has read no list and nothing is pinned: no list yet is not an
 * empty list.
 */
export function subscriptionModelNames(sub: Pick<ConnectionStatus, "models" | "routes">): string[] | undefined {
  const pinned = (sub.routes ?? []).map((route) => route.logical_model);
  if (sub.models == null && pinned.length === 0) return undefined;
  // The provider's own order: it lists its newest models first.
  return [...new Set([...(sub.models ?? []), ...pinned])];
}

/**
 * One row's state word, its one detail line and its one action: a function of
 * `status` and the optional health fields, so every surface says the same.
 */
export function subscriptionRowState(sub: ConnectionStatus, nowMs: number = Date.now()): SubscriptionRowState {
  const name = sub.display_name || sub.kind;
  const make = (state: CapabilityStateKey, detail: string, action: SubscriptionAction): SubscriptionRowState => ({
    state,
    word: STATE_WORDS[state].word,
    tone: STATE_WORDS[state].tone,
    detail,
    action,
  });
  if (sub.status === "needs_reconnect") {
    const since = sub.status_changed_at ? ` ${formatRelativeTime(sub.status_changed_at, nowMs)}` : "";
    const why = sub.reconnect_reason === "revoked" ? `This sign-in was ended${since}` : `${name} ended this sign-in${since}`;
    return make("down", `${why}. Requests to its models fail until you connect again.`, "reconnect");
  }
  if (sub.status === "connected") {
    // No list yet is not an empty list: say nothing about models until the gateway has read them.
    const models = subscriptionModelNames(sub)?.length;
    const parts = [
      sub.account_email,
      ...planUsage(sub, nowMs).map((line) => line.short),
      models === undefined ? null : `${models} ${models === 1 ? "model" : "models"}`,
      models !== undefined && sub.models_checked_at ? `model list checked ${formatRelativeTime(sub.models_checked_at, nowMs)}` : null,
    ].filter(Boolean);
    // The gateway clears last_error on the next success, so a present error is the current one.
    const error = sub.last_error;
    if (error && error.code.includes("usage_limit") && nowMs - error.at * 1000 < 60 * 60 * 1000) {
      const full = planUsage(sub, nowMs).find((line) => !line.stale && Number.isFinite(line.window.used_percent) && line.window.used_percent >= 100 && validResetDate(line.window.resets_at) !== undefined);
      const resetTime = full ? formatResetTime(full.window.resets_at, nowMs) : "";
      const resets = full && resetTime ? ` ${windowName(full.window)} resets ${resetTime}.` : "";
      const reached = full?.window.models?.trim() ? windowName(full.window) : "usage limit";
      return make("degraded", `${name} said the ${reached} was reached ${formatRelativeTime(error.at, nowMs)}.${resets}`, "open");
    }
    if (error) {
      // Claim a shown list only when there is one to show.
      const shown = sub.models != null && sub.models_checked_at
        ? ` Showing the list from ${formatRelativeTime(sub.models_checked_at, nowMs)}.`
        : "";
      return make("degraded", `The last request to ${name} failed ${formatRelativeTime(error.at, nowMs)}.${shown}`, "check");
    }
    return make("ready", parts.join(" · "), "open");
  }
  if (sub.status === "not_connected" || sub.status === "disconnected") {
    return make("off", sub.status === "disconnected" ? "Disconnected. Connect again to use its models." : `Let people and apps you choose use your ${name} models.`, "connect");
  }
  // A status this page does not know: never offer Connect, which could replace a live sign-in.
  return make("unknown", "This page does not know this state. Check again, or open it for details.", "check");
}

/** A reading of a window whose length the plan did not say is out of date after this many minutes. */
const UNKNOWN_WINDOW_MINUTES = 60;

function knownWindowMinutes(minutes: number | null): minutes is number {
  return typeof minutes === "number" && Number.isFinite(minutes) && minutes > 0;
}

/** A window's plain name uses its exact length, never a rounded hour or day. */
export function usageWindowName(minutes: number | null): string {
  if (!knownWindowMinutes(minutes)) return "Usage limit";
  if (minutes === 1440) return "Daily limit";
  if (minutes % 1440 === 0) return `${minutes / 1440}-day limit`;
  if (minutes % 60 === 0) return `${minutes / 60}-hour limit`;
  return `${minutes}-minute limit`;
}

/** A window's name, with the models it counts when it counts only some: "7-day Opus limit". */
function windowName(window: PlanUsageWindow, models = window.models?.trim() ?? ""): string {
  const name = usageWindowName(window.window_minutes);
  if (!models) return name;
  return name === "Usage limit" ? `${models} usage limit` : name.replace(/ limit$/, () => ` ${models} limit`);
}

function validResetDate(seconds: number | null): Date | undefined {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return undefined;
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? undefined : date;
}

/** When a window resets, in the reader's time: "3:10 PM" today, "Thu 3:10 PM" this week, else "Nov 30". */
export function formatResetTime(resetsAt: number | null, nowMs: number, timeZone?: string): string {
  const at = validResetDate(resetsAt);
  if (!at) return "";
  const day = (date: Date) => date.toLocaleDateString("en-CA", { timeZone });
  const time = at.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone });
  if (day(at) === day(new Date(nowMs))) return time;
  if (at.getTime() - nowMs < 6 * 24 * 60 * 60 * 1000) {
    return `${at.toLocaleDateString("en-US", { weekday: "short", timeZone })} ${time}`;
  }
  return at.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone });
}

export interface PlanUsageLine {
  window: PlanUsageWindow;
  /** True when the reading can no longer be right: its window reset, or it is older than the window. */
  stale: boolean;
  /** The limit's name: "5-hour limit". */
  name: string;
  /** "42% used"; "Out of date" when stale. */
  value: string;
  /** "Resets 3:10 PM", or null when the plan did not say. */
  resets: string | null;
  /** For the row: "5-hour limit 42% used". */
  short: string;
}

/**
 * The plan's usage windows as the owner reads them. A reading older than its
 * window, or one whose window has reset, says "out of date" and shows no
 * number: the number it had is no longer true.
 */
export function planUsage(sub: ConnectionStatus, nowMs: number = Date.now(), timeZone?: string): PlanUsageLine[] {
  const usage = sub.usage_limits;
  if (!usage) return [];

  const names = usage.windows.map((window) => windowName(window));
  return usage.windows.map((window, index) => {
    const observed = window.captured_at ?? usage.captured_at;
    const ageMs = nowMs - observed * 1000;
    const models = window.models?.trim() ?? "";
    // What a limit covers ("Overage") is said only when its name alone would not tell it from another one.
    const shared = names.filter((other) => other === names[index]).length > 1;
    const name = shared && window.scope ? `${window.scope} · ${names[index]}` : names[index];
    // A model name keeps its capital: "Sonnet usage limit reading out of date".
    const lower = models && name.startsWith(models) ? name : name.charAt(0).toLowerCase() + name.slice(1);
    const resetAt = validResetDate(window.resets_at);
    const reset = resetAt !== undefined && nowMs >= resetAt.getTime();
    const minutes = knownWindowMinutes(window.window_minutes) ? window.window_minutes : UNKNOWN_WINDOW_MINUTES;
    const stale = reset || ageMs > minutes * 60 * 1000;
    if (stale) {
      return { window, stale, name, value: "Out of date", resets: null, short: `${lower} reading out of date` };
    }
    // Never round a reading under the limit up to 100%: the limit is not reached yet.
    const percent = window.used_percent < 100 ? Math.min(Math.round(window.used_percent), 99) : Math.round(window.used_percent);
    const used = !Number.isFinite(window.used_percent) || window.used_percent < 0
      ? "reading unavailable"
      : window.used_percent > 100 ? "100% or more used" : `${percent}% used`;
    const resetTime = formatResetTime(window.resets_at, nowMs, timeZone);
    return { window, stale, name, value: used, resets: resetTime ? `Resets ${resetTime}` : null, short: `${lower} ${used}` };
  });
}

export interface PlanCounts {
  /** One row per kind of count, for the last 24 hours and the last 7 days. `part`: counted in the row above too. */
  rows: { label: string; day: string; week: string; part?: boolean }[];
  /** What the numbers leave out, one sentence each. */
  notes: string[];
}

/** The requests and tokens Azizam counted on this plan, or null when the gateway sent none. */
export function planCounts(sub: ConnectionStatus, nowMs = Date.now()): PlanCounts | null {
  const totals = sub.token_totals;
  if (!totals) return null;
  // The current sign-in alone: an earlier one may have been another account.
  const { day, week, since } = { since: 0, ...(totals.sign_in ?? totals) };
  const row = (label: string, count: (totals: PlanTokenTotals) => number | undefined, part?: boolean) => {
    const [d, w] = [count(day), count(week)];
    // A count nobody reported is unknown, not zero, unless there was no request to report one.
    const words = (value: number | undefined, requests: number) =>
      value === undefined && requests > 0 ? "—" : formatNumber(value ?? 0);
    return d === undefined && w === undefined
      ? []
      : [{ label, day: words(d, day.requests), week: words(w, week.requests), part }];
  };
  const weekStart = (totals.read_at ?? nowMs / 1000) - 7 * 86_400;
  const from = Math.max(since, week.covered_since ?? 0);
  const notes: string[] = [];
  if (from > weekStart + 60) {
    const date = new Date(from * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    notes.push(from === since ? `Counted since you connected this plan, ${date}.` : `Azizam has counts since ${date}.`);
  }
  if (week.incomplete_attempts) {
    notes.push(`${formatNumber(week.incomplete_attempts)} ${week.incomplete_attempts === 1 ? "request" : "requests"} ended without a token count, so the token numbers are low.`);
  }
  if (week.unattributed_requests) {
    notes.push(`${formatNumber(week.unattributed_requests)} more ${week.unattributed_requests === 1 ? "request" : "requests"} may belong to an earlier sign-in.`);
  }
  return {
    rows: [
      ...row("Requests", (t) => t.requests),
      ...row("Tokens sent", (t) => t.input_tokens),
      ...row("of these, reused from cache", (t) => t.cached_input_tokens, true),
      ...row("Tokens received", (t) => t.output_tokens),
      ...row("of these, reasoning", (t) => t.reasoning_tokens, true),
    ],
    notes,
  };
}

/** The provider's usage link, when it points to an HTTPS URL. */
export function planUsagePageUrl(url: string | null | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" ? parsed.href : undefined;
  } catch {
    return undefined;
  }
}

/** The owner's words for one step: which plan, paid key or engine serves it. */
export function routeStepName(step: RouteChainStep, subscriptions: ConnectionStatus[]): string {
  if (step.kind === "plan") {
    const sub = subscriptions.find((row) => row.connection_id && row.connection_id === step.connection_id);
    return sub ? `Your ${sub.display_name || sub.kind} plan` : "Another connected plan";
  }
  return step.kind === "paid" ? `Paid ${step.name} key` : `Local engine ${step.name}`;
}

/**
 * The numbered steps a plain-name request walks, in plain words, ending with what happens when no step answers.
 * A paid step after another step names its condition: only when the person's and the app's access plans both allow paid fallback.
 */
export function routeChainLines(chain: PlanModelChain, subscriptions: ConnectionStatus[]): string[] {
  if (chain.direct) {
    const to = chain.steps[0] ? ` It goes to: ${routeStepName(chain.steps[0], subscriptions)}.` : "";
    return [`A plain ${chain.slug} request does not use this plan.${to}`];
  }
  if (chain.steps.length === 0) return [`A plain ${chain.slug} request does not reach this plan. Use the pinned name.`];
  const lines = chain.steps.map((step, index) => {
    const condition = step.paid_fallback ? ", only when the person's and the app's access plans both allow paid fallback" : "";
    return `${index + 1}. ${routeStepName(step, subscriptions)}${condition}.`;
  });
  return [...lines, `${lines.length + 1}. Otherwise the request fails with a message.`];
}

/** Two chains read the same when their steps name the same servers under the same conditions; route ids differ per model. */
export function sameRouteChain(a: PlanModelChain, b: PlanModelChain): boolean {
  const words = (chain: PlanModelChain) =>
    JSON.stringify([chain.direct, chain.steps.map((s) => [s.kind, s.connection_id, s.provider_id, s.name, s.paid_fallback])]);
  return words(a) === words(b);
}
