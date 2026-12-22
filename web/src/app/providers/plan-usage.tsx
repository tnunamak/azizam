"use client";

import { Progress } from "@/components/ui/progress";
import type { ConnectionStatus } from "@/lib/api";
import { cn } from "@/lib/cn";
import { formatRelativeTime } from "@/lib/format";
import { planCounts, planUsage, planUsagePageUrl } from "./subscription-state";

/** How much of the plan is used, as its provider last said, one bar per limit. */
export function PlanLimits({ sub, now }: { sub: ConnectionStatus; now: number }) {
  const name = sub.display_name || sub.kind;
  const limits = planUsage(sub, now);
  const page = planUsagePageUrl(sub.usage_page_url);
  return (
    <section role="group" aria-label="Plan limits" className="space-y-3">
      <h3 className="text-sm font-medium">Plan limits</h3>
      {limits.map((limit, index) => (
        <div key={limit.window.id ?? index} className="max-w-md space-y-1.5">
          <div className="flex items-baseline justify-between gap-3">
            <span>{limit.name}</span>
            <span className={limit.stale ? "text-muted-foreground" : "font-medium tabular-nums"}>{limit.value}</span>
          </div>
          {!limit.stale && limit.window.used_percent >= 0 && (
            <Progress value={limit.window.used_percent} aria-label={`${limit.name}: ${limit.value}`} />
          )}
          {limit.resets && <p className="text-muted-foreground">{limit.resets}</p>}
        </div>
      ))}
      <p className="text-muted-foreground">
        {limits.length > 0
          ? `${name} sends these with each answer. Last read ${formatRelativeTime(sub.usage_limits!.captured_at, now)}.`
          : `${name} does not tell Azizam how much of the plan is used.`}
        {page && (
          <>
            {" "}
            <a href={page} target="_blank" rel="noreferrer" className="text-foreground underline underline-offset-2">
              Open {name} usage<span className="sr-only"> (opens in a new tab)</span>
            </a>
          </>
        )}
      </p>
    </section>
  );
}

/** What went to the plan through Azizam. Use of the plan elsewhere is not in it. */
export function PlanThroughAzizam({ sub, now }: { sub: ConnectionStatus; now: number }) {
  const counts = planCounts(sub, now);
  return (
    <section role="group" aria-label="Used through Azizam" className="space-y-3">
      <h3 className="text-sm font-medium">Used through Azizam</h3>
      {counts ? (
        <table className="w-full max-w-md tabular-nums">
          <thead className="text-muted-foreground">
            <tr>
              <td />
              <th scope="col" className="pb-1 text-right font-normal">24 hours</th>
              <th scope="col" className="pb-1 text-right font-normal">7 days</th>
            </tr>
          </thead>
          <tbody className="divide-y border-y">
            {counts.rows.map((row) => (
              <tr key={row.label}>
                <th scope="row" className={cn("py-1.5 text-left font-normal", row.part && "text-muted-foreground pl-4")}>{row.label}</th>
                <td className="py-1.5 pl-3 text-right">{row.day}</td>
                <td className="py-1.5 pl-3 text-right">{row.week}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p>The counts could not be read.</p>
      )}
      {counts?.notes.map((note) => <p key={note} className="text-muted-foreground">{note}</p>)}
    </section>
  );
}
