"use client";

import { useQuery } from "@tanstack/react-query";
import { accountApi } from "@/lib/account-api";
import type { LongJob } from "./job-notices";
import { readSent, sentFromHistory, type SentWork } from "./sent-work";

/**
 * What was sent for a job: as this tab knows it, else as the person's request history kept it, else null. While the
 * history is still being read, `loading` is true: null does not mean yet that there are no words.
 */
export function useSentWork(personId: string | null | undefined, job: LongJob): { sent: SentWork | null; loading: boolean } {
  const own = readSent(personId, job.job_id);
  const recordId = job.history_id ?? null;
  const { data, isLoading } = useQuery({
    queryKey: ["account", "request-history", "record", recordId],
    queryFn: () => accountApi.requestHistoryRecord(recordId ?? ""),
    enabled: Boolean(personId) && own === null && recordId !== null,
    retry: false,
    staleTime: 60_000,
  });
  return { sent: own ?? (recordId !== null && data ? sentFromHistory(job.job_id, data) : null), loading: isLoading };
}
