// The words for Settings > Where files are kept (docs/design/LIBRARY_STORAGE.md
// section 7). The server part is written against the same contract; the keys
// a person types are never part of any shape here, because the gateway never
// sends them back.
import { ApiError } from "./api";
import { formatNumber, toDate } from "./format";

export const LIBRARY_STORAGE_PATH = "/admin/api/operator/library-storage";

export interface LibraryStorageCounts {
  files: number;
  bytes: number;
}

export type LibraryStorageState =
  | "ok"
  | "unreachable"
  | "refused"
  | "full"
  | "wrong_place"
  | "error";

export interface ConnectedLibraryStorage {
  address: string;
  bucket: string;
  folder: string;
  region: string;
  state: LibraryStorageState;
  /** Seconds; when it last stopped being ok. */
  since: number | null;
  /** A ready sentence, set when the state is not ok; shown as it is. */
  message: string | null;
  copied: LibraryStorageCounts;
  to_copy: LibraryStorageCounts;
  only_there: LibraryStorageCounts;
  /** How many GB of the Library also stay on this computer; null: all of it. */
  keep_here_gb: number | null;
  /** This computer's disk is too full to bring files back. */
  no_room: boolean;
  too_large: number;
  /** Damaged files: the prompt inside cannot be removed, so they are not sent. */
  unreadable: number;
}

export interface LibraryStorageView {
  revision: string;
  here: { path: string; files: number; bytes: number };
  storage: ConnectedLibraryStorage | null;
}

export const CONNECT_DESCRIPTION =
  "Keep your Library on storage you choose, such as a NAS or a cloud bucket. This computer then keeps only the files you used last, so its disk does not fill up.";

export const CONNECT_HELPER =
  "Works with S3-compatible storage such as Garage, SeaweedFS, Backblaze B2, Cloudflare R2 and Amazon S3. Older files will be only there, so make sure it has a backup.";

export const DISCONNECT_QUESTION =
  "Azizam stops using this storage. New files stay on this computer. Nothing is deleted here or there.";

const UNITS = ["B", "KB", "MB", "GB", "TB", "PB"] as const;

/** A size as people read it: "44 GB", "3 GB", "412 MB". Decimal units, so
 * the number matches what a bucket or a NAS shows. The app's other size
 * formatter (media-pick's `megabytes`) stops at MB, which a whole Library
 * outgrows. */
export function formatStorageBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  let value = bytes;
  let unit = 0;
  while (value >= 1000 && unit < UNITS.length - 1) {
    value /= 1000;
    unit += 1;
  }
  const rounded =
    value >= 100 || Number.isInteger(value)
      ? Math.round(value)
      : Math.round(value * 10) / 10;
  return `${formatNumber(rounded)} ${UNITS[unit]}`;
}

/** "1 file", "5,581 files". */
export function fileCount(files: number): string {
  return `${formatNumber(files)} ${files === 1 ? "file" : "files"}`;
}

/** "5,581 files, 44 GB". */
export function filesAndSize(counts: LibraryStorageCounts): string {
  return `${fileCount(counts.files)}, ${formatStorageBytes(counts.bytes)}`;
}

export function hasWorkLeft(
  storage: ConnectedLibraryStorage | null | undefined,
): boolean {
  return !!storage && storage.to_copy.files > 0;
}

export const KEEP_EVERYTHING = "everything";

/** What the owner can choose, with the present value when it is another. */
export function keepHereChoices(now: number | null): string[] {
  const sizes = new Set([1, 5, 10, 25, 50, 100, 250]);
  if (now !== null) sizes.add(now);
  return [
    ...[...sizes].sort((a, b) => a - b).map(String),
    KEEP_EVERYTHING,
  ];
}

export function keepHereLabel(choice: string): string {
  return choice === KEEP_EVERYTHING
    ? "Everything"
    : `Up to ${formatNumber(Number(choice))} GB`;
}

/** Files that should be on this computer too, and are still on their way. */
function comingBack(storage: ConnectedLibraryStorage): boolean {
  return storage.keep_here_gb === null && storage.only_there.files > 0;
}

/** While files are still copying or coming back the screen asks again every 5 seconds;
 * otherwise every minute. The caller stops asking while the page is hidden. */
export function pollIntervalMs(
  view: LibraryStorageView | null | undefined,
): number {
  const storage = view?.storage;
  return hasWorkLeft(storage) || (storage && comingBack(storage))
    ? 5_000
    : 60_000;
}

/** How much of the copying is done, 0–100, for the progress bar. Counted in
 * bytes when there are bytes to count, else in files. */
