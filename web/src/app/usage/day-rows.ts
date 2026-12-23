type Day = { date: string; total: number | null };

const dayMs = 24 * 60 * 60 * 1000;
const maxDays = 62;

export function dayRows(days: Day[]): Day[] {
  const recorded = () => days.filter((day) => day.total !== null).map(({ date, total }) => ({ date, total }));
  if (!days.length) return [];
  const byTime = new Map<number, number | null>();
  for (const day of days) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day.date)) return recorded();
    const time = Date.parse(day.date + "T00:00:00Z");
    if (!Number.isFinite(time) || new Date(time).toISOString().slice(0, 10) !== day.date || byTime.has(time)) return recorded();
    byTime.set(time, day.total);
  }
  const times = [...byTime.keys()].sort((a, b) => a - b);
  const first = times[0];
  const last = times[times.length - 1];
  const count = (last - first) / dayMs + 1;
  if (count > maxDays) return recorded();
  return Array.from({ length: count }, (_, index) => {
    const time = first + index * dayMs;
    const total = byTime.get(time);
    return {
      date: new Date(time).toISOString().slice(0, 10),
      total: total === undefined ? 0 : total,
    };
  });
}
