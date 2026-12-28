"use client";

import { acceptedJobAnswer } from "@/lib/accepted-job-answer";
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { readStartedJob, writeStartedJob, type StartedJob } from "@/lib/file-jobs";
import { jobRequest, terminalJob, useJobOnScreen, type LongJob } from "./job-notices";

export type FileJob = Omit<LongJob, "assets"> & {
  assets: { asset_id: string; name?: string | null; media_type?: string | null }[];
};

const POLL_MS = 3_000;

/**
 * The job a screen started, followed to its end. `slot` names the place that started it (a Library item, a Try
 * form). The job runs in the gateway: this only asks how it is, and asks again after the page is left and reopened.
 */
export function useFileJob(personId: string, slot: string) {
  const queryClient = useQueryClient();
  const [started, setStarted] = useState<StartedJob | null>(null);
  useEffect(() => setStarted(readStartedJob(personId, slot)), [personId, slot]);
  const jobId = started?.jobId ?? null;
  useJobOnScreen(jobId);
  const { data, error, isError } = useQuery({
    queryKey: ["person-job", personId, jobId],
    enabled: Boolean(jobId),
    queryFn: ({ signal }) => jobRequest<{ job: FileJob }>(`/me/api/jobs/${encodeURIComponent(jobId!)}`, signal),
    retry: false,
    refetchInterval: (query) => (query.state.data && terminalJob(query.state.data.job) ? false : POLL_MS),
  });
  // The job is no longer kept, so nothing will say how it ended: stop waiting for it.
  const gone = Boolean(jobId) && (error as { status?: number } | null)?.status === 404;
  useEffect(() => {
    if (!gone) return;
    writeStartedJob(personId, slot, null);
    setStarted(null);
  }, [gone, personId, slot]);
  const job = jobId ? (data?.job ?? null) : null;
  const running = Boolean(jobId) && !(job && terminalJob(job));
  const wasRunning = useRef<string | null>(null);
  useEffect(() => {
    if (running) {
      wasRunning.current = jobId;
      return;
    }
    if (!jobId || wasRunning.current !== jobId) return;
    // It ended while this screen watched: its results are in the Library now.
    wasRunning.current = null;
    void queryClient.invalidateQueries({ queryKey: ["library"] });
    void queryClient.invalidateQueries({ queryKey: ["account", "home"] });
  }, [running, jobId, queryClient]);

  function follow(next: { jobId: string; offerId: string } | null) {
    const value = next && { ...next, startedAt: Date.now() };
    writeStartedJob(personId, slot, value);
    setStarted(value);
    if (!value) return;
    // The Library's "making" tile and the shell's notice pick the job up from these.
    void queryClient.invalidateQueries({ queryKey: ["account", "home"] });
    void queryClient.invalidateQueries({ queryKey: ["person-jobs", personId] });
  }
  // A pause or a busy answer about the running job, in the gateway's words.
  const answer = isError && !gone ? acceptedJobAnswer(error) : undefined;
  const temporaryReason = typeof answer === "string" ? answer : null;
  return { started, job, running, unreachable: isError && !gone && !temporaryReason, temporaryReason, follow };
}
