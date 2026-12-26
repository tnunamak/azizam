import { ApiError } from "@/lib/api";

export type KeyAccess = "manage" | "read" | "apps";

type AccessChoice = {
  value: KeyAccess;
  label: string;
  line: string;
  /** Only the owner can make this kind. */
  ownerOnly?: boolean;
  /** What the person should know before they make it, when one line does not say it. */
  details?: { can: string[]; cannot: string[]; note: string };
};

/** The words for a management key's access level. */
export const ACCESS_CHOICES: readonly AccessChoice[] = [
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
  {
    value: "apps",
    label: "Set up new apps",
    line: "Can make service apps, and manage only the ones it made.",
    ownerOnly: true,
    details: {
      can: [
        "Make service apps, within your own access plan",
        "Manage the keys, access plan and trusted addresses of those apps",
      ],
      cannot: [
        "See your Library, chats, people, settings or other apps",
        "Change an app or access plan it didn’t make",
        "Add keys or addresses to an app after you change that app or its access plan",
        "Make another management key",
      ],
      note:
        "It can make a new key for its apps at any time, and read what those apps made. Revoke it when setup is done. " +
        "Keys and trusted addresses the agent already made keep working, and get whatever the app’s access plan " +
        "allows. Before you give that app more access, revoke those keys and remove those addresses.",
    },
  },
];

/** The access in a key's scopes; null when it is not a management key. */
export function accessOf(scopes: readonly string[]): KeyAccess | null {
  return ACCESS_CHOICES.find((choice) => scopes.includes(choice.value))?.value ?? null;
}

/** What revoking a key does to other things: the apps a key made have keys of their own. */
export function revokeEffect(access: string | null): string {
  return access === "apps"
    ? "The key stops working right away. The apps it made keep working."
    : "Anything using this key stops working right away.";
}

export function accessLabel(access: string | null): string {
  return ACCESS_CHOICES.find((choice) => choice.value === access)?.label ?? "Unknown access";
}

/** How long a key lasts: days from now, or until its person revokes it. */
export type KeyLifetime = number | "never";

/** A pick-list, never a typed date. The gateway allows 1 to 366 days, or no end when it is asked for by name. */
export const EXPIRY_CHOICES: readonly { days: KeyLifetime; label: string }[] = [
  { days: 30, label: "30 days" },
  { days: 90, label: "90 days" },
  { days: 180, label: "180 days" },
  { days: 366, label: "1 year" },
  { days: "never", label: "Until you revoke it" },
];
export const DEFAULT_EXPIRY_DAYS: KeyLifetime = 90;

/** What the chosen lifetime means, under the pick-list. */
export function lifetimeHelp(days: KeyLifetime): string {
  return days === "never"
    ? "It never expires. Anyone who gets hold of it can use it until you revoke it here."
    : "After that the key stops working. You can change this later.";
}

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
  reauth_required: "Confirm it’s you to make, change or end a key.",
  management_key_ended: "This key no longer works. Make a new one.",
  credential_not_found: "That key is already gone. Refresh the list.",
};

/** A named, plain message for a failed key request. */
export function managementKeyError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    return NAMED[error.code] ?? (error.message || fallback);
  }
  return error instanceof Error && error.message ? error.message : fallback;
}
