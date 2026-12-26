import { useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { accountApi } from "@/lib/account-api";
import type { LongJob } from "./job-notices";

/** The list the cards are drawn from. The shell's look at the jobs asks for it again when one of them fails. */
export const unfinishedKey = (personId: string) => ["person-jobs", personId, "unfinished"];

/** The list may be drawn again before it is asked for again. */
function markDismissed(queryClient: QueryClient, personId: string, ids: string[]) {
  queryClient.setQueryData<{ jobs: LongJob[] }>(unfinishedKey(personId), (data) =>
    data && {
      ...data,
      jobs: data.jobs.map((job) => (ids.includes(job.job_id) ? { ...job, dismissed: true } : job)),
    },
  );
}

/** The gateway accepted a failed request that was sent again, so its failure is dealt with. */
export async function putRetriedAway(queryClient: QueryClient | undefined, personId: string, jobId: string) {
  try {
    await accountApi.dismissFailures([jobId]);
  } catch {
    return; // The card stays, and the person can dismiss it.
  }
  if (!queryClient) return;
  markDismissed(queryClient, personId, [jobId]);
  // A look at the jobs that began before this must not bring it back.
  void queryClient.invalidateQueries({ queryKey: unfinishedKey(personId) });
}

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
    markDismissed(queryClient, personId, ids);
  }
  return { hidden, problem, dismiss };
}
