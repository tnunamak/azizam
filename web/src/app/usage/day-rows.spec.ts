import { expect, test } from "vitest";
import { dayRows } from "./day-rows";

test("fills missing calendar days with zero and keeps unknown recorded totals", () => {
  expect(dayRows([
    { date: "2026-12-03", total: 5 },
    { date: "2026-12-05", total: null },
    { date: "2026-12-06", total: 2 },
  ])).toEqual([
    { date: "2026-12-03", total: 5 },
    { date: "2026-12-04", total: 0 },
    { date: "2026-12-05", total: null },
    { date: "2026-12-06", total: 2 },
  ]);
});

test("sorts the input days without modifying the original order", () => {
  const days = [{ date: "2026-12-03", total: 2 }, { date: "2026-12-01", total: 1 }];
  expect(dayRows(days)).toEqual([
    { date: "2026-12-01", total: 1 },
    { date: "2026-12-02", total: 0 },
    { date: "2026-12-03", total: 2 },
  ]);
  expect(days[0].date).toBe("2026-12-03");
});

test("does not extend a single day or empty input", () => {
  const day = { date: "2026-12-03", total: 4 };
  expect(dayRows([day])).toEqual([day]);
  expect(dayRows([])).toEqual([]);
});

test.each(["unreadable", "2026-02-30"])("keeps recorded known rows in original order for %s", (date) => {
  expect(dayRows([{ date: "2026-12-09", total: 1 }, { date, total: 7 }, { date: "2026-12-03", total: null }])).toEqual([
    { date: "2026-12-09", total: 1 },
    { date, total: 7 },
  ]);
});

test("fills across a UTC month boundary", () => {
  expect(dayRows([{ date: "2026-12-31", total: 3 }, { date: "2027-01-02", total: 1 }])).toEqual([
    { date: "2026-12-31", total: 3 },
    { date: "2027-01-01", total: 0 },
    { date: "2027-01-02", total: 1 },
  ]);
});

test("bounds output to 62 days", () => {
  const first = { date: "2026-01-01", total: 2 };
  const last = { date: "2026-03-03", total: 1 };
  expect(dayRows([first, last])).toHaveLength(62);
  const longer = { date: "2026-03-04", total: 3 };
  expect(dayRows([longer, first])).toEqual([longer, first]);
});