export function copyProgressPercent(
  storage: ConnectedLibraryStorage,
): number {
  const copied = storage.copied.bytes;
  const left = storage.to_copy.bytes;
  if (copied + left > 0) return Math.round((copied / (copied + left)) * 100);
  const files = storage.copied.files + storage.to_copy.files;
  if (files > 0)
    return Math.round((storage.copied.files / files) * 100);
  return 100;
}

/** The one line that says how the storage is doing. A state that is not ok
 * carries the server's own sentence, shown as it is. */
export function storageHeadline(storage: ConnectedLibraryStorage): string {
  if (storage.state !== "ok")
    return storage.message ?? "Your storage is not answering.";
  if (hasWorkLeft(storage))
    return `${formatStorageBytes(storage.to_copy.bytes)} still to copy (${fileCount(storage.to_copy.files)})`;
  return `All files are there: ${filesAndSize(storage.copied)}`;
}

/** "Since 2:10 PM" today; the date too when it is not today:
 * "Since Dec 30, 2:10 PM". Null when there is no moment to name. */
export function sinceSentence(
  since: number | null,
  nowMs: number = Date.now(),
): string | null {
  const at = toDate(since);
  if (!at) return null;
  const time = at.toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
  });
  const sameDay =
    at.getFullYear() === new Date(nowMs).getFullYear() &&
    at.getMonth() === new Date(nowMs).getMonth() &&
    at.getDate() === new Date(nowMs).getDate();
  if (sameDay) return `Since ${time}`;
  const date = at.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    ...(at.getFullYear() === new Date(nowMs).getFullYear()
      ? {}
      : { year: "numeric" }),
  });
  return `Since ${date}, ${time}`;
}

/** "2 files are too large to copy and stay only on this computer." */
export function tooLargeSentence(tooLarge: number): string | null {
  if (tooLarge <= 0) return null;
  return tooLarge === 1
    ? "1 file is too large to copy and stays only on this computer."
    : `${formatNumber(tooLarge)} files are too large to copy and stay only on this computer.`;
}

/** "2 files are damaged and are not copied." */
export function unreadableSentence(unreadable: number): string | null {
  if (unreadable <= 0) return null;
  return unreadable === 1
    ? "1 file is damaged and is not copied."
    : `${formatNumber(unreadable)} files are damaged and are not copied.`;
}

/** What only this storage has, and so why Disconnect is not offered yet. */
export function onlyThereSentence(
  storage: ConnectedLibraryStorage,
): string | null {
  const files = storage.only_there.files;
  if (files <= 0) return null;
  const one = files === 1;
  if (!comingBack(storage))
    return `${fileCount(files)} ${one ? "is" : "are"} only on this storage, so make sure it has a backup. To disconnect it, first keep everything on this computer.`;
  return storage.no_room
    ? `${fileCount(files)} cannot come back: the disk of this computer is too full.`
    : `${fileCount(files)} ${one ? "is" : "are"} still coming back to this computer.`;
}

export interface LibraryStorageForm {
  address: string;
  bucket: string;
  folder: string;
  region: string;
  accessKey: string;
  secretKey: string;
}

export const EMPTY_FORM: LibraryStorageForm = {
  address: "",
  bucket: "",
  folder: "",
  region: "",
  accessKey: "",
  secretKey: "",
};

/** The form as Change keys opens it: everything but the keys. */
export function formFromStorage(
  storage: ConnectedLibraryStorage,
): LibraryStorageForm {
  return {
    address: storage.address,
    bucket: storage.bucket,
    folder: storage.folder,
    region: storage.region,
    accessKey: "",
    secretKey: "",
  };
}

/** Test and connect waits for an address, a bucket and both keys. */
export function formReady(form: LibraryStorageForm): boolean {
  return [form.address, form.bucket, form.accessKey, form.secretKey].every(
    (value) => value.trim() !== "",
  );
}

export function connectBody(form: LibraryStorageForm) {
  return {
    address: form.address.trim(),
    bucket: form.bucket.trim(),
    folder: form.folder.trim(),
    region: form.region.trim(),
    access_key_id: form.accessKey.trim(),
    secret_access_key: form.secretKey,
  };
}

/** The gateway's own sentence for a refusal, shown next to the form as it
 * is. Anything else gets one plain line; the typed values stay either way. */
export function refusalSentence(error: unknown): string {
  if (
    error instanceof ApiError &&
    error.code.startsWith("library_storage_") &&
    error.message
  )
    return error.message;
  if (error instanceof ApiError && error.status === 409)
    return "This changed elsewhere; reload to see the latest.";
  return error instanceof Error && error.message
    ? error.message
    : "That didn’t work. Try again.";
}
