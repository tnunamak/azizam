"use client";

import { useCallback, useMemo, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useViewer } from "@/components/shell/session";
import type { LongJob } from "./job-notices";

/**
 * The person's jobs that are not finished, by id, as the shell last read them. It asks for nothing itself: the shell
 * already looks, so a tile and the notice never tell two stories.
 */
export function useActiveJobs(): ReadonlyMap<string, LongJob> {
  const { id } = useViewer();
  const client = useQueryClient();
  const subscribe = useCallback((changed: () => void) => client.getQueryCache().subscribe(changed), [client]);
  const read = () => (id ? client.getQueryData<LongJob[]>(["person-jobs", id]) : undefined);
  const jobs = useSyncExternalStore(subscribe, read, () => undefined);
  return useMemo(() => new Map((jobs ?? []).map((job) => [job.job_id, job])), [jobs]);
}
