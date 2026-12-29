import assert from "node:assert/strict";
import { test } from "vitest";
import { readFileSync } from "node:fs";
import * as format from "./format.ts";
import { staleWords } from "../app/activity/request-staleness.ts";
import { dayRows } from "../app/usage/day-rows.ts";

const src = (relative: string) => readFileSync(new URL(relative, import.meta.url), "utf8");

test("out-of-range finite timestamp is missing, not an invalid Date", () => {
  assert.equal(format.toDate(1e20), null);
  assert.equal(format.formatAbsoluteUTC(1e20), "");
  assert.equal(format.formatRelativeTime(1e20), "");
  assert.deepEqual(format.formatTimestamp(1e20), { children: "Time not recorded" });
});

test("old running update includes the local date, not just a clock that suggests today", () => {
  const now = Date.parse("2026-12-29T19:00:00Z");
  const before = Date.parse("2026-12-29T18:00:00Z");
  // In Kolkata these instants span local midnight; in UTC they do not.
  const prior = new Date(before);
  const localDateAndTime = prior.toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
  assert.equal(staleWords("running", before, now, { locale: "en-US", timeZone: "Asia/Kolkata" }), "No update since " + localDateAndTime);
  const clock = prior.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" });
  assert.equal(staleWords("running", before, now, { locale: "en-US", timeZone: "UTC" }), "No update since " + clock);
});

test("a positive sub-millisecond duration never says zero, while exact zero stays zero", () => {
  // The existing usage and activity precision rules differ above 10 s.
  const duration = (format as typeof format & { formatRequestDuration?: (ms: number | null, compact?: boolean) => string }).formatRequestDuration;
  assert.equal(typeof duration, "function");
  for (const compact of [false, true]) {
    assert.equal(duration!(0.4, compact), "<1 ms");
    assert.equal(duration!(0, compact), "0 ms");
    assert.equal(duration!(1250, compact), "1.3 s");
    assert.equal(duration!(null, compact), "Duration not recorded");
  }
  assert.equal(duration!(10000, true), "10 s");
  assert.equal(duration!(10000, false), "10.0 s");
});

test("usage and activity reuse the duration words, history hover and receipt CSV reuse normalized time", () => {
  const usage = src("../app/usage/page.tsx");
  assert.match(usage, /formatRequestDuration\(receipt\.durationMs, true\)/);
  assert.match(usage, /const date = toDate\(receipt\.createdAt\)/);
  const activity = src("../app/activity/requests.tsx");
  assert.match(activity, /return formatRequestDuration\(ms\)/);
  const history = src("../app/history/request-time.tsx");
  assert.match(history, /exactTimeWords\(stamp\.dateTime\)/);
});

test("calendar gap stays zero, recorded unknown remains unknown, and a million or fractional value stays readable", () => {
  assert.deepEqual(dayRows([{ date: "2026-12-27", total: 1_000_001 }, { date: "2026-12-29", total: null }]), [
    { date: "2026-12-27", total: 1_000_001 }, { date: "2026-12-28", total: 0 }, { date: "2026-12-29", total: null },
  ]);
  assert.equal(format.formatNumber(1_000_001), "1,000,001");
  assert.equal(format.formatNumber(0.4), "0.4");
});
