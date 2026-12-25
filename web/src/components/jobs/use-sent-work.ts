"use client";

import { useQuery } from "@tanstack/react-query";
import { accountApi } from "@/lib/account-api";
import type { LongJob } from "./job-notices";
import { readSent, sentFromHistory, type SentWork } from "./sent-work";

/** What was sent for a job: as this tab knows it, else as the person's request history kept it, else null. */
export function useSentWork(personId: string | null | undefined, job: LongJob): SentWork | null {
  const own = readSent(personId, job.job_id);
  const recordId = job.history_id ?? null;
  const { data } = useQuery({
    queryKey: ["account", "request-history", "record", recordId],
    queryFn: () => accountApi.requestHistoryRecord(recordId ?? ""),
    enabled: Boolean(personId) && own === null && recordId !== null,
    retry: false,
    staleTime: 60_000,
  });
  return own ?? (recordId !== null && data ? sentFromHistory(job.job_id, data) : null);
}
