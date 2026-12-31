/** The owner's modes: engines kept out of use for a while, for one stated reason (/admin/api/engine-modes). */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { adminFetch, ApiError, queryKeys } from "@/lib/api";

const PATH = "/admin/api/engine-modes";
export const modesKey = ["engine-modes"] as const;

export interface EngineMode {
  id: string;
  name: string;
  engines: string[];
  reason: string;
}

export interface ModeEngine {
  id: string;
  state:
    | "finishing"
    | "stopping"
    | "releasing_memory"
    | "off"
    | "not_managed"
    | "still_running"
    | "running_again"
    | "already_off"
    | "missing"
    | string;
  /** When it reached this state (Unix seconds). */
  at?: number;
  /** Requests and jobs it is still working on. */
  work?: number;
  why?: string;
  memory?: "given_back" | "kept";
}

export interface RunningMode {
  id: string;
  run_id?: string;
  name: string;
  /** What people and apps read while an engine is out of use. */
  sentence: string;
  started_at: number;
  ends_at: number | null;
  /** At `ends_at` the mode ends itself; without it that time is a reminder. */
  switch_back?: boolean;
  engines: ModeEngine[];
}

export interface EngineModes {
  modes: EngineMode[];
  running: RunningMode | null;
  revision: string;
}

export type ModeDraft = Pick<EngineMode, "name" | "engines" | "reason">;

const one = (id: string) => `${PATH}/${encodeURIComponent(id)}`;

export const modesApi = {
  list: () => adminFetch<EngineModes>(PATH),
  create: (mode: ModeDraft) =>
    adminFetch<EngineModes>(PATH, { method: "POST", body: mode }),
  /** `revision` is the state the person looked at; a change made meanwhile is refused. */
  update: (id: string, mode: ModeDraft, revision: string) =>
    adminFetch<EngineModes>(one(id), {
      method: "PUT",
      body: mode,
      headers: { "If-Match": `"${revision}"` },
    }),
  remove: (id: string, revision: string) =>
    adminFetch<EngineModes>(one(id), { method: "DELETE", headers: { "If-Match": `"${revision}"` } }),
  /** Starting the mode that already runs only sets its end time. `revision` as for a change. */
  start: (id: string, revision: string, endsAt: number | null = null, switchBack = false) =>
    adminFetch<EngineModes>(`${one(id)}/start`, {
      method: "POST",
      body: { ends_at: endsAt, ...(switchBack ? { switch_back: true } : {}) },
      headers: { "If-Match": `"${revision}"` },
    }),
  normal: (revision: string) =>
    adminFetch<EngineModes>(`${PATH}/normal`, { method: "POST", body: {}, headers: { "If-Match": `"${revision}"` } }),
};

const MOVING = new Set(["finishing", "stopping", "releasing_memory"]);

/** The mode ends itself within a minute, or is just doing so. */
const endsSoon = (running: RunningMode | null | undefined) =>
  running?.switch_back === true && running.ends_at !== null && running.ends_at * 1000 - Date.now() < 60_000;

/** The modes, read again every two seconds while an engine is still finishing or the mode is about to end itself. */
export function useEngineModes(enabled = true) {
  return useQuery({
    queryKey: modesKey,
    queryFn: modesApi.list,
    enabled,
    refetchInterval: (query) =>
      endsSoon(query.state.data?.running) ||
      query.state.data?.running?.engines.some((engine) => MOVING.has(engine.state))
        ? 2_000
        : 30_000,
  });
}

/** Take a new answer in, and have every page that shows availability read it again. */
export function useTakeModes() {
  const client = useQueryClient();
  return (next: EngineModes) => {
    client.setQueryData(modesKey, next);
    void client.invalidateQueries({ queryKey: queryKeys.status });
    void client.invalidateQueries({ queryKey: ["account"] });
    void client.invalidateQueries({ queryKey: ["models"] });
  };
}

export function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 412;
}

/** The gateway's own sentence for a refused change; anything else gets `fallback`. */
export function modeError(error: unknown, fallback: string): string {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500 && error.code !== "unexpected_response")
    return error.message;
  return fallback;
}

export function clockWords(seconds: number, now = Date.now()): string {
  const at = new Date(seconds * 1000);
  const time = at.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  const today = new Date(now);
  if (at.toDateString() === today.toDateString()) return time;
  const year = at.getFullYear() === today.getFullYear() ? undefined : "numeric";
  return `${at.toLocaleDateString("en-US", { month: "short", day: "numeric", year })}, ${time}`;
}
