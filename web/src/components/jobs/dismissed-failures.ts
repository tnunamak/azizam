import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { accountApi } from "@/lib/account-api";
import type { LongJob } from "./job-notices";

/** The list the cards are drawn from. The shell's look at the jobs asks for it again when one of them fails. */
export const unfinishedKey = (personId: string) => ["person-jobs", personId, "unfinished"];

/**
 * Dismissing failures. The gateway keeps it for the person, so each of their devices stops showing them. A card goes
 * at once, and comes back with a sentence when the gateway refuses.
 */
export function useDismissFailures(personId: string) {
  const queryClient = useQueryClient();
  const [hidden, setHidden] = useState<readonly string[]>([]);
  const [problem, setProblem] = useState<string | null>(null);
  async function dismiss(ids: string[]) {
    setProblem(null);
    setHidden((now) => [...now, ...ids]);
    try {
      await accountApi.dismissFailures(ids);
    } catch {
      setHidden((now) => now.filter((id) => !ids.includes(id)));
      setProblem(ids.length > 1 ? "Couldn’t dismiss these. Try again." : "Couldn’t dismiss this. Try again.");
      return;
    }
    // The list may be drawn again before it is asked for again.
    queryClient.setQueryData<{ jobs: LongJob[] }>(unfinishedKey(personId), (data) =>
      data && {
        ...data,
        jobs: data.jobs.map((job) => (ids.includes(job.job_id) ? { ...job, dismissed: true } : job)),
      },
    );
  }
  return { hidden, problem, dismiss };
}
