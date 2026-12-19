import { ApiError } from "@/lib/api";

/** The words for a management key's access level. */
export const ACCESS_CHOICES = [
  {
    value: "manage",
    label: "Manage",
    line: "Can do everything you can do in this dashboard.",
  },
  {
    value: "read",
    label: "Read only",
    line: "Can look at things, but can’t change anything.",
  },
] as const;

export function accessLabel(access: string | null): string {
  return ACCESS_CHOICES.find((choice) => choice.value === access)?.label ?? "Unknown access";
}

/** How long a new key lasts: a pick-list, never a typed date. The gateway allows 1 to 366 days. */
export const EXPIRY_CHOICES = [
  { days: 30, label: "30 days" },
  { days: 90, label: "90 days" },
  { days: 180, label: "180 days" },
  { days: 366, label: "1 year" },
] as const;
export const DEFAULT_EXPIRY_DAYS = 90;

/** Where a key stands: live, ended by its person, or past its expiry. */
export function keyState(key: {
  active: boolean;
  revoked_at: number | null;
}): "active" | "revoked" | "expired" {
  if (key.active) return "active";
  return key.revoked_at ? "revoked" : "expired";
}

const NAMED: Record<string, string> = {
  key_cannot_make_keys: "A key can’t make keys. Sign in to the dashboard to make one.",
  management_key_needs_admin: "Management keys are for administrators for now.",
  reauth_required: "Confirm it’s you to make or end a key.",
  credential_not_found: "That key is already gone. Refresh the list.",
};

/** A named, plain message for a failed key request. */
export function managementKeyError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    return NAMED[error.code] ?? (error.message || fallback);
  }
  return error instanceof Error && error.message ? error.message : fallback;
}
