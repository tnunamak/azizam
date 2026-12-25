import { useEffect, useMemo, useSyncExternalStore } from "react";

/**
 * The failures a person has dismissed, in this browser: the gateway's job has no place for it yet. Failures from more
 * than a day before the first look here are old news, so they do not all appear on the first day.
 */
type Dismissed = { since: number; ids: string[] };

const DAY_S = 86_400;
const KEPT = 300;
const storageKey = (personId: string) => `azizam:dismissed-failures:v1:${personId}`;
/** Only what the browser refused to store: such a dismissal lasts as long as the page. */
const inMemory = new Map<string, string>();
const listeners = new Set<() => void>();

function readRaw(personId: string): string {
  const refused = inMemory.get(personId);
  if (refused !== undefined) return refused;
  try {
    return localStorage.getItem(storageKey(personId)) ?? "";
  } catch {
    return "";
  }
}

function parse(raw: string): Dismissed | null {
  try {
    const value = JSON.parse(raw) as Dismissed;
    return typeof value?.since === "number" && Array.isArray(value.ids) ? value : null;
  } catch {
    return null;
  }
}

function write(personId: string, value: Dismissed) {
  const raw = JSON.stringify({ ...value, ids: value.ids.slice(-KEPT) });
  try {
    localStorage.setItem(storageKey(personId), raw);
    inMemory.delete(personId);
  } catch {
    inMemory.set(personId, raw);
  }
  listeners.forEach((listener) => listener());
}

const firstLook = (): Dismissed => ({ since: Math.floor(Date.now() / 1000) - DAY_S, ids: [] });

export function dismissFailures(personId: string, ids: string[]) {
  const now = parse(readRaw(personId)) ?? firstLook();
  write(personId, { ...now, ids: [...now.ids.filter((id) => !ids.includes(id)), ...ids] });
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  // Another tab of this browser dismissed one.
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

/** Whether a failure is still to be shown. Null until the first look is recorded. */
export function useDismissedFailures(personId: string): Dismissed | null {
  const raw = useSyncExternalStore(subscribe, () => readRaw(personId), () => "");
  const value = useMemo(() => parse(raw), [raw]);
  useEffect(() => {
    // Read again: the first draw of a page made on the server does not know yet what this browser holds.
    if (!parse(readRaw(personId))) write(personId, firstLook());
  }, [personId, value]);
  return value;
}
